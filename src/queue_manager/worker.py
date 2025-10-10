"""Utilities for consuming tasks from :mod:`queue_manager` queues."""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from .queue import QueueEmpty, QueueMessage, TaskQueue

__all__ = ["QueueWorker"]

LOGGER = logging.getLogger(__name__)


class QueueWorker:
    """Process messages from a :class:`TaskQueue` using a handler coroutine."""

    def __init__(
        self,
        queue: TaskQueue,
        handler: Callable[[QueueMessage], Awaitable[None]],
        *,
        concurrency: int = 1,
        poll_interval: float = 0.2,
        acknowledge_on_success: bool = True,
    ) -> None:
        self._queue = queue
        self._handler = handler
        self._concurrency = max(1, concurrency)
        self._poll_interval = max(poll_interval, 0.01)
        self._ack_on_success = acknowledge_on_success
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = asyncio.Event()

    async def start(self) -> None:
        """Start the worker if it is not already running."""

        if self._running.is_set():
            return
        self._running.set()
        for _ in range(self._concurrency):
            task = asyncio.create_task(self._run_loop())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        """Stop the worker and wait for active tasks to finish."""

        if not self._running.is_set():
            return
        self._running.clear()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._queue.requeue_inflight()

    async def _run_loop(self) -> None:
        while self._running.is_set():
            try:
                message = await self._queue.dequeue(timeout=self._poll_interval)
            except QueueEmpty:
                await asyncio.sleep(self._poll_interval)
                continue

            try:
                await self._handler(message)
            except Exception:  # pragma: no cover - propagated via logging
                LOGGER.exception("Worker handler raised an exception for %s", message.id)
                await self._queue.nack(message.id, requeue=True)
            else:
                if self._ack_on_success:
                    await self._queue.ack(message.id)
        return
