"""Utilities for tracking asynchronous backtest tasks."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Dict
from importlib.util import find_spec

if find_spec("src.shared.metrics") is not None:
    from src.shared.metrics import ObservabilityMetrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover
    from shared.metrics import ObservabilityMetrics
else:  # pragma: no cover - fallback when executed within the src package
    from src.shared.metrics import ObservabilityMetrics

__all__ = ["BacktestTaskRegistry"]


class BacktestTaskRegistry:
    """Maintain a mapping of run identifiers to asyncio tasks."""

    def __init__(
        self,
        observability: ObservabilityMetrics | None = None,
    ) -> None:
        self._tasks: Dict[str, asyncio.Task[object]] = {}
        self._lock = asyncio.Lock()
        self._observability = observability

    def _update_active_metric(self) -> None:
        if self._observability is None:
            return
        self._observability.set_active_runs(len(self._tasks))

    def attach_observability(self, observability: ObservabilityMetrics | None) -> None:
        """Attach or replace the observability sink used for metrics updates."""

        self._observability = observability
        self._update_active_metric()

    async def register(
        self,
        run_id: str,
        coro: Awaitable[object] | Callable[[], Awaitable[object]] | None = None,
    ) -> asyncio.Task[object] | None:
        """Register a task for ``run_id``.

        ``coro`` may be an awaitable object or a coroutine factory. When ``None``
        is supplied the registry simply ensures any existing task mapping is
        cleared without spawning a new task.
        """

        async with self._lock:
            existing = self._tasks.pop(run_id, None)
            if existing is not None:
                existing.cancel()

            if coro is None:
                self._update_active_metric()
                return None

            awaitable = coro() if callable(coro) else coro
            task = asyncio.create_task(awaitable)
            self._tasks[run_id] = task
            task.add_done_callback(lambda _: asyncio.create_task(self._cleanup(run_id)))
            self._update_active_metric()
            return task

    async def cancel(self, run_id: str) -> bool:
        """Cancel the task registered for ``run_id`` if present."""

        async with self._lock:
            task = self._tasks.pop(run_id, None)
            self._update_active_metric()

        if task is None:
            return False

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return True
        return task.done()

    async def _cleanup(self, run_id: str) -> None:
        async with self._lock:
            task = self._tasks.get(run_id)
            if task is None:
                return
            if task.cancelled() or task.done():
                self._tasks.pop(run_id, None)
                self._update_active_metric()
