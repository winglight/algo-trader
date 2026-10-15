from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.ib.market_data import HistoricalBar
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService, _SubscriptionHandle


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
