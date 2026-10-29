import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.orders.options_collector import OptionJournalCollector
from src.risk_service.exposure_account_collector import ExposureAccountCollector
from src.risk_service.options_runtime import GuardianRuntime


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,method,projection', [
    (RunnerOptionActivityWorker, 'changes', 'notified'),
    (OptionJournalCollector, 'run', '_notified'),
    (ExposureAccountCollector, 'run', '_project_notified'),
    (GuardianRuntime, 'changes', 'sync_notified'),
])
@pytest.mark.parametrize('fail_at', ['open', 'wait'])
async def test_source_rejection_recovers_without_ending_the_owning_service(owner, method, projection, fail_at):
    queue = asyncio.Queue()
    failed = False
    signals = SimpleNamespace()
    async def open_source():
        nonlocal failed
        if fail_at == 'open' and not failed:
            failed = True
            raise ValueError('source temporarily rejects subscription')
        return signals
    async def wait_source():
        nonlocal failed
        if fail_at == 'wait' and not failed:
            failed = True
            raise ValueError('source temporarily rejects subscription')
        return await queue.get()
    signals.open = AsyncMock(side_effect=open_source)
    signals.wait = AsyncMock(side_effect=wait_source)
    process = AsyncMock()
    instance = SimpleNamespace(signals=signals, ready=asyncio.Event(), transport_ready=False,
                               **{projection:process})
    worker = asyncio.create_task(getattr(owner, method)(instance))
    expected = 1 if fail_at == 'open' else 2
    async def until(count):
        async with asyncio.timeout(5):
            while process.await_count < count:
                await asyncio.sleep(.01)
    try:
        await until(expected)
        assert signals.open.await_count == 2 and not worker.done()
        queue.put_nowait([('runtime.resync', '*')])
        await until(expected + 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert process.await_count == expected + 1 and signals.open.await_count == 2
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
