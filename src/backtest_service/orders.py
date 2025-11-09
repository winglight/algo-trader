"""Utilities for managing backtest order state and events."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Mapping, MutableMapping, Sequence

from .accounts import AccountLedger
from .matching import BacktestOrder, MatchedFill, OrderMatcher

try:  # pragma: no cover - typing helper
    from typing import TYPE_CHECKING
except Exception:  # pragma: no cover - defensive fallback
    TYPE_CHECKING = False  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - type checking only
    from .service import BacktestService

__all__ = [
    "BacktestOrdersRegistry",
    "RunOrdersContext",
    "StoredOrder",
    "CompositeOrdersPublisher",
]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class StoredOrder:
    """Wrapper storing in-memory order state for a backtest run."""

    identifier: int
    order: BacktestOrder
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)
    client_order_id: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)

    def touch(self) -> None:
        self.updated_at = _utcnow()

    def as_dict(self) -> dict[str, object]:
        payload = self.order.as_dict()
        payload.update(
            {
                "id": self.identifier,
                "created_at": self.created_at.isoformat(),
                "updated_at": self.updated_at.isoformat(),
                "client_order_id": self.client_order_id,
            }
        )
        payload.update(self.metadata)
        return payload


class CompositeOrdersPublisher:
    """Fan-out publisher writing order events to Redis and WebSocket streams."""

    def __init__(
        self,
        run_id: str,
        publish_func,
        service: "BacktestService" | None,
    ) -> None:
        self._run_id = run_id
        self._publish = publish_func
        self._service = service

    async def publish(self, channel: str, payload: Mapping[str, object]) -> None:
        message = dict(payload)
        message.setdefault("timestamp", _utcnow().isoformat())
        if self._publish is not None:
            await self._publish(channel, message)
        if self._service is not None:
            await self._service.broadcast_order_event(self._run_id, message)


class RunOrdersContext:
    """Runtime order state for an active backtest run."""

    def __init__(
        self,
        run_id: str,
        matcher: OrderMatcher,
        ledger: AccountLedger,
        publisher: CompositeOrdersPublisher,
    ) -> None:
        self.run_id = run_id
        self.matcher = matcher
        self.ledger = ledger
        self._publisher = publisher
        self._orders: MutableMapping[str, StoredOrder] = {}
        self._order_fills: MutableMapping[str, list[MatchedFill]] = {}
        self._fills: list[MatchedFill] = []
        self._last_prices: MutableMapping[str, float] = {}
        self._counter = 0
        self._lock = asyncio.Lock()

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    def next_identifier(self) -> int:
        self._counter += 1
        return self._counter

    def register_order(
        self,
        order: BacktestOrder,
        *,
        client_order_id: str | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> StoredOrder:
        stored = StoredOrder(
            identifier=self.next_identifier(),
            order=order,
            client_order_id=client_order_id,
            metadata=dict(metadata or {}),
        )
        order.order_id = str(stored.identifier)
        self._orders[order.order_id] = stored
        return stored

    def get_order(self, identifier: str) -> StoredOrder | None:
        return self._orders.get(identifier)

    def find_by_client_order_id(self, client_order_id: str) -> StoredOrder | None:
        for stored in self._orders.values():
            if stored.client_order_id == client_order_id:
                return stored
        return None

    def record_fills(self, order: StoredOrder, fills: Sequence[MatchedFill]) -> None:
        if not fills:
            return
        existing = self._order_fills.setdefault(order.order.order_id, [])
        existing.extend(fills)
        self._fills.extend(fills)
        order.touch()

    def list_orders(self) -> Sequence[StoredOrder]:
        return list(self._orders.values())

    def list_fills(self) -> Sequence[MatchedFill]:
        return list(self._fills)

    def update_price(self, symbol: str, price: float) -> None:
        self._last_prices[symbol] = float(price)

    def get_price(self, symbol: str) -> float | None:
        return self._last_prices.get(symbol)

    async def publish_event(self, payload: Mapping[str, object]) -> None:
        await self._publisher.publish(self.orders_channel, payload)

    @property
    def orders_channel(self) -> str:
        return f"backtest.{self.run_id}.orders"


class BacktestOrdersRegistry:
    """Registry managing order contexts for active backtest runs."""

    def __init__(self) -> None:
        self._contexts: MutableMapping[str, RunOrdersContext] = {}
        self._lock = asyncio.Lock()

    async def register(
        self,
        run_id: str,
        matcher: OrderMatcher,
        ledger: AccountLedger,
        publisher: CompositeOrdersPublisher,
    ) -> RunOrdersContext:
        context = RunOrdersContext(run_id, matcher, ledger, publisher)
        async with self._lock:
            self._contexts[run_id] = context
        return context

    async def unregister(self, run_id: str) -> None:
        async with self._lock:
            self._contexts.pop(run_id, None)

    async def get(self, run_id: str) -> RunOrdersContext | None:
        async with self._lock:
            return self._contexts.get(run_id)

    async def update_price(self, run_id: str, symbol: str, price: float) -> None:
        context = await self.get(run_id)
        if context is not None:
            context.update_price(symbol, price)
