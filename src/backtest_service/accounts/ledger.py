"""Account ledger primitives for the backtest service."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping, Protocol

from ..matching import MatchedFill

__all__ = ["AccountLedger"]


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


class AccountPublisher(Protocol):
    async def publish(self, channel: str, payload: Mapping[str, object]) -> None:  # pragma: no cover - interface definition
        ...


@dataclass(slots=True)
class PositionState:
    quantity: float = 0.0
    avg_price: float = 0.0


class AccountLedger:
    """Track cash, positions and PnL for backtests."""

    def __init__(
        self,
        publisher: AccountPublisher,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._publisher = publisher
        self._clock = clock or _default_clock
        self._run_id: str | None = None
        self._cash: float = 0.0
        self._positions: dict[str, PositionState] = defaultdict(PositionState)
        self._realized_pnl: float = 0.0
        self._unrealized_pnl: float = 0.0
        self._fees_paid: float = 0.0
        self._last_prices: dict[str, float] = {}

    async def initialize(
        self,
        run_id: str,
        *,
        initial_cash: float,
        positions: Mapping[str, tuple[float, float]] | None = None,
    ) -> None:
        self._run_id = run_id
        self._cash = float(initial_cash)
        self._positions = defaultdict(PositionState)
        self._realized_pnl = 0.0
        self._unrealized_pnl = 0.0
        self._fees_paid = 0.0
        self._last_prices = {}
        if positions:
            for symbol, (quantity, avg_price) in positions.items():
                state = PositionState(quantity=float(quantity), avg_price=float(avg_price))
                self._positions[symbol] = state
        await self.broadcast_account()

    async def apply_fill(self, fill: MatchedFill) -> dict[str, object]:
        if not self._run_id:
            raise RuntimeError("ledger has not been initialised")
        symbol_state = self._positions[fill.symbol]
        side = fill.side.upper()
        quantity = float(fill.quantity)
        price = float(fill.price)
        fee = abs(float(fill.fee))

        signed_qty = quantity if side == "BUY" else -quantity
        cash_delta = -price * quantity if side == "BUY" else price * quantity
        cash_delta -= fee
        self._cash += cash_delta
        self._fees_paid += fee

        realized = self._reconcile_position(symbol_state, signed_qty, price)
        if realized != 0:
            self._realized_pnl += realized

        self._last_prices[fill.symbol] = price
        snapshot = self.snapshot()
        snapshot["last_fill"] = fill.as_dict()
        await self.broadcast_account(snapshot=snapshot)
        return snapshot

    def _reconcile_position(
        self, state: PositionState, signed_quantity: float, price: float
    ) -> float:
        prev_qty = state.quantity
        avg_price = state.avg_price
        if prev_qty == 0 or prev_qty * signed_quantity >= 0:
            new_qty = prev_qty + signed_quantity
            if new_qty == 0:
                state.quantity = 0.0
                state.avg_price = 0.0
            else:
                if prev_qty == 0:
                    state.avg_price = price
                else:
                    total_abs = abs(prev_qty) + abs(signed_quantity)
                    state.avg_price = (
                        abs(prev_qty) * avg_price + abs(signed_quantity) * price
                    ) / total_abs
                state.quantity = new_qty
            return 0.0

        closing_qty = min(abs(prev_qty), abs(signed_quantity))
        realized = closing_qty * (price - avg_price)
        if prev_qty < 0:
            realized = -realized

        new_qty = prev_qty + signed_quantity
        if abs(signed_quantity) < abs(prev_qty):
            state.quantity = new_qty
            state.avg_price = avg_price
        elif abs(signed_quantity) == abs(prev_qty):
            state.quantity = 0.0
            state.avg_price = 0.0
        else:
            state.quantity = new_qty
            state.avg_price = price
        return realized

    async def mark_to_market(self, prices: Mapping[str, float]) -> float:
        total_unrealized = 0.0
        for symbol, state in list(self._positions.items()):
            price = prices.get(symbol)
            if price is None or state.quantity == 0:
                continue
            unrealized = (price - state.avg_price) * state.quantity
            total_unrealized += unrealized
            self._last_prices[symbol] = price
        self._unrealized_pnl = total_unrealized
        snapshot = self.snapshot()
        await self.broadcast_account(snapshot=snapshot)
        return total_unrealized

    def snapshot(self) -> dict[str, object]:
        positions = {
            symbol: {
                "quantity": state.quantity,
                "avg_price": state.avg_price,
            }
            for symbol, state in self._positions.items()
            if state.quantity != 0
        }
        market_value = 0.0
        for symbol, state in self._positions.items():
            price = self._last_prices.get(symbol, state.avg_price)
            market_value += state.quantity * price
        equity = self._cash + market_value
        return {
            "run_id": self._run_id,
            "cash": self._cash,
            "market_value": market_value,
            "equity": equity,
            "realized_pnl": self._realized_pnl,
            "realized_pnl_net": self._realized_pnl - self._fees_paid,
            "unrealized_pnl": self._unrealized_pnl,
            "total_pnl": self._realized_pnl + self._unrealized_pnl,
            "total_pnl_net": (self._realized_pnl - self._fees_paid) + self._unrealized_pnl,
            "fees_paid": self._fees_paid,
            "positions": positions,
            "timestamp": self._clock().isoformat(),
        }

    async def broadcast_account(self, *, snapshot: dict[str, object] | None = None) -> None:
        if not self._run_id:
            return
        payload = snapshot or self.snapshot()
        await self._publisher.publish(self._account_channel(), payload)

    async def handle_order_reject(self, order: Mapping[str, object], reason: str) -> None:
        if not self._run_id:
            return
        payload = {
            "type": "reject",
            "reason": reason,
            "order": dict(order),
            "timestamp": self._clock().isoformat(),
        }
        await self._publisher.publish(self._orders_channel(), payload)

    def _account_channel(self) -> str:
        assert self._run_id is not None
        return f"backtest.{self._run_id}.account"

    def _orders_channel(self) -> str:
        assert self._run_id is not None
        return f"backtest.{self._run_id}.orders"
