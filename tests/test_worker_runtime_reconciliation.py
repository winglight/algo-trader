"""No production transport: Studio lifecycle and incomplete pool regression tests."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tools import service_watchdog as watchdog
from tools import watchdog_events
from tools.watchdog_events import WatchdogEvents


class Done(Exception):
    pass


async def consume_once(consume):
    try:
        await consume()
    except Done:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['cloud-strategy-studio-service', 'custom-studio'])
@pytest.mark.parametrize('action', ['start', 'health_status: healthy'])
async def test_studio_lifecycle_wakes_worker_reconciliation(monkeypatch, source, action):
    monkeypatch.setenv('STRATEGY_STUDIO_WORKER_SOURCE_CONTAINER', source)
    class Controller:
        def __init__(self, **kwargs):
            pass
        async def stream_events(self, **kwargs):
            yield {'Actor': {'Attributes': {'name': source}}, 'Action': action}
            raise Done()
    monkeypatch.setattr(watchdog_events, 'DockerRuntimeController', Controller)
    events = WatchdogEvents()
    events._recover_transport = consume_once
    await events._docker('', {source: 'cloud-strategy-studio'}, True)
    assert events.pending['worker-pool'] == {'*'}
    await events.close()


@pytest.mark.asyncio
async def test_trading_docker_lifecycle_does_not_wake_studio_pool(monkeypatch):
    class Controller:
        def __init__(self, **kwargs):
            pass
        async def stream_events(self, **kwargs):
            yield {'Actor': {'Attributes': {'name': 'algo-trader-orders'}}, 'Action': 'start'}
            raise Done()
    monkeypatch.setattr(watchdog_events, 'DockerRuntimeController', Controller)
    events = WatchdogEvents()
    events._recover_transport = consume_once
    await events._docker('', {'algo-trader-orders': 'orders'}, True)
    assert 'worker-pool' not in events.pending
    await events.close()


@pytest.mark.asyncio
async def test_worker_pool_has_docker_source_without_service_targets(monkeypatch):
    monkeypatch.setenv('STRATEGY_STUDIO_WORKER_DOCKER_HOST', 'unix:///isolated.sock')
    events = WatchdogEvents()
    events._docker = AsyncMock()
    events.start([], worker_pool=True)
    await asyncio.gather(*events.tasks)
    events._docker.assert_awaited_once_with('unix:///isolated.sock', {}, True)
    await events.close()


@pytest.mark.asyncio
async def test_runtime_gap_wakes_worker_reconciliation():
    class Cursor:
        async def wait(self):
            if getattr(self, 'sent', False):
                raise Done()
            self.sent = True
            return [('runtime.resync', '*')]
    signals = SimpleNamespace(open=AsyncMock(return_value=Cursor()))
    events = WatchdogEvents()
    events._recover_transport = consume_once
    events.notify = Mock()
    await events._redis(signals, [], True)
    assert events.notify.call_args_list.count((('worker-pool',), {})) == 2
    await events.close()


@pytest.mark.asyncio
async def test_pool_managers_own_publication_is_not_a_reconcile_trigger():
    class Cursor:
        async def wait(self):
            if getattr(self, 'sent', False):
                raise Done()
            self.sent = True
            return [('worker.pool.updated', '*'), ('service.registry', 'orders')]
    events = WatchdogEvents()
    events._recover_transport = consume_once
    events.notify = Mock()
    await events._redis(SimpleNamespace(open=AsyncMock(return_value=Cursor())), [], True)
    assert events.notify.call_args_list.count((('worker-pool',), {})) == 1
    await events.close()


@pytest.mark.parametrize('pending', [
    {'succeeded': False, 'blocked': False, 'phase': 'FAILED', 'return_code': 1},
    {'succeeded': False, 'blocked': False, 'phase': 'UNKNOWN', 'timed_out': True},
    {'succeeded': True, 'blocked': False, 'phase': 'PENDING',
     'pool_result': {'deferred_active': 8, 'preserved_unreachable': 0, 'draining': 0}},
    OSError('mock manager launch unavailable token=do-not-log-this-value'),
])
@pytest.mark.parametrize('source_change_during_retry', [False, True])
def test_unfinished_reconcile_retries_until_applied_then_stays_idle(monkeypatch, pending, source_change_during_retry):
    calls = {'pool': 0, 'batches': 0}
    failed_attempts = 2 if source_change_during_retry else 1
    now = datetime(2026, 10, 22, 12, 35, 23, tzinfo=timezone.utc)
    class Sources(WatchdogEvents):
        def __init__(self):
            super().__init__(clock=lambda: now)
        def start(self, *args, **kwargs):
            self.notify('startup')
        async def next(self):
            nonlocal now
            if 1 <= calls['batches'] <= failed_attempts:
                assert calls['pool'] == calls['batches']
                assert 'worker-pool-retry' in self.deadlines
                assert (self.deadlines['worker-pool-retry'] - now).total_seconds() == 2 ** (calls['batches'] - 1)
                if source_change_during_retry and calls['batches'] == 1:
                    self.notify('worker-pool')
                else:
                    now = self.deadlines['worker-pool-retry']
            elif calls['batches'] == failed_attempts + 1:
                assert calls['pool'] == failed_attempts + 1
                assert 'worker-pool-retry' not in self.deadlines
                self.notify('services', 'orders')
            elif calls['batches'] == failed_attempts + 2:
                assert calls['pool'] == failed_attempts + 1
                assert 'worker-pool-retry' not in self.deadlines
                raise Done()
            calls['batches'] += 1
            return await super().next()
    class Collector:
        enabled = False
        on_change = None
        flush_batch_size = 1
        def __init__(self, *args, **kwargs): pass
        def start(self): pass
        def start_worker_desired_config(self): pass
        def stop(self): pass
        def start_discovery(self): pass
        async def stop_discovery(self): pass
        def reconcile_studio_worker_pool_from_config(self):
            calls['pool'] += 1
            if calls['pool'] <= failed_attempts:
                if isinstance(pending, Exception):
                    raise pending
                return pending
            return {'succeeded': True, 'phase': 'APPLIED'}
        def dequeue_batch(self, _): return []
        def queue_size(self): return 0
        def stats(self): return {}
    monkeypatch.setattr(watchdog_events, 'WatchdogEvents', Sources)
    monkeypatch.setattr(watchdog, 'EventCollector', Collector)
    monkeypatch.setattr(watchdog, '_utc_now', lambda: now)
    monkeypatch.setattr(watchdog, '_check_health', AsyncMock(return_value=watchdog.HealthResult(True, 200, None, 1)))
    monkeypatch.setattr(watchdog, '_load_dynamic_scheduled_jobs_from_redis', AsyncMock(return_value=None))
    monkeypatch.setattr(watchdog, '_enforce_license_targets', AsyncMock())
    monkeypatch.setattr(watchdog, '_license_suspends_service_watchdog', lambda: (False, {'license_state': 'active'}))
    monkeypatch.setattr(watchdog, '_load_state', lambda: {})
    saved_state = Mock()
    monkeypatch.setattr(watchdog, '_save_state', saved_state)
    monkeypatch.setenv('SERVICE_WATCHDOG_STUDIO_WORKER_POOL_ENABLED', 'true')
    monkeypatch.setenv('SERVICE_WATCHDOG_IB_GATEWAY_ENABLED', 'false')
    monkeypatch.delenv('SERVICE_WATCHDOG_SCHEDULED_JOBS', raising=False)
    with pytest.raises(Done):
        watchdog.main(['--services', 'orders|http://isolated.invalid||restart_mode=disabled',
                       '--interval', '5', '--startup-delay', '0', '--startup-max-wait', '0'])
    first = saved_state.call_args_list[0].args[0]['studio_worker_pool_watchdog']
    assert first['retry_failures'] == 1
    assert first['next_retry_at'] is not None
    last = saved_state.call_args_list[-1].args[0]['studio_worker_pool_watchdog']
    assert last['retry_failures'] == 0
    assert last['next_retry_at'] is None
    assert 'do-not-log-this-value' not in json.dumps(first)


def test_retry_backoff_is_capped_and_never_retries_revoked_authority_or_applied():
    failure = {'succeeded': False, 'blocked': False, 'phase': 'FAILED'}
    assert [watchdog._studio_worker_pool_retry_delay(failure, i) for i in range(8)] == [1, 2, 4, 8, 16, 30, 30, 30]
    assert watchdog._studio_worker_pool_retry_delay({'succeeded': False, 'phase': 'APPLIED'}, 0) == 1
    for result in [{'succeeded': True, 'phase': 'APPLIED'},
                   {'succeeded': False, 'blocked': True, 'phase': 'UNKNOWN'},
                   {'succeeded': True}]:
        assert watchdog._studio_worker_pool_retry_delay(result, 0) is None
