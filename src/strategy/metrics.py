"""Strategy metrics collection and summarisation utilities."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping

__all__ = [
    "FillEvent",
    "StrategyMetricsStore",
    "InMemoryMetricsStore",
    "StrategyPerformanceService",
    "StrategyMetricsScheduler",
]


@dataclass(slots=True)
class FillEvent:
    """A trade fill emitted by a running strategy."""

    strategy_id: str
    timestamp: datetime
    quantity: float
    price: float
    side: str
    pnl: float
    order_id: str | None = None
    metadata: Mapping[str, Any] | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload = {
            "strategy_id": self.strategy_id,
            "timestamp": self.timestamp.isoformat(),
            "quantity": self.quantity,
            "price": self.price,
            "side": self.side,
            "pnl": self.pnl,
        }
        if self.order_id is not None:
            payload["order_id"] = self.order_id
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


class StrategyMetricsStore:
    """Interface for metrics persistence backends."""

    async def set_realtime_metrics(self, strategy_id: str, metrics: Mapping[str, Any]) -> None:
        raise NotImplementedError

    async def get_realtime_metrics(self, strategy_id: str) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def set_performance_summary(
        self, strategy_id: str, period: str, summary: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_performance_summary(
        self, strategy_id: str, period: str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def append_fill(self, strategy_id: str, fill: FillEvent) -> None:
        raise NotImplementedError

    async def list_fills(
        self, strategy_id: str, *, start: datetime | None = None
    ) -> List[FillEvent]:
        raise NotImplementedError


class InMemoryMetricsStore(StrategyMetricsStore):
    """A metrics store backed by dictionaries, primarily for testing."""

    def __init__(self) -> None:
        self.realtime: Dict[str, Dict[str, Any]] = {}
        self.performance: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.fills: Dict[str, List[FillEvent]] = {}

    async def set_realtime_metrics(self, strategy_id: str, metrics: Mapping[str, Any]) -> None:
        self.realtime[strategy_id] = dict(metrics)

    async def get_realtime_metrics(self, strategy_id: str) -> Mapping[str, Any] | None:
        return self.realtime.get(strategy_id)

    async def set_performance_summary(
        self, strategy_id: str, period: str, summary: Mapping[str, Any]
    ) -> None:
        self.performance.setdefault(strategy_id, {})[period] = dict(summary)

    async def get_performance_summary(
        self, strategy_id: str, period: str
    ) -> Mapping[str, Any] | None:
        return self.performance.get(strategy_id, {}).get(period)

    async def append_fill(self, strategy_id: str, fill: FillEvent) -> None:
        self.fills.setdefault(strategy_id, []).append(fill)

    async def list_fills(
        self, strategy_id: str, *, start: datetime | None = None
    ) -> List[FillEvent]:
        events = self.fills.get(strategy_id, [])
        if start is None:
            return list(events)
        return [event for event in events if event.timestamp >= start]


class StrategyPerformanceService:
    """Aggregate fill events into performance metrics."""

    def __init__(
        self,
        store: StrategyMetricsStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock or datetime.utcnow

    async def update_on_fill(self, strategy_id: str, fill: FillEvent) -> None:
        await self._store.append_fill(strategy_id, fill)

    async def summarize(self, strategy_id: str, period: str) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        summary = self._compute_summary(fills)
        await self._store.set_performance_summary(strategy_id, period, summary)
        return summary

    async def list_orders(
        self, strategy_id: str, period: str, page: int = 1, page_size: int = 50
    ) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        fills.sort(key=lambda event: event.timestamp, reverse=True)
        offset = (page - 1) * page_size
        page_items = fills[offset : offset + page_size]
        return {
            "items": [event.as_dict() for event in page_items],
            "total": len(fills),
            "page": page,
            "page_size": page_size,
            "has_next": offset + page_size < len(fills),
        }

    async def get_realtime_metrics(self, strategy_id: str) -> Mapping[str, Any] | None:
        return await self._store.get_realtime_metrics(strategy_id)

    async def publish_realtime_metrics(self, strategy_id: str, metrics: Mapping[str, Any]) -> None:
        await self._store.set_realtime_metrics(strategy_id, metrics)

    def _period_start(self, period: str) -> datetime | None:
        period = period.lower()
        if period in {"all", "lifetime"}:
            return None
        now = self._clock()
        if period == "day":
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "week":
            start_of_week = now - timedelta(days=now.weekday())
            return start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "month":
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if period in {"year", "ytd"}:
            return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        if period.endswith("d") and period[:-1].isdigit():
            days = int(period[:-1])
            return now - timedelta(days=days)
        if period.endswith("w") and period[:-1].isdigit():
            weeks = int(period[:-1])
            return now - timedelta(weeks=weeks)
        raise ValueError(f"Unsupported period: {period}")

    @staticmethod
    def _compute_summary(fills: Iterable[FillEvent]) -> Dict[str, Any]:
        fills = list(fills)
        trade_count = len(fills)
        if trade_count == 0:
            return {
                "trade_count": 0,
                "win_trades": 0,
                "loss_trades": 0,
                "total_pnl": 0.0,
                "avg_win": 0.0,
                "avg_loss": 0.0,
                "profit_factor": 0.0,
                "win_rate": 0.0,
            }

        wins = [fill for fill in fills if fill.pnl > 0]
        losses = [fill for fill in fills if fill.pnl < 0]
        total_pnl = sum(fill.pnl for fill in fills)
        total_profit = sum(fill.pnl for fill in wins)
        total_loss = -sum(fill.pnl for fill in losses)
        win_trades = len(wins)
        loss_trades = len(losses)

        avg_win = total_profit / win_trades if win_trades else 0.0
        avg_loss = total_loss / loss_trades if loss_trades else 0.0
        profit_factor = (total_profit / total_loss) if total_loss else (float("inf") if total_profit else 0.0)
        win_rate = win_trades / trade_count if trade_count else 0.0

        return {
            "trade_count": trade_count,
            "win_trades": win_trades,
            "loss_trades": loss_trades,
            "total_pnl": total_pnl,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "win_rate": win_rate,
        }


class StrategyMetricsScheduler:
    """Background scheduler that refreshes strategy metrics periodically."""

    def __init__(
        self,
        performance_service: StrategyPerformanceService,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        self._performance_service = performance_service
        self._interval = interval_seconds
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._stop_signals: Dict[str, asyncio.Event] = {}

    async def start_realtime_metrics(self, strategy_id: str) -> None:
        if strategy_id in self._tasks:
            return
        stop_event = asyncio.Event()
        self._stop_signals[strategy_id] = stop_event
        task = asyncio.create_task(self._refresh_loop(strategy_id, stop_event))
        self._tasks[strategy_id] = task

    async def stop_realtime_metrics(self, strategy_id: str) -> None:
        stop_event = self._stop_signals.pop(strategy_id, None)
        if stop_event is not None:
            stop_event.set()
        task = self._tasks.pop(strategy_id, None)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

    async def shutdown(self) -> None:
        for strategy_id in list(self._tasks):
            await self.stop_realtime_metrics(strategy_id)

    async def _refresh_loop(self, strategy_id: str, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            summary = await self._performance_service.summarize(strategy_id, "day")
            await self._performance_service.publish_realtime_metrics(strategy_id, summary)
            await asyncio.sleep(self._interval)
