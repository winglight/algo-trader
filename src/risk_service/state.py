"""Runtime state tracking for risk service market and position data."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping

from ..market_data.pricing import PriceNormalizationContext, PriceNormalizer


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

    def best_price(self) -> float | None:
        """Return the most suitable price for risk calculations."""

        for value in (self.mid_price, self.last, self.close, self.bid, self.ask):
            if value is not None:
                return value
        return None


def compute_unrealized_pnl(
    quantity: float,
    avg_cost: float,
    market_price: float | None,
) -> float | None:
    """Compute unrealized PnL given quantity, cost basis, and market price."""

    if market_price is None:
        return None
    return (market_price - avg_cost) * quantity


class RiskStateStore:
    """Thread-safe container for cached positions and prices."""

    def __init__(self, *, normalizer: PriceNormalizer | None = None) -> None:
        self._lock = asyncio.Lock()
        self._normalizer = normalizer or PriceNormalizer()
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
            if quantity is None or abs(quantity) < 1e-9:
                continue
            sec_type = _coerce_str(item.get("sec_type"))
            context = self._resolve_normalization_context(symbol, sec_type, item)
            avg_cost = context.apply(avg_cost_raw) or 0.0
            state = PositionState(
                symbol=str(symbol),
                quantity=quantity,
                avg_cost=avg_cost,
                account=_coerce_str(item.get("account")),
                sec_type=sec_type,
                exchange=_coerce_str(item.get("exchange")),
                currency=_coerce_str(item.get("currency")),
                updated_at=timestamp,
                price_scale=context.scale,
                price_scale_source=context.source,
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
        context = self._resolve_normalization_context(symbol, sec_type, payload)
        price = PriceState(
            symbol=symbol,
            bid=_normalize_price(payload.get("bid"), context),
            ask=_normalize_price(payload.get("ask"), context),
            last=_normalize_price(payload.get("last"), context),
            close=_normalize_price(payload.get("close"), context),
            mid_price=_normalize_price(payload.get("mid_price"), context),
            spread=_normalize_price(payload.get("spread"), context),
            volume=_coerce_float(payload.get("volume")),
            timestamp=_parse_datetime(payload.get("timestamp")),
            price_scale=context.scale,
            price_scale_source=context.source,
        )
        async with self._lock:
            self._prices[symbol] = price
        return price

    async def get_position(self, symbol: str) -> PositionState | None:
        async with self._lock:
            return self._positions.get(symbol)

    async def get_price(self, symbol: str) -> PriceState | None:
        async with self._lock:
            return self._prices.get(symbol)

    async def clear(self) -> None:
        async with self._lock:
            self._positions.clear()
            self._prices.clear()

    def _resolve_normalization_context(
        self,
        symbol: str | None,
        sec_type: str | None,
        metadata: Mapping[str, object] | None,
    ) -> PriceNormalizationContext:
        metadata = metadata or {}
        scale = _coerce_float(metadata.get("price_scale"))
        source = _coerce_str(metadata.get("price_scale_source"))
        if scale is not None:
            return PriceNormalizationContext(
                scale=scale,
                source=source or "payload.price_scale",
            )
        context = self._normalizer.resolve(symbol, sec_type, metadata)
        if source and context.source == "default":
            return PriceNormalizationContext(scale=context.scale, source=source)
        return context


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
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


def _normalize_price(
    value: object, context: PriceNormalizationContext
) -> float | None:
    numeric = _coerce_float(value)
    if numeric is None:
        return None
    return context.apply(numeric)
