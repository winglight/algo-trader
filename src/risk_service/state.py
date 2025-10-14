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
    price_scale: float = 1.0
    price_scale_source: str | None = None
    account: str | None = None
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    updated_at: datetime | None = None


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
    price_scale: float = 1.0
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
        self._positions: dict[str, PositionState] = {}
        self._prices: dict[str, PriceState] = {}
        self._normalizer = normalizer or PriceNormalizer()

    def set_normalizer(self, normalizer: PriceNormalizer | None) -> None:
        """Update the price normalizer used for fallback conversions."""

        self._normalizer = normalizer or PriceNormalizer()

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
            metadata = item.get("metadata")
            metadata_mapping = metadata if isinstance(metadata, Mapping) else None
            scale = _coerce_float(item.get("price_scale"))
            scale_source = _coerce_str(item.get("price_scale_source"))
            if scale is None:
                context = self._normalizer.resolve(symbol, sec_type, metadata_mapping)
                scale = context.scale
                scale_source = scale_source or context.source
                normalized_cost = context.apply(avg_cost_raw)
                avg_cost = normalized_cost if normalized_cost is not None else avg_cost_raw
            else:
                scale_source = scale_source or "payload.price_scale"
                avg_cost = avg_cost_raw
            state = PositionState(
                symbol=str(symbol),
                quantity=quantity,
                avg_cost=avg_cost,
                price_scale=scale or 1.0,
                price_scale_source=scale_source,
                account=_coerce_str(item.get("account")),
                sec_type=sec_type,
                exchange=_coerce_str(item.get("exchange")),
                currency=_coerce_str(item.get("currency")),
                updated_at=timestamp,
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
        metadata = payload.get("metadata")
        metadata_mapping = metadata if isinstance(metadata, Mapping) else None
        scale = _coerce_float(payload.get("price_scale"))
        scale_source = _coerce_str(payload.get("price_scale_source"))
        apply_scale = False
        if scale is None:
            context = self._normalizer.resolve(symbol, sec_type, metadata_mapping)
            scale = context.scale
            scale_source = scale_source or context.source
            apply_scale = True
        else:
            context = PriceNormalizationContext(
                scale=scale, source=scale_source or "payload.price_scale"
            )
            scale_source = scale_source or context.source

        def _convert(value: object) -> float | None:
            numeric = _coerce_float(value)
            if numeric is None:
                return None
            if not apply_scale:
                return numeric
            converted = context.apply(numeric)
            return converted if converted is not None else numeric

        price = PriceState(
            symbol=symbol,
            bid=_convert(payload.get("bid")),
            ask=_convert(payload.get("ask")),
            last=_convert(payload.get("last")),
            close=_convert(payload.get("close")),
            mid_price=_convert(payload.get("mid_price")),
            spread=_convert(payload.get("spread")),
            volume=_coerce_float(payload.get("volume")),
            timestamp=_parse_datetime(payload.get("timestamp")),
            price_scale=scale or 1.0,
            price_scale_source=scale_source,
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
