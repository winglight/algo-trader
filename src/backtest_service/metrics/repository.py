"""Persistence helpers translating backtest fills into strategy metrics events."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict

from src.database.repository import BaseRepository
from src.strategy.metrics import FillEvent
from src.strategy.performance_repository import (
    FillQueryResult,
    OrderPageResult,
)

__all__ = ["BacktestPerformanceRepository"]


@dataclass(slots=True)
class _PositionState:
    quantity: float = 0.0
    avg_price: float = 0.0


def _coerce_float(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if value in (None, "", b""):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        timestamp = value
    elif value in (None, "", b""):
        return None
    else:
        text = str(value)
        try:
            timestamp = datetime.fromisoformat(text)
        except ValueError:
            return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


class BacktestPerformanceRepository(BaseRepository):
    """Expose fills recorded during backtests in a strategy-like interface."""

    async def fetch_fills(
        self,
        run_id: str,
        *,
        start: datetime | None = None,
    ) -> FillQueryResult:
        sql = (
            "SELECT run_id, order_id, symbol, side, quantity, price, fee, slippage, timestamp "
            "FROM fills WHERE run_id = ?"
        )
        params: list[object] = [run_id]
        if start is not None:
            sql += " AND timestamp >= ?"
            params.append(start.astimezone(timezone.utc).isoformat())
        sql += " ORDER BY timestamp ASC, order_id ASC"
        rows = await self.fetch_all(sql, params)

        positions: Dict[str, _PositionState] = defaultdict(_PositionState)
        fills: list[FillEvent] = []
        last_fill: datetime | None = None
        for row in rows:
            timestamp = _parse_timestamp(row.get("timestamp"))
            if timestamp is None:
                continue
            last_fill = timestamp if last_fill is None or timestamp > last_fill else last_fill

            symbol = str(row.get("symbol", "")).upper()
            side = str(row.get("side") or "BUY").upper()
            if side not in {"BUY", "SELL"}:
                side = "BUY"
            quantity = _coerce_float(row.get("quantity"))
            price = _coerce_float(row.get("price"))
            fee = _coerce_float(row.get("fee"))
            slippage = _coerce_float(row.get("slippage"))
            order_id = row.get("order_id")

            if quantity <= 0:
                continue
            pnl = self._realised_pnl(positions[symbol], side, quantity, price) - fee
            metadata = {
                "commission": fee,
                "slippage": slippage,
            }
            if order_id is not None:
                metadata["order_id"] = order_id

            fills.append(
                FillEvent(
                    strategy_id=run_id,
                    timestamp=timestamp,
                    quantity=quantity,
                    price=price,
                    side=side,
                    pnl=pnl,
                    order_id=str(order_id) if order_id is not None else None,
                    metadata=metadata,
                    strategy_name=None,
                )
            )

        return FillQueryResult(fills=fills, last_fill_at=last_fill)

    async def fetch_orders_page(
        self,
        run_id: str,
        *,
        start: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> OrderPageResult:
        return OrderPageResult(
            items=[], total=0, page=page, page_size=page_size, last_fill_at=None
        )

    async def latest_fill_timestamp(
        self,
        run_id: str,
        *,
        start: datetime | None = None,
    ) -> datetime | None:
        result = await self.fetch_fills(run_id, start=start)
        return result.last_fill_at

    @staticmethod
    def _realised_pnl(
        state: _PositionState, side: str, quantity: float, price: float
    ) -> float:
        signed_quantity = quantity if side == "BUY" else -quantity
        previous = state.quantity
        avg_price = state.avg_price

        if previous == 0 or previous * signed_quantity >= 0:
            new_qty = previous + signed_quantity
            if new_qty == 0:
                state.quantity = 0.0
                state.avg_price = 0.0
            else:
                if previous == 0:
                    state.avg_price = price
                else:
                    total_abs = abs(previous) + abs(signed_quantity)
                    state.avg_price = (
                        abs(previous) * avg_price + abs(signed_quantity) * price
                    ) / total_abs
                state.quantity = new_qty
            return 0.0

        closing_qty = min(abs(previous), abs(signed_quantity))
        realised = closing_qty * (price - avg_price)
        if previous < 0:
            realised = -realised

        new_qty = previous + signed_quantity
        if abs(signed_quantity) < abs(previous):
            state.quantity = new_qty
            state.avg_price = avg_price
        elif abs(signed_quantity) == abs(previous):
            state.quantity = 0.0
            state.avg_price = 0.0
        else:
            state.quantity = new_qty
            state.avg_price = price
        return realised
