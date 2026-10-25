from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from src.market_data.routes import market
from src.market_data import service as module
from src.market_data.config import MarketDataServiceSettings,MarketDataSubscription

@pytest.mark.asyncio
async def test_verified_source_uses_open_boundaries_and_single_flight_snapshot(monkeypatch):
    market._VERIFIED_HISTORY_RESULTS.clear();market._VERIFIED_HISTORY_TASKS.clear()
    start=datetime(2026,10,20,13,30,tzinfo=timezone.utc);end=start+timedelta(minutes=10)
    provider=SimpleNamespace(fetch_direct_bars=AsyncMock(return_value=[dict(timestamp=start.isoformat(),open=1,high=1,low=1,close=1,volume=100)]))
    monkeypatch.setattr(market,'_get_market_service',lambda request:provider)
    kwargs=dict(request=object(),symbol='ABC',timeframe='5m',start=start,end=end)
    result=await market.get_verified_historical(**kwargs)
    assert result['sourceCoverage']['complete'] is True
    assert result['items'][0]['start']==start.isoformat()
    assert result['items'][0]['end']==(start+timedelta(minutes=5)).isoformat()
    assert provider.fetch_direct_bars.call_args.kwargs['require_complete'] is True
    assert await market.get_verified_historical(**kwargs)==result
    assert provider.fetch_direct_bars.await_count==1

@pytest.mark.asyncio
async def test_failed_provider_never_publishes_complete_coverage(monkeypatch):
    market._VERIFIED_HISTORY_RESULTS.clear();market._VERIFIED_HISTORY_TASKS.clear()
    monkeypatch.setattr(market,'_get_market_service',lambda request:SimpleNamespace(fetch_direct_bars=AsyncMock(side_effect=RuntimeError('offline'))))
    start=datetime(2026,10,20,13,30,tzinfo=timezone.utc)
    with pytest.raises(HTTPException) as exc:
        await market.get_verified_historical(object(),symbol='ABC',timeframe='5m',start=start,end=start+timedelta(hours=1))
    assert exc.value.status_code==503 and not market._VERIFIED_HISTORY_RESULTS

@pytest.mark.asyncio
async def test_strict_historical_capture_does_not_swallow_broker_errors(monkeypatch):
    service=module.MarketDataService(MarketDataServiceSettings())
    config=MarketDataSubscription(symbol='ABC',sec_type='STK',enable_bars=False)
    monkeypatch.setattr(service,'_resolve_subscription',AsyncMock(return_value=(config,False)))
    monkeypatch.setattr(service,'_resolve_contract',AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(service,'_ensure_ib_client',AsyncMock(return_value=SimpleNamespace(get_historical_data=AsyncMock(side_effect=RuntimeError('transport failed')))))
    start=datetime(2026,10,20,13,30,tzinfo=timezone.utc)
    with pytest.raises(module.MarketDataServiceError,match='incomplete'):
        await service.fetch_direct_bars('ABC',timeframe='bar_5m',start=start,end=start+timedelta(hours=1),require_complete=True)
