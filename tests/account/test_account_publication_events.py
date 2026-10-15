import asyncio
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.queue_manager import TaskQueue, QueueSettings
from src.account.service import AccountDataService, _SubscriptionScheduler
from src.account.config import AccountServiceSettings
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_account_scheduler_never_enqueues_another_capture_just_because_time_passed():
    queue = TaskQueue(QueueSettings(name='account-source-only'))
    publish = AsyncMock()
    scheduler = _SubscriptionScheduler(queue, interval=.01, publish_callback=publish)
    await scheduler.start()
    try:
        await until(lambda: publish.await_count == 1)
        await asyncio.sleep(.12)
        assert publish.await_count == 1
        await scheduler.enqueue_publish()
        await until(lambda: publish.await_count == 2)
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_account_business_failure_waits_for_a_real_request_instead_of_queue_replaying_reads():
    queue = TaskQueue(QueueSettings(name='account-failed-source'))
    publish = AsyncMock(side_effect=RuntimeError('Native evidence unavailable'))
    scheduler = _SubscriptionScheduler(queue, interval=.01, publish_callback=publish)
    await scheduler.start()
    try:
        await until(lambda: publish.await_count == 1)
        await asyncio.sleep(.12)
        assert publish.await_count == 1 and queue.inflight() == 0
        await scheduler.enqueue_publish()
        await until(lambda: publish.await_count == 2)
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_account_cache_and_runtime_health_are_not_read_repeatedly_while_idle():
    service = AccountDataService(AccountServiceSettings(subscription_poll_interval=.01), ib_client_factory=None)
    service._cache.get = AsyncMock(return_value=(None, ()))
    service._ensure_autonomous_runtime = AsyncMock()
    service._start_publisher_loop()
    service._start_autonomous_watchdog()
    try:
        await until(lambda: service._cache.get.await_count == 1)
        await asyncio.sleep(.12)
        service._cache.get.assert_awaited_once()
        service._ensure_autonomous_runtime.assert_not_awaited()
        service._notify_autonomous_runtime()
        await until(lambda: service._ensure_autonomous_runtime.await_count == 1)
        await asyncio.sleep(.12)
        assert service._ensure_autonomous_runtime.await_count == 1
    finally:
        service._closing = True
        await service._stop_autonomous_watchdog()
        await service._stop_publisher()
