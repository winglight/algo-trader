"""Redis-backed DOM service adapter for strategy templates."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, MutableMapping, Sequence

from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from src.dom.service import DomLevel, DomSnapshot, DomSymbolConfig
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.market_data.api import MarketDataServiceUnavailable

LOGGER = logging.getLogger(__name__)


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return datetime.now(timezone.utc)
        if token.endswith("Z"):
            token = token[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(token)
        except ValueError:
            return datetime.now(timezone.utc)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


@dataclass(slots=True)
class _SymbolState:
    config: DomSymbolConfig
    subscription_id: str | None = None
    symbol_state: Mapping[str, Any] | None = None
    source: str | None = None


@dataclass(slots=True)
class _ListenerBinding:
    callback: Callable[[DomSnapshot], Awaitable[None] | None]
    symbol: str | None = None
    subscription_id: str | None = None


class RedisDomService:
    """Translate Redis DOM snapshots into :class:`DomSnapshot` instances."""

    def __init__(
        self,
        pubsub: PubSubChannel,
        *,
        channel: str,
        channel_prefix: str = "",
        bootstrapper: MarketDataSubscriptionBootstrapper | None = None,
        owner_id: str = "strategy-service",
        dom_throttle: float | None = None,
        extended_parsing: bool = True,
    ) -> None:
        self._pubsub = pubsub
        resolved_channel = f"{channel_prefix}{channel}" if channel_prefix else channel
        self._base_channel = resolved_channel
        self._listen_channel = self._derive_listen_channel(resolved_channel)
        self._bootstrapper = bootstrapper
        self._owner_id = _normalise_owner(owner_id)
        self._dom_throttle = dom_throttle
        self._extended_parsing = bool(extended_parsing)
        self._listeners: dict[Callable[[DomSnapshot], Awaitable[None] | None], _ListenerBinding] = {}
        self._lock = asyncio.Lock()
        self._running = False
        self._listener_task: asyncio.Task[None] | None = None
        self._symbols: MutableMapping[str, _SymbolState] = {}
        self._subscriptions: MutableMapping[str, str] = {}

    def _resolve_source_hint(self, config: DomSymbolConfig) -> str:
        metadata = config.metadata if isinstance(config.metadata, Mapping) else {}
        return (
            str(metadata.get("strategy") or "").strip()
            or str(metadata.get("strategy_name") or "").strip()
            or str(metadata.get("strategyId") or "").strip()
            or str(metadata.get("strategy_id") or "").strip()
            or f"{self._owner_id}-dom"
        )

    @staticmethod
    def _derive_listen_channel(channel: str) -> str:
        if not channel:
            return channel
        if any(token in channel for token in ("*", "?")):
            return channel
        if channel.endswith("*"):
            return channel
        if channel.endswith("-"):
            return f"{channel}*"
        return f"{channel}-*"

    # ------------------------------------------------------------------
    def register_listener(
        self,
        listener: Callable[[DomSnapshot], Awaitable[None] | None],
        *,
        symbol: str | None = None,
        subscription_id: str | None = None,
    ) -> Callable[[], None]:
        if not callable(listener):
            raise TypeError("listener must be callable")
        symbol_token = str(symbol or "").strip().upper() or None
        subscription_token = str(subscription_id or "").strip() or None
        self._listeners[listener] = _ListenerBinding(
            callback=listener,
            symbol=symbol_token,
            subscription_id=subscription_token,
        )

        def _remove() -> None:
            self._listeners.pop(listener, None)

        return _remove

    # ------------------------------------------------------------------
    def is_running(self) -> bool:
        return self._running

    # ------------------------------------------------------------------
    def set_bootstrapper(self, bootstrapper: MarketDataSubscriptionBootstrapper | None) -> None:
        self._bootstrapper = bootstrapper

    # ------------------------------------------------------------------
    async def start(self) -> None:
        async with self._lock:
            if self._running:
                return
            self._running = True
            loop = asyncio.get_running_loop()
            self._listener_task = loop.create_task(
                self._run_listener(), name="redis-dom-listener"
            )
            LOGGER.info(
                "RedisDomService started for channel %s (listening on %s)",
                self._base_channel,
                self._listen_channel,
            )

    # ------------------------------------------------------------------
    async def stop(self) -> None:
        async with self._lock:
            if not self._running:
                return
            self._running = False
            task = self._listener_task
            self._listener_task = None
            symbols = list(self._symbols.keys())
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for symbol in symbols:
            await self.stop_symbol(symbol)
        LOGGER.info("RedisDomService stopped")

    # ------------------------------------------------------------------
    async def start_symbol(self, config: DomSymbolConfig) -> None:
        symbol = config.symbol.strip().upper()
        if not symbol:
            raise ValueError("Symbol must be provided for DOM subscriptions")

        normalized_config = DomSymbolConfig(
            symbol=symbol,
            depth_levels=config.depth_levels,
            metadata=dict(config.metadata),
        )
        source_hint = self._resolve_source_hint(normalized_config)

        async with self._lock:
            state = self._symbols.get(symbol)
            if state is None:
                state = _SymbolState(config=normalized_config, source=source_hint)
                self._symbols[symbol] = state
            else:
                state.config = normalized_config
                state.source = source_hint

        if self._bootstrapper is not None and state.subscription_id is None:
            throttles: dict[str, float | None] = {}
            throttles["dom"] = self._dom_throttle
            result = await self._bootstrapper.ensure_subscription(
                self._owner_id,
                symbol,
                None,
                throttles,
                source=source_hint,
                streams={"dom"},
                metadata=normalized_config.metadata,
            )
            if not result.success or not result.subscription_id:
                error = result.error or MarketDataServiceUnavailable(
                    f"Failed to ensure DOM subscription for {symbol}",
                    retryable=False,
                )
                raise error
            subscription_id = result.subscription_id
            async with self._lock:
                state.subscription_id = subscription_id
                self._subscriptions[subscription_id] = symbol
                state.symbol_state = result.symbol_state

        LOGGER.info("DOM symbol %s registered with RedisDomService", symbol)

    # ------------------------------------------------------------------
    async def stop_symbol(self, symbol: str) -> None:
        symbol_key = symbol.strip().upper()
        async with self._lock:
            state = self._symbols.pop(symbol_key, None)
            if state is not None and state.subscription_id:
                self._subscriptions.pop(state.subscription_id, None)
            else:
                state = None

        if state is not None and self._bootstrapper is not None and state.subscription_id:
            release_source = (
                str(state.source or "").strip() or f"{self._owner_id}-dom"
            )
            result = await self._bootstrapper.release_subscription(
                self._owner_id,
                symbol_key,
                None,
                source=release_source,
            )
            if result.success:
                LOGGER.info(
                    "Released market data subscription %s for %s",
                    state.subscription_id,
                    symbol_key,
                )
            else:
                LOGGER.warning(
                    "Failed to release market data subscription %s for %s after %s attempt(s): %s",
                    state.subscription_id,
                    symbol_key,
                    result.attempts,
                    result.error,
                )

    async def refresh_symbol(self, symbol: str, timeframe: str | None = None) -> bool:
        symbol_key = symbol.strip().upper()
        if not symbol_key:
            return False
        bootstrapper = self._bootstrapper
        if bootstrapper is None:
            return False
        async with self._lock:
            state = self._symbols.get(symbol_key)
        payload = await bootstrapper.refresh_dom_snapshot(
            self._owner_id,
            symbol_key,
            timeframe,
        )
        if not payload:
            return False
        resolved_symbol = state.config.symbol if state is not None else symbol_key
        snapshot = self._to_snapshot(payload, resolved_symbol)
        if snapshot is None:
            return False
        await self._notify_listeners(snapshot)
        return True

    # ------------------------------------------------------------------
    async def _run_listener(self) -> None:
        while True:
            async with self._lock:
                running = self._running
            if not running:
                break
            try:
                stream = await self._pubsub.listen(self._listen_channel)
                async for message in stream:
                    async with self._lock:
                        if not self._running:
                            break
                    await self._handle_message(message)
            except asyncio.CancelledError:
                break
            except Exception:
                LOGGER.exception("RedisDomService listener error")
                await asyncio.sleep(0.5)
        LOGGER.debug("RedisDomService listener stopped")

    # ------------------------------------------------------------------
    async def _handle_message(self, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return

        raw_symbol = payload.get("symbol")
        raw_subscription_id = payload.get("subscription_id") or payload.get("subscriptionId")
        symbol = str(raw_symbol or "").strip().upper()
        subscription_id = str(raw_subscription_id or "").strip()

        metadata_raw = payload.get("metadata")
        if isinstance(metadata_raw, Mapping):
            metadata_symbol_raw = metadata_raw.get("symbol") or (
                metadata_raw.get("contract_symbol") if self._extended_parsing else None
            )
            metadata_subscription_raw = metadata_raw.get("subscription_id") or (
                metadata_raw.get("subscriptionId") if self._extended_parsing else None
            )
        else:
            metadata_symbol_raw = None
            metadata_subscription_raw = None
        contract_symbol_raw = None
        instrument_symbol_raw = None
        if self._extended_parsing:
            contract_raw = payload.get("contract")
            if isinstance(contract_raw, Mapping):
                contract_symbol_raw = contract_raw.get("symbol")
            instrument_raw = payload.get("instrument")
            if isinstance(instrument_raw, Mapping):
                instrument_symbol_raw = instrument_raw.get("symbol")

        symbol_candidates: list[str] = []
        if symbol:
            symbol_candidates.append(symbol)

        metadata_symbol = str(metadata_symbol_raw or "").strip().upper()
        if metadata_symbol and metadata_symbol not in symbol_candidates:
            symbol_candidates.append(metadata_symbol)
        if self._extended_parsing:
            contract_symbol = str(contract_symbol_raw or "").strip().upper()
            if contract_symbol and contract_symbol not in symbol_candidates:
                symbol_candidates.append(contract_symbol)
            instrument_symbol = str(instrument_symbol_raw or "").strip().upper()
            if instrument_symbol and instrument_symbol not in symbol_candidates:
                symbol_candidates.append(instrument_symbol)

        subscription_candidates: list[str] = []
        if subscription_id:
            subscription_candidates.append(subscription_id)

        metadata_subscription_id = str(metadata_subscription_raw or "").strip()
        if metadata_subscription_id and metadata_subscription_id not in subscription_candidates:
            subscription_candidates.append(metadata_subscription_id)

        async with self._lock:
            state: _SymbolState | None = None
            for symbol_key in symbol_candidates:
                state = self._symbols.get(symbol_key)
                if state is not None:
                    break
            if state is None:
                for subscription_key in subscription_candidates:
                    symbol_key = self._subscriptions.get(subscription_key)
                    if symbol_key is None:
                        normalized = _normalise_subscription_id(subscription_key)
                        if not normalized:
                            continue
                        for known_subscription, known_symbol in self._subscriptions.items():
                            if _normalise_subscription_id(known_subscription) == normalized:
                                symbol_key = known_symbol
                                break
                    if symbol_key is not None:
                        state = self._symbols.get(symbol_key)
                        if state is not None:
                            break
        if state is not None:
            try:
                LOGGER.debug(
                    "DOM payload matched symbol=%s candidates=%s subscriptions=%s",
                    state.config.symbol,
                    symbol_candidates,
                    subscription_candidates,
                )
            except Exception:
                pass
        if state is None:
            if symbol_candidates:
                known_symbols = {symbol_key for symbol_key in symbol_candidates if symbol_key}
                if known_symbols and known_symbols.isdisjoint(self._symbols.keys()):
                    return
            LOGGER.warning(
                "Received DOM payload for unknown identifiers: symbol=%r subscription_id=%r metadata.symbol=%r metadata.subscription_id=%r",
                raw_symbol,
                raw_subscription_id,
                metadata_symbol_raw,
                metadata_subscription_raw,
            )
            return

        snapshot = self._to_snapshot(payload, state.config.symbol)
        if snapshot is None:
            return
        await self._notify_listeners(snapshot)

    # ------------------------------------------------------------------
    def _to_snapshot(self, payload: Mapping[str, Any], symbol: str) -> DomSnapshot | None:
        bids_raw = payload.get("bids") or ()
        asks_raw = payload.get("asks") or ()
        levels_raw = payload.get("levels") or ()
        try:
            if levels_raw and self._extended_parsing:
                bid_levels: list[DomLevel] = []
                ask_levels: list[DomLevel] = []
                for level in _iter_levels(levels_raw):
                    side_token = str(level.get("side") or "").strip().lower()
                    dom_level = DomLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
                    if side_token in ("bid", "b", "buy"):
                        bid_levels.append(dom_level)
                    elif side_token in ("ask", "a", "sell"):
                        ask_levels.append(dom_level)
                bids = tuple(bid_levels)
                asks = tuple(ask_levels)
            else:
                bids = tuple(
                    DomLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
                    for level in _iter_levels(bids_raw)
                )
                asks = tuple(
                    DomLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
                    for level in _iter_levels(asks_raw)
                )
        except Exception:
            LOGGER.debug("Failed to normalise DOM levels for %s", symbol, exc_info=True)
            return None
        timestamp = payload.get("timestamp") or payload.get("received_at") or (
            payload.get("ts") if self._extended_parsing else None
        )
        if not timestamp and self._extended_parsing:
            ts_ns = payload.get("timestamp_ns") or payload.get("ts_ns")
            if isinstance(ts_ns, (int, float)):
                timestamp = float(ts_ns) / 1_000_000_000.0
        received_at = _parse_timestamp(timestamp)
        metadata = {
            key: value
            for key, value in payload.items()
            if key not in {"bids", "asks", "symbol"}
        }
        snapshot = DomSnapshot(
            symbol=symbol.strip().upper(),
            bids=bids,
            asks=asks,
            received_at=received_at,
            metadata=metadata,
        )
        return snapshot

    # ------------------------------------------------------------------
    async def _notify_listeners(self, snapshot: DomSnapshot) -> None:
        listeners = tuple(self._listeners.values())
        if not listeners:
            return
        snapshot_symbol = str(snapshot.symbol or "").strip().upper()
        snapshot_subscription = ""
        try:
            raw_subscription = (
                snapshot.metadata.get("subscription_id")
                or snapshot.metadata.get("subscriptionId")
            )
            if raw_subscription is not None:
                snapshot_subscription = str(raw_subscription).strip()
        except Exception:
            snapshot_subscription = ""
        tasks: list[Awaitable[None]] = []
        for binding in listeners:
            if binding.symbol and binding.symbol != snapshot_symbol:
                continue
            if binding.subscription_id:
                if not snapshot_subscription:
                    continue
                if _normalise_subscription_id(snapshot_subscription) != _normalise_subscription_id(
                    binding.subscription_id
                ):
                    continue
            try:
                result = binding.callback(snapshot)
            except Exception:  # pragma: no cover - defensive
                LOGGER.exception("DOM listener callback failed")
                continue
            if asyncio.iscoroutine(result):
                tasks.append(result)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _iter_levels(levels: Sequence[Any]) -> Sequence[Mapping[str, Any]]:
    cleaned: list[Mapping[str, Any]] = []
    for level in levels:
        if isinstance(level, Mapping):
            cleaned.append(level)
    return cleaned


def _normalise_subscription_id(value: str) -> str:
    if not value:
        return ""
    return value.lstrip("|").strip().lower()


def _normalise_owner(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip().lower()
    return str(value).strip().lower()
