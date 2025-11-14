"""Redis-backed DOM service adapter for strategy templates."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Mapping, MutableMapping, Sequence

from src.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from src.dom.service import DomLevel, DomSnapshot, DomSymbolConfig
from src.redis_client.pubsub import PubSubChannel
from src.server.market_data import MarketDataServiceUnavailable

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
    ) -> None:
        self._pubsub = pubsub
        resolved_channel = f"{channel_prefix}{channel}" if channel_prefix else channel
        self._base_channel = resolved_channel
        self._listen_channel = self._derive_listen_channel(resolved_channel)
        self._bootstrapper = bootstrapper
        self._owner_id = _normalise_owner(owner_id)
        self._dom_throttle = dom_throttle
        self._listeners: set[Callable[[DomSnapshot], Awaitable[None] | None]] = set()
        self._lock = asyncio.Lock()
        self._running = False
        self._listener_task: asyncio.Task[None] | None = None
        self._symbols: MutableMapping[str, _SymbolState] = {}
        self._subscriptions: MutableMapping[str, str] = {}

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
        self, listener: Callable[[DomSnapshot], Awaitable[None] | None]
    ) -> Callable[[], None]:
        if not callable(listener):
            raise TypeError("listener must be callable")
        self._listeners.add(listener)

        def _remove() -> None:
            self._listeners.discard(listener)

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

        async with self._lock:
            state = self._symbols.get(symbol)
            if state is None:
                state = _SymbolState(config=normalized_config)
                self._symbols[symbol] = state
            else:
                state.config = normalized_config

        if self._bootstrapper is not None and state.subscription_id is None:
            throttles: dict[str, float | None] = {}
            throttles["dom"] = self._dom_throttle
            result = await self._bootstrapper.ensure_subscription(
                self._owner_id,
                symbol,
                None,
                throttles,
                source=self._owner_id,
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
            result = await self._bootstrapper.release_subscription(
                self._owner_id,
                symbol_key,
                None,
                source=self._owner_id,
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

    async def refresh_symbol(self, symbol: str) -> bool:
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
            None,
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
        raw_subscription_id = payload.get("subscription_id")
        symbol = str(raw_symbol or "").strip().upper()
        subscription_id = str(raw_subscription_id or "").strip()

        def _entry_matches_owner(entry: Any) -> bool:
            if isinstance(entry, Mapping):
                owner_value = entry.get("owner_id") or entry.get("ownerId")
                source_value = entry.get("source") or entry.get("Source")
            else:
                owner_value = getattr(entry, "owner_id", None)
                if owner_value is None:
                    owner_value = getattr(entry, "ownerId", None)
                source_value = getattr(entry, "source", None)
            owner = _normalise_owner(owner_value)
            source = _normalise_owner(source_value)
            return owner == self._owner_id or source == self._owner_id

        owner_matches = False
        dom_subscribers = payload.get("dom_subscribers")
        if isinstance(dom_subscribers, Sequence):
            for entry in dom_subscribers:
                if _entry_matches_owner(entry):
                    owner_matches = True
                    break

        if not owner_matches:
            combined_subscribers = payload.get("subscribers")
            if isinstance(combined_subscribers, Sequence):
                for entry in combined_subscribers:
                    if isinstance(entry, Mapping):
                        stream_value = entry.get("stream")
                    else:
                        stream_value = getattr(entry, "stream", None)
                    stream_name = (
                        str(stream_value).strip().lower() if stream_value else ""
                    )
                    if stream_name and stream_name not in {"dom"}:
                        continue
                    if _entry_matches_owner(entry):
                        owner_matches = True
                        break

        if not owner_matches:
            owner_matches = _entry_matches_owner(payload)

        metadata_raw = payload.get("metadata")
        metadata_owner_id = self._owner_id if owner_matches else ""
        if not owner_matches and isinstance(metadata_raw, Mapping):
            metadata_owner_id = _normalise_owner(metadata_raw.get("owner_id"))
            if not metadata_owner_id:
                dom_block: Mapping[str, Any] | None = None
                for dom_key in ("dom", "DOM"):
                    block = metadata_raw.get(dom_key)
                    if isinstance(block, Mapping):
                        dom_block = block
                        break
                if dom_block is not None:
                    raw_dom_subscribers = dom_block.get("subscribers")
                    if isinstance(raw_dom_subscribers, list):
                        for entry in raw_dom_subscribers:
                            if not isinstance(entry, Mapping):
                                continue
                            candidate = _normalise_owner(
                                entry.get("owner_id") or entry.get("ownerId")
                            )
                            if candidate:
                                metadata_owner_id = candidate
                                break
                if not metadata_owner_id:
                    subscribers = metadata_raw.get("subscribers")
                    if isinstance(subscribers, list):
                        for entry in subscribers:
                            if not isinstance(entry, Mapping):
                                continue
                            candidate = _normalise_owner(
                                entry.get("owner_id") or entry.get("ownerId")
                            )
                            if candidate:
                                metadata_owner_id = candidate
                                break
            if metadata_owner_id and metadata_owner_id != self._owner_id:
                # 仅当 metadata.owner_id 与服务方 owner_id 不一致时丢弃
                return
        if isinstance(metadata_raw, Mapping):
            metadata_symbol_raw = metadata_raw.get("symbol")
            metadata_subscription_raw = metadata_raw.get("subscription_id")
        else:
            metadata_symbol_raw = None
            metadata_subscription_raw = None

        symbol_candidates: list[str] = []
        if symbol:
            symbol_candidates.append(symbol)

        metadata_symbol = str(metadata_symbol_raw or "").strip().upper()
        if metadata_symbol and metadata_symbol not in symbol_candidates:
            symbol_candidates.append(metadata_symbol)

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
        if state is None:
            if metadata_owner_id and metadata_owner_id != self._owner_id:
                # 与服务方 owner_id 不一致，忽略
                return
            if symbol_candidates:
                known_symbols = {symbol_key for symbol_key in symbol_candidates if symbol_key}
                if known_symbols and known_symbols.isdisjoint(self._symbols.keys()):
                    # LOGGER.debug(
                    #     "Ignoring DOM payload for unsubscribed symbols: %s",
                    #     ", ".join(sorted(known_symbols)),
                    # )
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
        try:
            bids = tuple(
                DomLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
                for level in _iter_levels(bids_raw)
            )
            asks = tuple(
                DomLevel(price=_decimal(level.get("price")), size=_decimal(level.get("size")))
                for level in _iter_levels(asks_raw)
            )
        except Exception:  # pragma: no cover - defensive
            LOGGER.debug("Failed to normalise DOM levels for %s", symbol, exc_info=True)
            return None
        timestamp = payload.get("timestamp") or payload.get("received_at")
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
        if not self._listeners:
            return
        tasks: list[Awaitable[None]] = []
        for listener in tuple(self._listeners):
            try:
                result = listener(snapshot)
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
