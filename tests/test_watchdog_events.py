import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from tools.watchdog_events import WatchdogEvents
from tools.service_scheduler import ScheduledHttpJob, next_due_time


@pytest.mark.asyncio
async def test_idle_wait_is_blocked_until_native_notification():
    events = WatchdogEvents()
    task = asyncio.create_task(events.next())
    for _ in range(30): await asyncio.sleep(0)
    assert not task.done()
    events.notify('services', 'orders')
    assert await task == {'services': {'orders'}}
    await events.close()


@pytest.mark.asyncio
async def test_expired_deadline_is_consumed_once_and_source_time_is_not_changed():
    now = datetime.now(timezone.utc)
    events = WatchdogEvents(clock=lambda: now)
    events.at('lease', now)
    assert await events.next() == {'deadline': {'lease'}}
    events.at('lease', now)
    task = asyncio.create_task(events.next())
    for _ in range(30): await asyncio.sleep(0)
    assert not task.done()
    later = now+timedelta(seconds=1)
    events.at('lease', later)
    now = later
    events.notify('services', 'orders')
    assert await task == {'services': {'orders'}, 'deadline': {'lease'}}
    await events.close()


def test_next_cron_skips_nonexistent_time_and_handles_both_fall_back_instants():
    spring = ScheduledHttpJob(name='spring', cron='30 2 * * *', url='http://isolated.invalid', timezone='America/New_York')
    assert next_due_time(spring, now=datetime(2026,3,8,6,tzinfo=timezone.utc)) == datetime(2026,3,9,6,30,tzinfo=timezone.utc)
    fall = ScheduledHttpJob(name='fall', cron='30 1 * * *', url='http://isolated.invalid', timezone='America/New_York')
    assert next_due_time(fall, now=datetime(2026,11,1,5,31,tzinfo=timezone.utc)) == datetime(2026,11,1,6,30,tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_business_rejected_source_is_not_reopened():
    events = WatchdogEvents()
    calls = []
    async def consume():
        calls.append(1)
        raise ValueError('bad configuration')
    await events._recover_transport(consume)
    assert len(calls) == 1
    await events.close()


@pytest.mark.asyncio
async def test_event_coalescing_preserves_distinct_scopes_without_timer():
    events = WatchdogEvents()
    events.notify('services', 'orders')
    events.notify('services', 'orders')
    events.notify('services', 'account')
    assert await events.next() == {'services': {'orders','account'}}
    await events.close()


def test_large_run_window_never_invents_a_spring_gap_execution():
    from tools.service_scheduler import latest_due_time
    job = ScheduledHttpJob(name='spring',cron='30 2 * * *',url='http://isolated.invalid',
        timezone='America/New_York',run_window_seconds=3600)
    assert latest_due_time(job,now=datetime(2026,3,8,7,1,tzinfo=timezone.utc)) is None


def test_watchdog_main_idle_has_no_repeated_health_config_or_pool_calls(monkeypatch):
    from tools import service_watchdog as watchdog
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    class Done(Exception): pass
    calls = {'pool':0, 'batches':0}
    health = AsyncMock(return_value=watchdog.HealthResult(healthy=True,status_code=200,error=None,latency_ms=1))
    jobs = AsyncMock(return_value=None)
    class Sources(WatchdogEvents):
        def start(self,*args,**kwargs): self.notify('startup')
        async def next(self):
            if calls['batches'] == 1:
                for _ in range(30): await asyncio.sleep(0)
                assert health.await_count == jobs.await_count == calls['pool'] == 1
                self.notify('services','orders')
            elif calls['batches'] == 2:
                assert health.await_count == 2
                assert jobs.await_count == calls['pool'] == 1
                raise Done()
            calls['batches'] += 1
            return await super().next()
    class Collector:
        enabled = False
        on_change = None
        def __init__(self,*a,**k): pass
        def start(self): pass
        def start_worker_desired_config(self): pass
        def stop(self): pass
        def start_discovery(self): pass
        async def stop_discovery(self): pass
        def reconcile_studio_worker_pool_from_config(self):
            calls['pool'] += 1
            return {'succeeded':True}
        def dequeue_batch(self,_): return []
        flush_batch_size = 1
        def queue_size(self): return 0
        def stats(self): return {}
    monkeypatch.setattr('tools.watchdog_events.WatchdogEvents',Sources)
    monkeypatch.setattr(watchdog,'EventCollector',Collector)
    monkeypatch.setattr(watchdog,'_check_health',health)
    monkeypatch.setattr(watchdog,'_load_dynamic_scheduled_jobs_from_redis',jobs)
    monkeypatch.setattr(watchdog,'_enforce_license_targets',AsyncMock())
    monkeypatch.setattr(watchdog,'_license_suspends_service_watchdog',lambda:(False,{'license_state':'active'}))
    monkeypatch.setattr(watchdog,'_load_state',lambda:{})
    monkeypatch.setattr(watchdog,'_save_state',Mock())
    monkeypatch.setenv('SERVICE_WATCHDOG_STUDIO_WORKER_POOL_ENABLED','true')
    monkeypatch.setenv('SERVICE_WATCHDOG_STARTUP_DELAY_SECONDS','0')
    monkeypatch.setenv('SERVICE_WATCHDOG_STARTUP_MAX_WAIT_SECONDS','0')
    monkeypatch.setenv('SERVICE_WATCHDOG_IB_GATEWAY_ENABLED','false')
    monkeypatch.delenv('SERVICE_WATCHDOG_SCHEDULED_JOBS',raising=False)
    with pytest.raises(Done):
        watchdog.main(['--services','orders|http://isolated.invalid||restart_mode=disabled',
            '--interval','5','--startup-delay','0','--startup-max-wait','0'])


@pytest.mark.asyncio
async def test_applied_plan_lease_refresh_only_writes_preserved_snapshot(monkeypatch):
    from tools.service_watchdog import _renew_schedule_status_cache
    from unittest.mock import AsyncMock
    from redis import asyncio as redis_asyncio
    import json
    client = Mock(set=AsyncMock(), aclose=AsyncMock(),get=Mock(side_effect=AssertionError('must not reread plans')))
    monkeypatch.setattr(redis_asyncio,'from_url',lambda *a,**kw:client)
    monkeypatch.setenv('REDIS_URL','redis://isolated.invalid')
    snapshot={'loadedAt':'2026-10-18T00:00:00Z','jobs':['daily']}
    assert await _renew_schedule_status_cache(snapshot)
    assert json.loads(client.set.call_args.args[1]) == snapshot
    client.get.assert_not_called()
    client.aclose.assert_awaited_once()
