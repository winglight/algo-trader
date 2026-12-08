import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from src.server.license_events import LicenseMonitor


def state():
    now = datetime.now(timezone.utc)
    return {'environment_id': 'synthetic', 'runtime_lease': {'cloud_lease_id': 'lease',
        'expires_at': (now+timedelta(days=1)).isoformat(),
        'offline_hard_deadline_at': (now+timedelta(days=2)).isoformat()}}


class Signals:
    def __init__(self): self.queue = asyncio.Queue()
    async def open(self): return self
    async def wait(self): return await self.queue.get()


class Manager:
    def __init__(self):
        self.value = state()
        self.reads = 0
        self.writes = []
    def invalidate_state_cache(self): pass
    def snapshot(self):
        self.reads += 1
        return self.value
    async def cache_runtime_state(self, _redis, *, state):
        self.writes.append(state)
        return True


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate(): await asyncio.sleep(.001)


@pytest.mark.asyncio
async def test_idle_waits_without_state_queries_and_only_relevant_event_replays():
    manager, signals, stop = Manager(), Signals(), asyncio.Event()
    broadcast, refresh = AsyncMock(), Mock()
    monitor = LicenseMonitor(manager, signals=signals, redis_client=object(), refresh=refresh,
        broadcast=broadcast, enabled=lambda state: False)
    task = asyncio.create_task(monitor.run(stop))
    try:
        await until(lambda: broadcast.await_count == 1)
        for _ in range(20): await asyncio.sleep(0)
        assert manager.reads == len(manager.writes) == 1
        signals.queue.put_nowait([('service.registry', 'unrelated')])
        for _ in range(20): await asyncio.sleep(0)
        assert manager.reads == 1
        signals.queue.put_nowait([('license.state', 'license-key')])
        await until(lambda: broadcast.await_count == 2)
        assert manager.reads == 2
        refresh.assert_not_called()
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_cache_lease_keepalive_only_writes_frozen_evidence():
    manager, stop = Manager(), asyncio.Event()
    broadcast = AsyncMock()
    monitor = LicenseMonitor(manager, signals=Signals(), redis_client=object(), refresh=Mock(),
        broadcast=broadcast, enabled=lambda state: False, cache_ttl=.02)
    task = asyncio.create_task(monitor.run(stop))
    try:
        await until(lambda: len(manager.writes) >= 3)
        assert manager.reads == broadcast.await_count == 1
        assert all(row == manager.value for row in manager.writes)
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_failed_startup_refresh_never_schedules_hourly_queries():
    manager, stop = Manager(), asyncio.Event()
    manager.value['cloud_authorization'] = {'enabled': True}
    refresh = Mock(side_effect=ValueError('business refused'))
    monitor = LicenseMonitor(manager, signals=Signals(), redis_client=object(), refresh=refresh,
        broadcast=AsyncMock(), enabled=lambda state: True)
    task = asyncio.create_task(monitor.run(stop))
    try:
        await until(lambda: bool(manager.writes))
        for _ in range(20): await asyncio.sleep(0)
        refresh.assert_called_once()
        assert manager.reads == 1
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [lambda state: bool(state['environment_id']), lambda: True])
async def test_lease_renewal_due_is_attempted_once_not_rearmed_after_refusal(enabled):
    manager = Manager()
    refresh = Mock(side_effect=ValueError('renew refused'))
    monitor = LicenseMonitor(manager, signals=None, redis_client=None, refresh=refresh,
        broadcast=AsyncMock(), enabled=enabled)
    monitor.state = {**manager.value, 'runtime_lease': {**manager.value['runtime_lease'],
        'expires_at': (datetime.now(timezone.utc)+timedelta(seconds=299)).isoformat()}}
    await monitor.due()
    await monitor.due()
    refresh.assert_called_once()
    assert manager.reads == 0
