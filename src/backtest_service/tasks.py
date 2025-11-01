"""Utilities for tracking asynchronous backtest tasks."""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Dict

__all__ = ["BacktestTaskRegistry"]


class BacktestTaskRegistry:
    """Maintain a mapping of run identifiers to asyncio tasks."""

    def __init__(self) -> None:
        self._tasks: Dict[str, asyncio.Task[object]] = {}
        self._lock = asyncio.Lock()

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
                return None

            awaitable = coro() if callable(coro) else coro
            task = asyncio.create_task(awaitable)
            self._tasks[run_id] = task
            task.add_done_callback(lambda _: asyncio.create_task(self._cleanup(run_id)))
            return task

    async def cancel(self, run_id: str) -> bool:
        """Cancel the task registered for ``run_id`` if present."""

        async with self._lock:
            task = self._tasks.pop(run_id, None)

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
