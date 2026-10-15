import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.options_service.performance import LocalPerformance
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_idle_performance_never_repeats_reads_and_ignores_its_own_output():
    projection = LocalPerformance(N(repository=object()))
    projection.run_once = AsyncMock()
    signals = MemoryChangeSignals()
    task = asyncio.create_task(projection.run(signals))
    try:
        await until(lambda: projection.run_once.await_count == 1)
        signals.notify('options.local', 'user')
        signals.notify('options.workspace', 'basket')
        for _ in range(20):
            await asyncio.sleep(0)
        assert projection.run_once.await_count == 1
        signals.notify('orders.options.facts', 'account')
        await until(lambda: projection.run_once.await_count == 2)
        projection.run_once.assert_awaited_with(keys={'account'})
        signals.notify('options.performance', 'basket')
        await until(lambda: projection.run_once.await_count == 3)
        projection.run_once.assert_awaited_with(keys={'basket'})
        signals.notify('runtime.resync')
        await until(lambda: projection.run_once.await_count == 4)
        projection.run_once.assert_awaited_with(keys=None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_saved_lease_expiry_emits_once_and_never_reads_the_projection():
    projection = LocalPerformance(N(repository=object()))
    signals = projection.signals = MemoryChangeSignals()
    expires = datetime.utcnow()+timedelta(milliseconds=10)
    projection.lease_deadline('round', 'basket', expires)
    await until(lambda: bool(signals.events))
    for _ in range(20):
        projection.lease_deadline('round', 'basket', expires)
    await asyncio.sleep(.03)
    assert signals.events == [('options.performance', 'basket')]
    assert not projection.lease_timers
