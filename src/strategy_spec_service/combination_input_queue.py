"""One acquisition lane for combination reports, shared by service replicas.

The durable report jobs remain the work queue. This gate covers only external
input reads, not the pure CPU replay. An asyncio FIFO lock provides local
backpressure; a dedicated database row lock prevents another process from
fetching report inputs at the same time. The transaction locks no business rows
and is released on success, failure, cancellation or connection termination.
There is no expiring lease that could allow a slow read to overlap its successor.
"""
from __future__ import annotations

import asyncio


class CombinationInputQueue:
    def __init__(self, session_factory):
        self._session_factory = session_factory
        self._turn = asyncio.Lock()

    async def run(self, read, /, *args, **kwargs):
        # Construct the read coroutine only after acquiring the lane: cancelled
        # waiters must not leave an unawaited or already-started network request.
        async with self._turn:
            async with self._session_factory() as session:
                lane = (await session.execute(
                    "SELECT queue_id FROM report_combination_input_queue WHERE queue_id=1 FOR UPDATE"
                )).mappings().first()
                if lane is None:
                    raise RuntimeError("REPORT_INPUT_QUEUE_UNAVAILABLE")
                return await read(*args, **kwargs)
