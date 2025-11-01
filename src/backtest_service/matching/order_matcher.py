"""Simple execution simulator used by the backtest service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.util import find_spec
from time import perf_counter
from typing import Callable, Mapping, Protocol

from src.database.repository import BaseRepository

from ..exceptions import BacktestError

if find_spec("src.shared.metrics") is not None:
    from src.shared.metrics import ObservabilityMetrics, get_metrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover
    from shared.metrics import ObservabilityMetrics, get_metrics
else:  # pragma: no cover - fallback when executed within the src package
    from src.shared.metrics import ObservabilityMetrics, get_metrics

__all__ = [
    "BacktestOrder",
    "MatchedFill",
    "OrderMatcher",
]


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


class OrdersPublisher(Protocol):
    async def publish(self, channel: str, payload: Mapping[str, object]) -> None:  # pragma: no cover - interface definition
        ...


@dataclass(slots=True)
class BacktestOrder:
    """Representation of an order emitted during backtests."""

    run_id: str
    order_id: str
    symbol: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None = None
    filled_quantity: float = 0.0
    status: str = "OPEN"
    last_fill_price: float | None = None

    @property
    def remaining_quantity(self) -> float:
        return max(self.quantity - self.filled_quantity, 0.0)

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "run_id": self.run_id,
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "order_type": self.order_type,
            "status": self.status,
            "filled_quantity": self.filled_quantity,
            "remaining_quantity": self.remaining_quantity,
        }
        if self.limit_price is not None:
            payload["limit_price"] = self.limit_price
        if self.last_fill_price is not None:
            payload["last_fill_price"] = self.last_fill_price
        return payload


@dataclass(slots=True)
class MatchedFill:
    """Concrete execution result for a backtest order."""

    run_id: str
    order_id: str
    symbol: str
    side: str
    quantity: float
    price: float
    fee: float
    slippage: float
    timestamp: datetime

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "price": self.price,
            "fee": self.fee,
            "slippage": self.slippage,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(slots=True)
class FillRecord:
    run_id: str
    order_id: str
    symbol: str
    side: str
    quantity: float
    price: float
    fee: float
    slippage: float
    timestamp: datetime


class FillRepository(BaseRepository):
    """Persistence helper that stores fills in the ``fills`` table."""

    async def insert(self, record: FillRecord) -> None:
        await self.execute(
            """
            INSERT INTO fills (
                run_id, order_id, symbol, side,
                quantity, price, fee, slippage, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.run_id,
                record.order_id,
                record.symbol,
                record.side,
                record.quantity,
                record.price,
                record.fee,
                record.slippage,
                record.timestamp.astimezone(timezone.utc).isoformat(),
            ),
        )


class OrderMatcher:
    """Simulate order execution for market and limit orders."""

    def __init__(
        self,
        session_factory,
        publisher: OrdersPublisher,
        *,
        slippage_bps: float = 0.0,
        fee_rate: float = 0.0,
        clock: Callable[[], datetime] | None = None,
        observability: ObservabilityMetrics | None = None,
    ) -> None:
        self._repository = FillRepository(session_factory)
        self._publisher = publisher
        self._slippage_bps = slippage_bps
        self._fee_rate = fee_rate
        self._clock = clock or _default_clock
        self._observability = observability or get_metrics()

    async def match_order(
        self,
        order: BacktestOrder,
        *,
        price: float,
        liquidity: float | None = None,
    ) -> list[MatchedFill]:
        if order.remaining_quantity <= 0:
            return []
        if order.order_type.upper() == "LIMIT" and not self._can_fill_limit(order, price):
            return []

        quantity = order.remaining_quantity
        if liquidity is not None:
            quantity = min(quantity, max(liquidity, 0.0))
        if quantity <= 0:
            return []

        started_at = perf_counter()
        base_price = self._resolve_base_price(order, price)
        execution_price = self._apply_slippage(order.side, base_price)
        if order.order_type.upper() == "LIMIT" and order.limit_price is not None:
            if order.side.upper() == "BUY":
                execution_price = min(execution_price, order.limit_price)
            else:
                execution_price = max(execution_price, order.limit_price)
        fee = self._calculate_fee(execution_price, quantity)
        slippage_value = (execution_price - base_price) * quantity
        timestamp = self._clock()

        fill = MatchedFill(
            run_id=order.run_id,
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=quantity,
            price=execution_price,
            fee=fee,
            slippage=slippage_value,
            timestamp=timestamp,
        )

        await self.record_fill(fill)

        order.filled_quantity += quantity
        order.last_fill_price = execution_price
        if order.remaining_quantity <= 1e-9:
            order.status = "FILLED"
        else:
            order.status = "PARTIALLY_FILLED"

        await self._publish_fill(order, fill)
        if self._observability is not None:
            self._observability.observe_matching_duration(
                order.symbol,
                perf_counter() - started_at,
            )
        return [fill]

    async def cancel_order(self, order: BacktestOrder, *, reason: str) -> None:
        order.status = "CANCELLED"
        payload = {
            "type": "cancel",
            "reason": reason,
            "order": order.as_dict(),
            "timestamp": self._clock().isoformat(),
        }
        await self._publisher.publish(self._orders_channel(order.run_id), payload)

    async def record_fill(self, fill: MatchedFill) -> None:
        await self._repository.insert(
            FillRecord(
                run_id=fill.run_id,
                order_id=fill.order_id,
                symbol=fill.symbol,
                side=fill.side,
                quantity=fill.quantity,
                price=fill.price,
                fee=fill.fee,
                slippage=fill.slippage,
                timestamp=fill.timestamp,
            )
        )

    async def _publish_fill(self, order: BacktestOrder, fill: MatchedFill) -> None:
        payload = {
            "type": "fill",
            "order": order.as_dict(),
            "fill": fill.as_dict(),
        }
        await self._publisher.publish(self._orders_channel(order.run_id), payload)

    def _orders_channel(self, run_id: str) -> str:
        return f"backtest.{run_id}.orders"

    def _resolve_base_price(self, order: BacktestOrder, market_price: float) -> float:
        if order.order_type.upper() == "MARKET":
            return market_price
        limit_price = order.limit_price
        if limit_price is None:
            raise BacktestError("limit order requires a limit price")
        if order.side.upper() == "BUY":
            return min(market_price, limit_price)
        return max(market_price, limit_price)

    def _apply_slippage(self, side: str, price: float) -> float:
        if self._slippage_bps == 0:
            return price
        multiplier = self._slippage_bps / 10_000
        if side.upper() == "BUY":
            return price * (1 + multiplier)
        return price * (1 - multiplier)

    def _calculate_fee(self, price: float, quantity: float) -> float:
        if self._fee_rate == 0:
            return 0.0
        notional = price * quantity
        return notional * self._fee_rate

    def _can_fill_limit(self, order: BacktestOrder, market_price: float) -> bool:
        limit_price = order.limit_price
        if limit_price is None:
            return False
        if order.side.upper() == "BUY":
            return market_price <= limit_price
        return market_price >= limit_price
