import asyncio
from unittest.mock import AsyncMock
import pytest
from src.server.service_status_events import run_service_status_events
from tests.orders.test_options_journal_push import Signals,until


@pytest.mark.asyncio
async def test_status_refresh_waits_for_actual_topology_or_connection_and_ignores_price_outputs():
    signals,refresh = Signals(),AsyncMock()
    task = asyncio.create_task(run_service_status_events(None,refresh,signals=signals))
    try:
        await until(lambda:refresh.await_count == 1)
        signals.queue.put_nowait([('options.account','account'),('orders.cash.record','1')])
        await asyncio.sleep(.04)
        assert refresh.await_count == 1
        for expected,topic in enumerate(('service.registry','service.ready','runner.connection','runtime.resync'),2):
            signals.queue.put_nowait([(topic,'*')])
            await until(lambda:refresh.await_count == expected)
        await asyncio.sleep(.04)
        assert refresh.await_count == 5
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
