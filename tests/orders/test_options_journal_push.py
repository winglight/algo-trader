import asyncio
from unittest.mock import AsyncMock

import pytest

from src.orders.options_collector import OptionJournalCollector


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opens = 0

    async def open(self):
        self.opens += 1
        return self

    async def wait(self):
        return await self.queue.get()


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_journal_worker_blocks_when_idle_and_wakes_only_for_committed_source_changes():
    signals = Signals()
    collector = OptionJournalCollector(None, None, None, signals=signals)
    collector.run_once = AsyncMock()
    worker = asyncio.create_task(collector.run())
    try:
        await until(lambda: collector.run_once.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert collector.run_once.await_count == 1
        signals.queue.put_nowait([('options.local', '*')])
        for _ in range(10):
            await asyncio.sleep(0)
        assert collector.run_once.await_count == 1
        for i, topic in enumerate(('runner.options.journal', 'options.account', 'orders.options.context'), 2):
            signals.queue.put_nowait([(topic, 'account-key')])
            await until(lambda: collector.run_once.await_count == i)
            collector.run_once.assert_awaited_with(account_keys={'account-key'}, drain=True)
        assert signals.opens == 1
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: collector.run_once.await_count == 5)
        collector.run_once.assert_awaited_with(account_keys=None, drain=True)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_startup_drains_account_pages_and_failed_projection_waits_for_another_event():
    collector = OptionJournalCollector(None, None, None)
    pages = []
    async def run_once(**kwargs):
        pages.append(kwargs)
        collector._after_account = 'next-page' if len(pages) == 1 else ''
    collector.run_once = run_once
    await collector._notified()
    assert len(pages) == 2
    collector.run_once = AsyncMock(side_effect=ConnectionError('DB unavailable'))
    await collector._notified()
    for _ in range(20):
        await asyncio.sleep(0)
    collector.run_once.assert_awaited_once()
