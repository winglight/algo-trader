import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orders.service import OrderExecutionService


@pytest.mark.asyncio
async def test_idle_order_flush_waits_for_actual_buffered_update():
    service = SimpleNamespace(_flush_event=asyncio.Event(), _flush_interval=.001,
                              _flush_order_updates=AsyncMock())
    task = asyncio.create_task(OrderExecutionService._flush_order_updates_loop(service))
    try:
        await asyncio.sleep(.025)
        service._flush_order_updates.assert_not_awaited()
        service._flush_event.set()
        async with asyncio.timeout(1):
            while service._flush_order_updates.await_count == 0:
                await asyncio.sleep(0)
        await asyncio.sleep(.025)
        service._flush_order_updates.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
