"""Runtime state tracking for risk service market and position data."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping

from src.common.pricing_defaults import (
    resolve_index_future_point_value,
    resolve_crypto_future_multiplier,
)
from src.market_data.pricing import PriceNormalizationContext, PriceNormalizer


__all__ = [
    "PositionState",
    "PriceState",
    "RiskStateStore",
    "compute_unrealized_pnl",
]


@dataclass(slots=True)
class PositionState:
    """Current position snapshot maintained by the risk service."""

    symbol: str
    quantity: float
    avg_cost: float
    account: str | None = None
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    updated_at: datetime | None = None
    price_scale: float | None = None
    price_scale_source: str | None = None
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None
    daily_atr: float | None = None
    session_progress: float | None = None


@dataclass(slots=True)
class PriceState:
    """Latest real-time price information for a symbol."""

    symbol: str
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None
    mid_price: float | None = None
    spread: float | None = None
    volume: float | None = None
    timestamp: datetime | None = None
    price_scale: float | None = None
    price_scale_source: str | None = None
    daily_atr: float | None = None
    session_progress: float | None = None

    def best_price(self) -> float | None:
        """Return the most suitable price for risk calculations."""

        for value in (self.last, self.mid_price, self.bid, self.ask, self.close):
            if value is not None:
                return value
        return None


def compute_unrealized_pnl(
    quantity: float,
    avg_cost: float,
    market_price: float | None,
    *,
    symbol: str | None = None,
    price_scale: float | None = None,
) -> float | None:
    """Compute unrealized PnL given quantity, cost basis, and market price."""

    if market_price is None:
        return None
    multiplier = _resolve_point_value(symbol, price_scale)
    return (market_price - avg_cost) * quantity * multiplier


class RiskStateStore:
    """Thread-safe container for cached positions and prices."""

    def __init__(
        self,
        *,
        normalizer: PriceNormalizer | None = None,
        position_epsilon: float = 1e-4,
    ) -> None:
        self._lock = asyncio.Lock()
        self._normalizer = normalizer or PriceNormalizer()
        self._position_epsilon = max(position_epsilon, 0.0)
        self._positions: dict[str, PositionState] = {}
        self._prices: dict[str, PriceState] = {}

    async def update_positions(self, payload: Mapping[str, object]) -> tuple[PositionState, ...]:
        """Update the cached positions from an account service payload."""

        positions_field = payload.get("positions")
        if not isinstance(positions_field, Iterable):
            return tuple()
        timestamp = _parse_datetime(payload.get("updated_at"))
        updated: dict[str, PositionState] = {}
        for item in positions_field:
            if not isinstance(item, Mapping):
                continue
            symbol = item.get("symbol")
            if not symbol:
                continue
            quantity = _coerce_float(item.get("position"))
            avg_cost_raw = _coerce_float(item.get("avg_cost")) or 0.0
            if quantity is None or abs(quantity) < self._position_epsilon:
                continue
            sec_type = _coerce_str(item.get("sec_type"))
            normalization = self._resolve_normalization_context(symbol, sec_type, item)
            avg_cost_value = _apply_normalization(avg_cost_raw, normalization)
            avg_cost = avg_cost_value if avg_cost_value is not None else 0.0
            state = PositionState(
                symbol=str(symbol),
                quantity=quantity,
                avg_cost=avg_cost,
                account=_coerce_str(item.get("account")),
                sec_type=sec_type,
                exchange=_coerce_str(item.get("exchange")),
                currency=_coerce_str(item.get("currency")),
                updated_at=timestamp,
                price_scale=normalization.context.scale,
                price_scale_source=normalization.context.source,
                adx=_coerce_float(item.get("adx")),
                atr_ratio=_coerce_float(item.get("atr_ratio")),
                bullish_fractal_count=_coerce_int(
                    item.get("bullish_fractals") or item.get("bullishFractals")
                ),
                bearish_fractal_count=_coerce_int(
                    item.get("bearish_fractals") or item.get("bearishFractals")
                ),
                daily_atr=_coerce_float(
                    item.get("daily_atr") or item.get("dailyAtr")
                ),
                session_progress=_coerce_float(
                    item.get("session_progress") or item.get("sessionProgress")
                ),
            )
            updated[state.symbol] = state
        async with self._lock:
            self._positions = updated
        return tuple(updated.values())

    async def update_price(self, payload: Mapping[str, object]) -> PriceState | None:
        """Update the cached price for a symbol from a market data payload."""

        symbol = _coerce_str(payload.get("symbol"))
        if symbol is None:
            return None

        sec_type = _coerce_str(payload.get("sec_type"))
        normalization = self._resolve_normalization_context(symbol, sec_type, payload)
        price = PriceState(
            symbol=symbol,
            bid=_normalize_price(payload.get("bid"), normalization),
            ask=_normalize_price(payload.get("ask"), normalization),
            last=_normalize_price(payload.get("last"), normalization),
            close=_normalize_price(payload.get("close"), normalization),
            mid_price=_normalize_price(payload.get("mid_price"), normalization),
            spread=_normalize_price(payload.get("spread"), normalization),
            volume=_coerce_float(payload.get("volume")),
            timestamp=_parse_datetime(payload.get("timestamp")),
            daily_atr=_coerce_float(
                payload.get("daily_atr") or payload.get("dailyAtr")
            ),
            session_progress=_coerce_float(
                payload.get("session_progress") or payload.get("sessionProgress")
            ),
        )
        async with self._lock:
            self._prices[symbol] = price
        return price

    async def get_position(self, symbol: str) -> PositionState | None:
        async with self._lock:
            return self._positions.get(symbol)

    async def list_positions(self) -> tuple[PositionState, ...]:
        async with self._lock:
            return tuple(self._positions.values())

    async def get_price(self, symbol: str) -> PriceState | None:
        async with self._lock:
            return self._prices.get(symbol)

    async def list_prices(self) -> tuple[PriceState, ...]:
        async with self._lock:
            return tuple(self._prices.values())

    async def clear(self) -> None:
        async with self._lock:
            self._positions.clear()
            self._prices.clear()

    def _resolve_normalization_context(
        self,
        symbol: str | None,
        sec_type: str | None,
        metadata: Mapping[str, object] | None,
    ) -> "_NormalizationResult":
        metadata = metadata or {}
        scale = _coerce_float(metadata.get("price_scale"))
        source = _coerce_str(metadata.get("price_scale_source"))
        apply_scale = _coerce_bool(metadata.get("legacy_price_payload")) is True
        if scale is not None:
            context = PriceNormalizationContext(
                scale=scale,
                source=source or "payload.price_scale",
            )
            return _NormalizationResult(context=context, apply_scale=apply_scale)
        context = self._normalizer.resolve(symbol, sec_type, metadata)
        if source and context.source == "default":
            context = PriceNormalizationContext(scale=context.scale, source=source)
        return _NormalizationResult(context=context, apply_scale=apply_scale)


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_str(value: object) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _parse_datetime(value: object) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class _NormalizationResult:
    context: PriceNormalizationContext
    apply_scale: bool


def _resolve_point_value(symbol: str | None, price_scale: float | None) -> float:
    # Prefer explicit contract specifications first
    point_value = resolve_index_future_point_value(symbol)
    if point_value and point_value > 0:
        return point_value
    crypto_multiplier = resolve_crypto_future_multiplier(symbol)
    if crypto_multiplier and crypto_multiplier > 0:
        return crypto_multiplier
    # Fall back to inverse of price scale if provided (legacy/index rules)
    if price_scale and price_scale > 0:
        return 1.0 / price_scale
    return 1.0


def _apply_normalization(
    value: float | None, normalization: _NormalizationResult
) -> float | None:
    if value is None:
        return None
    if normalization.apply_scale:
        return normalization.context.apply(value)
    return value


def _normalize_price(
    value: object, normalization: _NormalizationResult
) -> float | None:
    numeric = _coerce_float(value)
    if numeric is None:
        return None
    return _apply_normalization(numeric, normalization)


def _coerce_bool(value: object) -> bool | None:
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
