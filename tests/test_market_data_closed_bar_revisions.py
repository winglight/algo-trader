import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker import HistoricalBar
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService, _SubscriptionHandle


@pytest.mark.asyncio
async def test_close_confirmation_accepts_a_slow_native_history_response(monkeypatch):
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol='MNQ', sec_type='FUT', bar_timeframe='bar_1m', enable_bars=True)
    handle = _SubscriptionHandle(service, config, object())
    service._subscriptions[config.subscription_id] = handle
    target = datetime(2026, 11, 18, 12, 28, tzinfo=UTC)
    bar = HistoricalBar(time=target - timedelta(minutes=1), open=1, high=2, low=.5,
                        close=1.5, volume=42, wap=None, count=None)

    async def native_history(*args, **kwargs):
        await asyncio.sleep(3.1)
        return [bar]

    history = AsyncMock(side_effect=native_history)
    monkeypatch.setattr(service, '_live_market_data_paused', lambda **_: (False, 0))
    monkeypatch.setattr(service, '_ensure_ib_client', AsyncMock(return_value=SimpleNamespace(get_historical_data=history)))
    monkeypatch.setattr(_SubscriptionHandle, 'ensure_contract', AsyncMock(return_value=object()))
    reconcile = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(service, '_reconcile_closed_bar_history', reconcile)
    monkeypatch.setattr(service, '_handle_bar_update', publish)

    await service._confirm_closed_bar_after_close(handle, target)

    assert history.await_args.kwargs['end_datetime'] == target
    history.assert_awaited_once()
    reconcile.assert_awaited_once_with(handle, [bar], target)
    publish.assert_awaited_once_with(handle, bar, delivery_kind='READ')


@pytest.mark.asyncio
@pytest.mark.parametrize('minutes', [1, 5])
@pytest.mark.parametrize('delivery_delay', [1, 75])
async def test_closed_native_push_confirms_its_due_boundary_once(monkeypatch, minutes, delivery_delay):
    from src.market_data import service as module

    target = datetime(2026, 10, 29, 1, 40, tzinfo=UTC)
    received = target + timedelta(seconds=delivery_delay)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return received
    monkeypatch.setattr(module, 'datetime', Clock)
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol='MNQ', sec_type='FUT', bar_timeframe=f'bar_{minutes}m', enable_bars=True)
    handle = _SubscriptionHandle(service, config, object())
    service._subscriptions[config.subscription_id] = handle
    confirm = AsyncMock()
    monkeypatch.setattr(service, '_confirm_closed_bar_after_close', confirm)
    try:
        # IB labels a closed update by its OPEN, even when delivery is late.
        for _ in range(2):
            service._schedule_bar_close_confirmation(handle, reference_at=target-timedelta(minutes=minutes))
        pending = service._bar_close_confirmation_tasks[config.subscription_id]
        await asyncio.wait_for(asyncio.shield(pending), 2)
        confirm.assert_awaited_once_with(handle, target)
        assert not service._bar_close_confirmation_tasks
        assert not service._bar_close_confirmation_targets
    finally:
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('minutes', [1,5])
async def test_close_window_refreshes_previous_final_trades_without_replaying_old_bars(monkeypatch, minutes):
    service=MarketDataService(MarketDataServiceSettings())
    config=MarketDataSubscription(symbol='MNQ',sec_type='FUT',bar_timeframe=f'bar_{minutes}m',enable_bars=True)
    handle=_SubscriptionHandle(service,config,object())
    end=datetime(2026,10,15,15,5,tzinfo=UTC);step=timedelta(minutes=minutes)
    bars=[HistoricalBar(time=end+step*i,open=1,high=2,low=.5,close=1.5,volume=100+i,wap=None,count=None)
          for i in ([-20,-8,-3,-2,-1,0] if minutes==1 else [-5,-3,-2,-1,0])]
    old=[{'timestamp':bar.time.isoformat(),'volume':1} for bar in bars[:-1]]
    service._historical_bars[config.subscription_id]=deque(old,maxlen=10)
    service._bar_watermarks[config.subscription_id]=bars[-2].time.isoformat()
    service._latest_bar[config.subscription_id]=dict(old[-1])
    service._history_cache_manager=SimpleNamespace(append_bars=AsyncMock())
    monkeypatch.setattr(service,'_broker_adapter_is_simulated',AsyncMock(return_value=False))
    publish=AsyncMock();monkeypatch.setattr(service,'_publish',publish)
    await service._reconcile_closed_bar_history(handle,bars,end)
    records=service._history_cache_manager.append_bars.call_args.kwargs['bars']
    expected=[bar.volume for bar in bars[:-1]]
    assert [row['volume'] for row in records]==expected
    assert all(row['is_closed'] is True for row in records)
    assert [row['volume'] for row in service._historical_bars[config.subscription_id]]==expected
    assert service._bar_watermarks[config.subscription_id]==bars[-2].time.isoformat()
    assert service._latest_bar[config.subscription_id]==old[-1]
    publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_bootstrap_never_relabels_an_open_cache_tail_as_closed(monkeypatch):
    service=MarketDataService(MarketDataServiceSettings())
    config=MarketDataSubscription(symbol='MNQ',sec_type='FUT',bar_timeframe='bar_1m',enable_bars=True)
    handle=_SubscriptionHandle(service,config,object())
    now=datetime.now(UTC).replace(second=0,microsecond=0)
    rows=[{'symbol':'MNQ','timestamp':(now+timedelta(minutes=i)).isoformat(),
           'open':1,'high':2,'low':.5,'close':1.5,'volume':100,
           'is_closed': i<0} for i in [-1,0]]
    service._history_cache_manager=SimpleNamespace(read_bars=AsyncMock(return_value=rows),store_bars=AsyncMock())
    for name in ['_write_bars_to_redis','_publish','_mark_stream_push']:
        monkeypatch.setattr(service,name,AsyncMock())
    monkeypatch.setattr(service,'_load_redis_bars',AsyncMock(return_value=[]))
    monkeypatch.setattr(service,'_broker_adapter_is_simulated',AsyncMock(return_value=False))
    await service._bootstrap_subscription(handle)
    assert [x['timestamp'] for x in service._historical_bars[config.subscription_id]]==[rows[0]['timestamp']]
    saved=service._history_cache_manager.store_bars.call_args.kwargs['bars']
    assert len(saved)==1


@pytest.mark.asyncio
async def test_close_push_during_guard_does_not_cancel_due_confirmation(monkeypatch):
    from src.market_data import service as module
    service=MarketDataService(MarketDataServiceSettings())
    config=MarketDataSubscription(symbol='MNQ',sec_type='FUT',bar_timeframe='bar_1m',enable_bars=True)
    handle=_SubscriptionHandle(service,config,object())
    service._subscriptions[config.subscription_id]=handle
    release=asyncio.Event();never=asyncio.Event();real_sleep=asyncio.sleep;calls=0
    async def guarded_sleep(_seconds):
        nonlocal calls
        calls+=1
        await (release if calls==1 else never).wait()
    monkeypatch.setattr(module.asyncio,'sleep',guarded_sleep)
    confirm=AsyncMock();monkeypatch.setattr(service,'_confirm_closed_bar_after_close',confirm)
    now=datetime.now(UTC)
    service._schedule_bar_close_confirmation(handle,reference_at=now-timedelta(minutes=1))
    pending=service._bar_close_confirmation_tasks[config.subscription_id]
    target=service._bar_close_confirmation_targets[config.subscription_id]
    try:
        await real_sleep(0)
        service._schedule_bar_close_confirmation(handle,reference_at=now)
        assert service._bar_close_confirmation_tasks[config.subscription_id] is pending
        assert not pending.cancelled()
        release.set()
        await asyncio.wait_for(asyncio.shield(pending),1)
        confirm.assert_awaited_once_with(handle,target)
    finally:
        next_task=service._bar_close_confirmation_tasks.get(config.subscription_id)
        service._cancel_bar_close_confirmation_task(config.subscription_id)
        if not pending.done():pending.cancel()
        await asyncio.gather(*[x for x in [pending,next_task] if x is not None],return_exceptions=True)
