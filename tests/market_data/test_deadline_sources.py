import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from src.market_data.service import MarketDataService, _SubscriptionHandle, SubscriptionFeatureState
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from tests.orders.test_options_journal_push import until
from src.market_data import service as module


@pytest.mark.asyncio
@pytest.mark.parametrize('use_rth', [False, True])
async def test_bar_recovery_deadline_uses_the_subscribed_session_during_premarket(use_rth):
    # 08:00 New York: QQQ ETH bars are live, RTH bars are still paused.
    from src.market_data import deadlines as deadlines_module
    from unittest.mock import patch
    now = datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol='QQQ', sec_type='STK', exchange='SMART',
        enable_bars=True, enable_dom=False, enable_ticker=False, bar_timeframe='bar_5m', bar_use_rth=use_rth)
    identity = config.subscription_id
    handle = _SubscriptionHandle(service, config, object())
    owner = SubscriptionFeatureState()
    owner.add_reference('spec-deployment:43', config)
    service._subscriptions[identity] = handle
    service._subscription_owners[identity] = {'spec-deployment:43': owner}
    service._stream_push_marks[identity] = {'bars': now-timedelta(minutes=45)}
    service._deadlines.origins[('stream', identity, 'bars')] = (id(handle), now-timedelta(hours=1))
    try:
        with patch.object(deadlines_module, 'datetime', Clock), patch('src.market_data.service.datetime', Clock):
            await service._deadlines.sync()
        at = service._deadlines.timers[('stream', identity, 'bars')][0]
        if use_rth:
            assert at > now+timedelta(hours=1)
        else:
            assert at < now
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_another_failed_stream_restart_rearms_its_native_data_deadline():
    service = MarketDataService(MarketDataServiceSettings())
    service._live_market_data_paused = lambda **kwargs: (False, 0)
    config = MarketDataSubscription(symbol='QQQ', enable_bars=True, enable_dom=False,
        enable_ticker=False, bar_timeframe='bar_5m', bar_use_rth=False)
    identity = config.subscription_id
    handle = _SubscriptionHandle(service, config, object())
    owner = SubscriptionFeatureState()
    owner.add_reference('spec-deployment:43', config)
    service._subscriptions[identity] = handle
    service._subscription_owners[identity] = {'spec-deployment:43': owner}
    old = datetime.now(timezone.utc)-timedelta(hours=1)
    key = ('stream', identity, 'bars')
    service._stream_push_marks[identity] = {'bars': old}
    service._deadlines.origins[key] = (id(handle), old)
    try:
        await service._deadlines.sync()
        _, token, timer = service._deadlines.timers.pop(key)
        timer.cancel()
        service._deadlines.fired[key] = token
        restarted = datetime.now(timezone.utc)
        service._stream_restart_marks[identity] = {'bars': restarted}
        await service._deadlines.sync()
        at, new_token, _ = service._deadlines.timers[key]
        assert new_token != token
        assert at >= restarted+timedelta(minutes=5)
        # Recovery must never re-stamp retained data as a new PUSH.
        assert service._stream_push_marks[identity]['bars'] == old
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_market_stays_idle_and_checks_only_the_stream_whose_native_source_expired():
    service = MarketDataService(MarketDataServiceSettings())
    service._deadlines.sync = AsyncMock()
    service._check_stream_activity = AsyncMock()
    service._cleanup_expired_websocket_owners = AsyncMock()
    service._cleanup_passive_records = AsyncMock()
    task = asyncio.create_task(service._stream_activity_watchdog())
    try:
        await until(lambda: service._deadlines.sync.await_count == 1)
        await asyncio.sleep(.03)
        service._check_stream_activity.assert_not_awaited()
        service._cleanup_expired_websocket_owners.assert_not_awaited()
        service._deadlines.schedule(('stream','one','latest_price'), datetime.now(timezone.utc)+timedelta(milliseconds=10),
            (1,None,None), set())
        await until(lambda: service._check_stream_activity.await_count == 1)
        assert service._check_stream_activity.await_args.kwargs['allowed_streams'] == {('one','latest_price')}
        service._deadlines.notify()
        await asyncio.sleep(.03)
        assert service._check_stream_activity.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


@pytest.mark.asyncio
async def test_cached_or_read_publication_never_changes_native_stream_health_or_attempts():
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol='SPY', enable_latest_price=True, enable_ticker=False, enable_dom=False, enable_bars=False)
    owner = SubscriptionFeatureState()
    owner.add_reference('account', config)
    service._subscriptions['SPY'] = _SubscriptionHandle(service, config, object())
    service._subscription_owners['SPY'] = {'account':owner}
    original = datetime.now(timezone.utc)-timedelta(minutes=1)
    service._stream_push_marks['SPY'] = {'latest_price':original}
    service._stream_resubscribe_attempts['SPY'] = {'latest_price':2}
    service._latest_price['SPY'] = {'price':500, 'delivery_kind':'READ'}
    for kind in ('READ','CACHED'):
        await service._mark_stream_push('SPY','latest_price',delivery_kind=kind)
    assert service._stream_push_marks['SPY']['latest_price'] == original
    assert service._stream_resubscribe_attempts['SPY']['latest_price'] == 2
    assert not service._native_latest_price and not service._deadlines.changed.is_set()
    service._latest_price['SPY'] = {'price':501,'delivery_kind':'PUSH'}
    await service._mark_stream_push('SPY','latest_price')
    assert service._native_latest_price['SPY']['price'] == 501 and service._deadlines.changed.is_set()
    assert 'SPY' not in service._stream_resubscribe_attempts
    await service.shutdown()


@pytest.mark.asyncio
async def test_broker_health_is_probed_once_at_start_and_on_actual_connection_or_stream_events():
    service = MarketDataService(MarketDataServiceSettings(ib_healthcheck_interval_seconds=.01))
    service._probe_ib_health = AsyncMock()
    service._ensure_ib_health_monitor()
    try:
        await until(lambda: service._probe_ib_health.await_count == 1)
        await asyncio.sleep(.05)
        assert service._probe_ib_health.await_count == 1
        service._broker_health_changed.set()
        await until(lambda: service._probe_ib_health.await_count == 2)
        await asyncio.sleep(.05)
        assert service._probe_ib_health.await_count == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_real_websocket_owner_and_passive_retention_deadlines_cleanup_without_periodic_passes():
    service = MarketDataService(MarketDataServiceSettings(websocket_owner_ttl_seconds=.03, passive_config_ttl_seconds=.03))
    service._live_market_data_paused = lambda **kwargs: (False,0)
    config = MarketDataSubscription(symbol='SPY', enable_latest_price=True, enable_ticker=False, enable_dom=False, enable_bars=False)
    owner = SubscriptionFeatureState()
    owner.add_reference('ws:client', config)
    service._subscriptions['SPY'] = _SubscriptionHandle(service, config, object())
    service._subscription_owners['SPY'] = {'ws:client':owner}
    task = asyncio.create_task(service._stream_activity_watchdog())
    try:
        await until(lambda: 'SPY' not in service._subscriptions)
        await until(lambda: 'SPY' not in service._passive_configs)
        assert not service._deadlines.timers
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


@pytest.mark.asyncio
async def test_native_expiry_emits_owned_loss_once_and_snapshot_echo_never_rearms_it():
    service = MarketDataService(MarketDataServiceSettings(latest_price_max_delay_seconds=.01, stream_watchdog_timeout=.01))
    service._live_market_data_paused = lambda **kwargs: (False,0)
    config = MarketDataSubscription(symbol='SPY', enable_latest_price=True, enable_ticker=False, enable_dom=False, enable_bars=False)
    owner = SubscriptionFeatureState()
    owner.add_reference('risk-service', config)
    service._subscriptions['SPY'] = _SubscriptionHandle(service, config, object())
    service._subscription_owners['SPY'] = {'risk-service':owner}
    changes = Mock()
    service.change_signals = changes
    observed = asyncio.Event()
    async def check(**kwargs): observed.set()
    service._check_stream_activity = AsyncMock(side_effect=check)
    task = asyncio.create_task(service._stream_activity_watchdog())
    try:
        await asyncio.sleep(0)
        service._latest_price['SPY'] = {'price':500, 'price_source':'last', 'delivery_kind':'PUSH',
            'observed_at':datetime.now(timezone.utc).isoformat()}
        await service._mark_stream_push('SPY','latest_price')
        await asyncio.wait_for(observed.wait(), 2)
        service._check_stream_activity.assert_awaited_once()
        changes.notify.assert_called_once_with('market.subscription.lost','risk-service')
        service._latest_price['SPY'] = {'price':501, 'price_source':'last', 'delivery_kind':'READ',
            'observed_at':datetime.now(timezone.utc).isoformat()}
        await service._mark_stream_push('SPY','latest_price',delivery_kind='READ')
        service._deadlines.notify()  # Even another material maintenance source cannot reinterpret READ as PUSH.
        await asyncio.sleep(1.1)
        assert service._check_stream_activity.await_count == 1
        changes.notify.assert_called_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.shutdown()


@pytest.mark.asyncio
async def test_bar_close_confirmation_never_schedules_another_history_read_by_itself(monkeypatch):
    at = datetime(2026,10,16,14,30,59,990000,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at
    monkeypatch.setattr(module,'datetime',Clock)
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol='SPY',bar_timeframe='bar_1m',enable_bars=True)
    handle = _SubscriptionHandle(service,config,object())
    service._subscriptions[config.subscription_id] = handle
    service._confirm_closed_bar_after_close = AsyncMock(side_effect=RuntimeError('history unavailable'))
    service._schedule_bar_close_confirmation(handle,reference_at=at)
    task = service._bar_close_confirmation_tasks[config.subscription_id]
    await asyncio.wait_for(task,2)
    service._confirm_closed_bar_after_close.assert_awaited_once()
    assert not service._bar_close_confirmation_tasks
    await service.shutdown()
