"""Persistent recovery cooldown must survive unrelated or recovered stream PUSHes.

Uses real service state methods with temp disk state; all restart HTTP is fake.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import src.market_data.service as service_module
from src.market_data.service import MarketDataService, _RecoveryAttemptState

REASON = 'post_ib_gateway_broker_runner_restart'


@pytest.fixture
def recovery_fixture(tmp_path, monkeypatch):
    now = []
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0] if tz is not None else now[0].replace(tzinfo=None)
    now.append(Clock(2026, 11, 12, 15, 0, tzinfo=UTC))
    monkeypatch.setattr(service_module, 'datetime', Clock)
    posts = []
    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, url, **kwargs):
            posts.append((url, kwargs))
            return SimpleNamespace(status_code=200, text='fixture restart accepted')
    monkeypatch.setattr(service_module.httpx, 'AsyncClient', FakeAsyncClient)

    def make():
        service = MarketDataService.__new__(MarketDataService)
        service.settings = SimpleNamespace(service_self_restart_enabled=True,
            service_self_restart_cooldown_seconds=21600.0,
            service_self_restart_url='https://fixture.invalid/restart',
            ib_healthcheck_interval_seconds=60.0)
        service._recovery_state_path = tmp_path / 'recovery.json'
        service._recovery_state_lock = asyncio.Lock()
        service._service_restart_lock = asyncio.Lock()
        service._subscriptions_lock = asyncio.Lock()
        service._last_service_restart_at = None
        service._subscription_payload_events = SimpleNamespace(notify=Mock())
        service._payload_changed = asyncio.Event()
        service._subscription_owners = {
            key: {'owner': SimpleNamespace(record_activity=Mock())}
            for key in ('QQQ|bar_5m', 'MNQ|bar_5m')}
        service._stream_push_marks = {}
        service._stream_resubscribe_attempts = {'QQQ|bar_5m': {'bars': 6, 'latest_price': 2}}
        service._latest_price = {}
        service._native_latest_price = {}
        service._deadlines = SimpleNamespace(notify=Mock())
        service._ib_competing_sessions = {}
        service._notify_recovery_escalation = AsyncMock()
        return service

    service = make()
    state = _RecoveryAttemptState(
        last_service_restart_requested_at=now[0] - timedelta(minutes=5),
        last_service_restart_reason=REASON, service_restart_confirmed=True,
        service_restart_pending_escalation=False,
        last_ib_restart_requested_at=now[0] - timedelta(minutes=7),
        last_ib_restart_reason='fixture-ib',
        last_broker_runner_restart_requested_at=now[0] - timedelta(minutes=6),
        last_broker_runner_restart_reason='fixture-runner')
    service._write_recovery_attempt_state(state)
    return service, make, now, posts


@pytest.mark.asyncio
@pytest.mark.parametrize('subscription,stream,kind', [
    ('MNQ|bar_5m', 'bars', 'PUSH'),
    ('QQQ|bar_5m', 'bars', 'PUSH'),
    ('QQQ|bar_5m', 'latest_price', 'PUSH'),
    ('QQQ|bar_5m', 'bars', 'READ'),
])
async def test_stream_delivery_preserves_restart_fact_and_cross_process_cooldown(
    recovery_fixture, subscription, stream, kind,
):
    service, make, _, posts = recovery_fixture
    before = service._recovery_state_path.read_bytes()
    await service._mark_stream_push(subscription, stream, delivery_kind=kind)
    assert service._recovery_state_path.read_bytes() == before
    attempts = service._stream_resubscribe_attempts['QQQ|bar_5m']
    if subscription == 'QQQ|bar_5m' and stream == 'bars' and kind == 'PUSH':
        assert 'bars' not in attempts
        assert attempts['latest_price'] == 2
    else:
        assert attempts['bars'] == 6
    if subscription == 'QQQ|bar_5m' and stream == 'latest_price':
        assert 'latest_price' not in attempts
    assert await service._has_recent_service_restart_attempt()
    restarted_process = make()
    assert restarted_process._last_service_restart_at is None
    assert not await restarted_process._request_service_restart(reason=REASON)
    assert posts == []


@pytest.mark.asyncio
async def test_cooldown_expires_by_time_not_first_native_push(recovery_fixture):
    service, make, now, posts = recovery_fixture
    state = service._read_recovery_attempt_state()
    requested = state.last_service_restart_requested_at
    now[0] = requested + timedelta(seconds=21599)
    await service._mark_stream_push('QQQ|bar_5m', 'bars')
    assert not await make()._request_service_restart(reason=REASON)
    assert posts == []
    now[0] = requested + timedelta(seconds=21600)
    assert await make()._request_service_restart(reason=REASON)
    assert len(posts) == 1
    after = service._read_recovery_attempt_state()
    assert after.last_service_restart_requested_at == now[0]
    assert after.last_service_restart_reason == REASON
    assert after.service_restart_confirmed
    assert after.last_ib_restart_requested_at == state.last_ib_restart_requested_at
    assert after.last_broker_runner_restart_requested_at == state.last_broker_runner_restart_requested_at


@pytest.mark.asyncio
async def test_push_does_not_cancel_pending_escalation(recovery_fixture):
    service, make, _, posts = recovery_fixture
    state = service._read_recovery_attempt_state()
    state.service_restart_pending_escalation = True
    state.last_service_restart_reason = 'persistent_stream_stale'
    service._write_recovery_attempt_state(state)
    before = service._recovery_state_path.read_bytes()
    await service._mark_stream_push('MNQ|bar_5m', 'bars')
    await service._mark_stream_push('QQQ|bar_5m', 'bars')
    assert service._recovery_state_path.read_bytes() == before
    assert make()._read_recovery_attempt_state().service_restart_pending_escalation
    assert not await make()._request_service_restart(reason=REASON)
    assert posts == []


@pytest.mark.asyncio
async def test_native_push_preserves_ib_gateway_persisted_cooldown(recovery_fixture):
    service, make, _, posts = recovery_fixture
    original = service._read_recovery_attempt_state()
    await service._mark_stream_push('MNQ|bar_5m', 'bars')
    restarted_process = make()
    restarted_process._ib_restart_lock = asyncio.Lock()
    restarted_process.settings.ib_healthcheck_alert_cooldown_seconds = 3600.0
    restarted_process._active_broker_adapter_id = AsyncMock(return_value='ibkr_paper')
    restarted_process._restart_ib_gateway_locked = AsyncMock()
    assert not await restarted_process._restart_ib_gateway(
        reason='persistent_stream_stale', reconnect_client=True)
    restarted_process._restart_ib_gateway_locked.assert_not_awaited()
    state = restarted_process._read_recovery_attempt_state()
    assert state.last_ib_restart_requested_at == original.last_ib_restart_requested_at
    assert state.last_broker_runner_restart_requested_at == original.last_broker_runner_restart_requested_at
    assert posts == []
