"""Market data coordination helpers for the Account service."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping, Sequence, TYPE_CHECKING

from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ..market_data.pricing import PriceNormalizationContext, PriceNormalizer
from ..redis_client.pubsub import PubSubChannel

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .service import PositionSnapshot

__all__ = ["AccountMarketDataManager"]


LOGGER = logging.getLogger(__name__)


def _normalize_symbol(value: Any | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    return text or None


def _coerce_str(value: Any | None) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:  # pragma: no cover - defensive branch
        return None
    return text or None


def _coerce_bool(value: Any | None) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return None


def _parse_float(value: Any | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value).replace(",", "").strip()
    except Exception:  # pragma: no cover - defensive branch
        return None
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


class AccountMarketDataManager:
    """Manage ticker subscriptions and cached prices for account positions."""

    _POSITION_EPSILON = 1e-9

    def __init__(
        self,
        *,
        bootstrapper: MarketDataSubscriptionBootstrapper | None,
        pubsub: PubSubChannel | None,
        ticker_pattern: str | None,
        owner_id: str,
        throttles: Mapping[str, float | None] | None,
        normalizer: PriceNormalizer,
    ) -> None:
        self._bootstrapper = bootstrapper
        self._pubsub = pubsub
        self._ticker_pattern = ticker_pattern
        self._owner_id = owner_id.strip() or "account-service"
        self._throttles: dict[str, float | None] = (
            {str(key): value for key, value in (throttles or {}).items()}
        )
        self._normalizer = normalizer
        self._listener_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._positions: dict[str, tuple["PositionSnapshot", ...]] = {}
        self._open_symbols: set[str] = set()
        self._prices: dict[str, float] = {}
        ticker_throttle = self._throttles.get("ticker")
        if isinstance(ticker_throttle, (int, float)):
            ensure_timeout = float(ticker_throttle) * 2.0
        else:
            ensure_timeout = 0.5
        self._ensure_timeout = max(0.25, min(ensure_timeout, 5.0))

    async def start(self) -> None:
        """Start listening for ticker updates when dependencies are available."""

        if self._listener_task is not None:
            return
        if self._pubsub is None or not self._ticker_pattern:
            return
        self._stop_event.clear()
        self._listener_task = asyncio.create_task(
            self._run_listener(), name="account-market-data-listener"
        )

    async def stop(self) -> None:
        """Stop the market data listener and release active subscriptions."""

        self._stop_event.set()
        task = self._listener_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                pass
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Account market data listener failed during shutdown")
        self._listener_task = None
        await self._release_all()
        self._stop_event.clear()

    async def sync_positions(self, positions: Sequence["PositionSnapshot"]) -> None:
        """Ensure subscriptions exist for non-flat symbols and cache snapshots."""

        symbol_positions: dict[str, list["PositionSnapshot"]] = {}
        net_positions: dict[str, float] = {}

        for snapshot in positions:
            symbol = _normalize_symbol(snapshot.symbol)
            if symbol is None:
                continue
            symbol_positions.setdefault(symbol, []).append(snapshot)
            numeric = _parse_float(snapshot.position)
            if numeric is None:
                continue
            net_positions[symbol] = net_positions.get(symbol, 0.0) + numeric

        open_symbols = {
            symbol for symbol, quantity in net_positions.items()
            if abs(quantity) > self._POSITION_EPSILON
        }

        async with self._lock:
            previous_open = set(self._open_symbols)
            self._open_symbols = set(open_symbols)
            self._positions = {
                symbol: tuple(entries) for symbol, entries in symbol_positions.items()
            }

        await self._update_subscriptions(previous_open, open_symbols)
        self.annotate_positions(positions)

    def annotate_positions(self, positions: Sequence["PositionSnapshot"]) -> None:
        """Attach cached market prices and PnL to ``positions`` in-place."""

        for snapshot in positions:
            symbol = _normalize_symbol(snapshot.symbol)
            if symbol is None:
                snapshot.market_price = None
                snapshot.mark_price = None
                snapshot.unrealized_pnl = None
                continue
            price = self._prices.get(symbol)
            if price is None:
                snapshot.market_price = None
                snapshot.mark_price = None
                snapshot.unrealized_pnl = None
                continue
            snapshot.market_price = price
            snapshot.mark_price = price
            position_value = _parse_float(snapshot.position)
            if position_value is None:
                snapshot.unrealized_pnl = None
                continue
            difference = price - float(snapshot.avg_cost)
            scale = _parse_float(snapshot.price_scale)
            if scale and scale != 0:
                snapshot.unrealized_pnl = difference * position_value / scale
            else:
                snapshot.unrealized_pnl = difference * position_value

    async def _run_listener(self) -> None:
        assert self._pubsub is not None and self._ticker_pattern
        try:
            listener = await self._pubsub.listen(self._ticker_pattern)
            async for payload in listener:
                if self._stop_event.is_set():
                    break
                if not isinstance(payload, Mapping):
                    continue
                await self._handle_payload(payload)
        except asyncio.CancelledError:
            raise
        except AttributeError:
            LOGGER.warning(
                "Disabling market data listener: Redis client does not support subscriptions",
                exc_info=True,
            )
            self.mark_pubsub_unavailable()
        except Exception:
            LOGGER.exception("Account market data listener encountered an error")
        finally:
            self._listener_task = None

    async def _handle_payload(self, payload: Mapping[str, Any]) -> None:
        symbol = _normalize_symbol(payload.get("symbol"))
        if symbol is None:
            metadata = payload.get("metadata")
            if isinstance(metadata, Mapping):
                symbol = _normalize_symbol(metadata.get("symbol"))
        if symbol is None:
            return

        sec_type = _normalize_symbol(payload.get("sec_type"))
        if sec_type is None:
            metadata = payload.get("metadata")
            if isinstance(metadata, Mapping):
                sec_type = _normalize_symbol(metadata.get("sec_type"))

        price = self._extract_price(symbol, sec_type, payload)
        if price is None:
            return

        async with self._lock:
            self._prices[symbol] = price
            snapshots = self._positions.get(symbol)

        if snapshots:
            self.annotate_positions(snapshots)

    def _extract_price(
        self,
        symbol: str,
        sec_type: str | None,
        payload: Mapping[str, Any],
    ) -> float | None:
        context, apply_scale = self._resolve_context(symbol, sec_type, payload)
        candidates = (
            "mark",
            "mark_price",
            "markPrice",
            "market_price",
            "marketPrice",
            "last",
            "last_price",
            "lastPrice",
            "mid_price",
            "midPrice",
            "price",
            "bid",
            "ask",
            "close",
        )
        for key in candidates:
            numeric = _parse_float(payload.get(key))
            if numeric is None:
                continue
            return context.apply(numeric) if apply_scale else numeric
        best_bid = payload.get("best_bid")
        if isinstance(best_bid, Mapping):
            numeric = _parse_float(best_bid.get("price"))
            if numeric is not None:
                return context.apply(numeric) if apply_scale else numeric
        best_ask = payload.get("best_ask")
        if isinstance(best_ask, Mapping):
            numeric = _parse_float(best_ask.get("price"))
            if numeric is not None:
                return context.apply(numeric) if apply_scale else numeric
        return None

    def _resolve_context(
        self,
        symbol: str,
        sec_type: str | None,
        payload: Mapping[str, Any],
    ) -> tuple[PriceNormalizationContext, bool]:
        metadata: dict[str, Any] = {}
        raw_metadata = payload.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata.update(raw_metadata)
        for key in (
            "price_scale",
            "price_scale_source",
            "price_multiplier",
            "price_factor",
            "price_tick_scale",
            "price_tick_multiplier",
            "price_divisor",
            "price_denominator",
            "legacy_price_payload",
        ):
            if key not in metadata and key in payload:
                metadata[key] = payload[key]
        scale_keys = (
            "price_scale",
            "price_multiplier",
            "price_factor",
            "price_tick_scale",
            "price_tick_multiplier",
            "price_divisor",
            "price_denominator",
        )
        has_scale_hint = any(key in metadata for key in scale_keys)
        apply_scale_flag = _coerce_bool(metadata.get("legacy_price_payload"))
        scale = _parse_float(metadata.get("price_scale"))
        source = _coerce_str(metadata.get("price_scale_source"))
        if scale is not None:
            context = PriceNormalizationContext(
                scale=scale, source=source or "payload.price_scale"
            )
            apply_scale = apply_scale_flag is not False
            return context, apply_scale
        context = self._normalizer.resolve(symbol, sec_type, metadata)
        if source and context.source == "default":
            context = PriceNormalizationContext(scale=context.scale, source=source)
        if apply_scale_flag is True:
            apply_scale = True
        elif apply_scale_flag is False:
            apply_scale = False
        else:
            apply_scale = has_scale_hint or context.source != "default"
        return context, apply_scale

    async def _update_subscriptions(
        self, previous: set[str], current: set[str]
    ) -> None:
        bootstrapper = self._bootstrapper
        if bootstrapper is None:
            return
        if not self._throttles or "ticker" not in self._throttles:
            LOGGER.debug(
                "Skipping market data subscription ensure: ticker throttle not configured"
            )
            return
        ticker_throttle = self._throttles.get("ticker")
        if ticker_throttle is None:
            LOGGER.debug(
                "Skipping market data subscription ensure: ticker throttle disabled"
            )
            return
        if self._pubsub is None:
            LOGGER.debug(
                "Skipping market data subscription ensure: pubsub unavailable"
            )
            return

        to_add = current - previous
        to_remove = previous - current

        ensure_coroutines = [
            self._ensure_subscription(bootstrapper, symbol)
            for symbol in sorted(to_add)
        ]
        if ensure_coroutines:
            await asyncio.gather(*ensure_coroutines, return_exceptions=True)

        release_coroutines = [
            self._release_subscription(bootstrapper, symbol)
            for symbol in sorted(to_remove)
        ]
        if release_coroutines:
            await asyncio.gather(*release_coroutines, return_exceptions=True)

    async def _release_all(self) -> None:
        bootstrapper = self._bootstrapper
        async with self._lock:
            symbols = set(self._open_symbols)
            self._open_symbols.clear()
            self._positions.clear()
        if not symbols or bootstrapper is None:
            return
        await asyncio.gather(
            *(
                self._release_subscription(bootstrapper, symbol)
                for symbol in sorted(symbols)
            ),
            return_exceptions=True,
        )

    async def _ensure_subscription(
        self, bootstrapper: MarketDataSubscriptionBootstrapper, symbol: str
    ) -> None:
        try:
            await asyncio.wait_for(
                bootstrapper.ensure_subscription(
                    self._owner_id,
                    symbol,
                    None,
                    self._throttles,
                    metadata={
                        "origin": "account.positions",
                        "symbol": symbol,
                        "subscription_type": "ticker",
                    },
                ),
                timeout=self._ensure_timeout,
            )
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Timed out ensuring ticker subscription for account position %s", symbol
            )
        except Exception:
            LOGGER.exception(
                "Failed to ensure ticker subscription for account position %s", symbol
            )

    async def _release_subscription(
        self, bootstrapper: MarketDataSubscriptionBootstrapper, symbol: str
    ) -> None:
        try:
            await asyncio.wait_for(
                bootstrapper.release_subscription(self._owner_id, symbol, None),
                timeout=self._ensure_timeout,
            )
        except asyncio.TimeoutError:  # pragma: no cover - defensive logging
            LOGGER.warning(
                "Timed out releasing ticker subscription for account position %s", symbol
            )
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception(
                "Failed to release ticker subscription for account position %s", symbol
            )

    def mark_pubsub_unavailable(self) -> None:
        if self._pubsub is None:
            return
        self._pubsub = None
        task = self._listener_task
        if task is not None:
            task.cancel()
