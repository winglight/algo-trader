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


@pytest.mark.asyncio
async def test_subscription_error_restores_the_worker_and_successful_idle_does_not_poll(monkeypatch):
    signals = Signals()
    signals.open = AsyncMock(side_effect=[RuntimeError('source subscription rejected'), signals])
    collector = OptionJournalCollector(None, None, None, signals=signals)
    collector.run_once = AsyncMock()
    original_sleep = asyncio.sleep
    delays = []
    async def backoff(delay):
        if delay:
            delays.append(delay)
        await original_sleep(0)
    monkeypatch.setattr(asyncio, 'sleep', backoff)
    worker = asyncio.create_task(collector.run())
    try:
        await until(lambda: collector.run_once.await_count == 1)
        for _ in range(20):
            await original_sleep(0)
        assert signals.open.await_count == 2 and not worker.done()
        assert delays == [1] and collector.run_once.await_count == 1
        signals.queue.put_nowait([('runner.options.journal', 'account-key')])
        await until(lambda: collector.run_once.await_count == 2)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_catch_up_only_replays_received_facts():
    from types import SimpleNamespace

    collector = OptionJournalCollector(None, None, None)
    receipt = {'observed_runner_head': 0, 'consumed_sequence': 0}
    collector.collect = AsyncMock(return_value=receipt)
    collector._replay_retained = AsyncMock()
    collector.account_fees = SimpleNamespace(collect=AsyncMock(side_effect=AssertionError('fee download')))
    collector.account = SimpleNamespace(snapshot=AsyncMock(side_effect=AssertionError('position comparison')))
    target = object()
    assert await collector.catch_up(target) == receipt
    collector._replay_retained.assert_awaited_once_with(target, refresh_identity=True)
    collector.account_fees.collect.assert_not_awaited()
    collector.account.snapshot.assert_not_awaited()
