import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.options_service.exchange_pull import LocalInboxPuller
from tests.orders.test_options_journal_push import until


class Transport:
    def __init__(self):
        self.queue, self.opened, self.closed = asyncio.Queue(), [], 0
    async def exchange_events(self, **kwargs):
        self.opened.append(kwargs)
        try:
            while True:
                yield await self.queue.get()
        finally:
            self.closed += 1


def receiver():
    puller = object.__new__(LocalInboxPuller)
    puller.subject = 'owner'
    puller.transport = Transport()
    puller.repository = N(events=N(signals=None))
    puller.imports = N(reader=N(audience=N(instance_id='local', environment='LIVE')))
    puller.replay, puller.failed = AsyncMock(return_value=None), AsyncMock()
    return puller


def change(type='exchange.resync', cursor='opaque'):
    return N(type=type, cursor=cursor, code='EXCHANGE_PAIRING_REQUIRED' if type=='exchange.closed' else None)


@pytest.mark.asyncio
async def test_inbox_has_one_blocking_subscription_and_replays_only_pushed_invalidations():
    puller = receiver()
    task = asyncio.create_task(puller.run())
    try:
        await until(lambda: bool(puller.transport.opened))
        puller.replay.assert_not_awaited()
        await puller.transport.queue.put(change())
        await until(lambda: puller.replay.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert puller.replay.await_count == 1 and len(puller.transport.opened) == 1
        await puller.transport.queue.put(change('exchange.changed', 'cursor-2'))
        await until(lambda: puller.replay.await_count == 2)
        await puller.transport.queue.put(change('exchange.closed', 'cursor-3'))
        await asyncio.wait_for(task, 1)
        puller.failed.assert_awaited_once_with('EXCHANGE_PAIRING_REQUIRED')
        assert puller.replay.await_count == 2 and len(puller.transport.opened) == 1 and puller.transport.closed == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_inbox_sql_failure_does_not_become_a_timed_catalog_or_sql_retry():
    puller = receiver()
    puller.replay.side_effect = ConnectionError('Database unavailable')
    task = asyncio.create_task(puller.run())
    try:
        await puller.transport.queue.put(change())
        await until(lambda: puller.failed.await_count == 1)
        await asyncio.sleep(.55)
        assert puller.replay.await_count == 1 and len(puller.transport.opened) == 1
        puller.replay.side_effect = None
        await puller.transport.queue.put(change('exchange.changed'))
        await until(lambda: puller.replay.await_count == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_inbox_recovers_a_saved_lease_at_its_deadline_once_without_scanning_idle_state():
    puller = receiver()
    puller.replay.side_effect = [datetime.now(timezone.utc)+timedelta(milliseconds=20), None]
    task = asyncio.create_task(puller.run())
    try:
        await puller.transport.queue.put(change())
        await until(lambda: puller.replay.await_count == 2)
        await asyncio.sleep(.04)
        assert puller.replay.await_count == 2 and len(puller.transport.opened) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
