"""Backtest metrics engine built on top of strategy performance service."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import AsyncIterator, Dict, Mapping, Sequence

from src.strategy.metrics import StrategyPerformanceService

__all__ = ["MetricsEngine"]


class MetricsEngine:
    """Aggregate fills into metrics snapshots and stream incremental updates."""

    def __init__(
        self,
        performance_service: StrategyPerformanceService,
        *,
        default_period: str = "all",
    ) -> None:
        self._service = performance_service
        self._default_period = default_period
        self._subscriber_lock = asyncio.Lock()
        self._subscribers: Dict[str, set[asyncio.Queue[dict[str, object]]]] = defaultdict(set)
        self._service.set_runtime_observer(self._handle_runtime_snapshot)

    async def compute_periodic(
        self, run_id: str, *, periods: Sequence[str] | None = None
    ) -> Mapping[str, Mapping[str, object]]:
        """Refresh cached metrics for the provided ``periods``."""

        refreshed = await self._service.refresh_from_database(run_id, periods=periods)
        payload = {
            "type": "periodic",
            "run_id": run_id,
            "periods": {
                period: dict(summary) for period, summary in refreshed.items()
            },
        }
        await self._broadcast(run_id, payload)
        return refreshed

    async def get_snapshot(
        self, run_id: str, *, period: str | None = None
    ) -> Mapping[str, object]:
        """Return the cached snapshot for ``period`` (defaults to ``all``)."""

        target_period = period or self._default_period
        snapshot = await self._service.metrics_snapshot(run_id, target_period)
        return {
            "type": "snapshot",
            "run_id": run_id,
            "period": target_period,
            "data": dict(snapshot),
        }

    async def stream_updates(self, run_id: str) -> AsyncIterator[Mapping[str, object]]:
        """Yield metrics updates for ``run_id`` including the initial snapshot."""

        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=20)
        initial = await self.get_snapshot(run_id)
        await queue.put(dict(initial))

        async with self._subscriber_lock:
            self._subscribers[run_id].add(queue)

        try:
            while True:
                payload = await queue.get()
                yield payload
        finally:
            async with self._subscriber_lock:
                subscribers = self._subscribers.get(run_id)
                if subscribers and queue in subscribers:
                    subscribers.remove(queue)
                    if not subscribers:
                        self._subscribers.pop(run_id, None)

    async def publish_runtime_snapshot(
        self, run_id: str, snapshot: Mapping[str, object]
    ) -> None:
        """Forward a runtime snapshot to subscribers and cache via the service."""

        await self._service.publish_runtime_snapshot(run_id, snapshot)
        payload = {
            "type": "runtime",
            "run_id": run_id,
            "snapshot": dict(snapshot),
        }
        await self._broadcast(run_id, payload)

    async def _handle_runtime_snapshot(
        self, run_id: str, snapshot: Mapping[str, object]
    ) -> None:
        await self._broadcast(
            str(run_id),
            {
                "type": "runtime",
                "run_id": str(run_id),
                "snapshot": dict(snapshot),
            },
        )

    async def _broadcast(self, run_id: str, payload: Mapping[str, object]) -> None:
        message = dict(payload)
        async with self._subscriber_lock:
            subscribers = list(self._subscribers.get(run_id, ()))
        for queue in subscribers:
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                try:
                    queue.put_nowait(message)
                except asyncio.QueueFull:
                    continue
