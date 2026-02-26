"""Simple order matching model for backtest execution."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class MatchResult:
    status: str
    fill_price: float
    filled_quantity: float


class MatchingEngine:
    """Fill market/limit orders against replayed snapshot price."""

    def match(
        self,
        *,
        side: str,
        quantity: float,
        order_type: str,
        market_price: float,
        limit_price: float | None = None,
    ) -> MatchResult:
        normalized_type = (order_type or "MKT").strip().upper()
        normalized_side = (side or "BUY").strip().upper()
        qty = max(0.0, float(quantity))

        if qty <= 0:
            return MatchResult(status="Rejected", fill_price=market_price, filled_quantity=0.0)

        fill_price = float(market_price)
        if normalized_type in {"LMT", "LIMIT"} and limit_price is not None:
            limit = float(limit_price)
            if normalized_side in {"BUY", "BOT", "LONG"}:
                fill_price = min(market_price, limit)
            else:
                fill_price = max(market_price, limit)

        return MatchResult(status="Filled", fill_price=round(fill_price, 4), filled_quantity=qty)


__all__ = ["MatchResult", "MatchingEngine"]
