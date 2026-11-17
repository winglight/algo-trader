"""A failed adapter discovery must not become another native qualification."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.broker import BrokerConnectionError
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import ContractQualificationServiceUnavailableError, MarketDataService
from src.market_data.routes.subscription import _get_service, router


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['subscription', 'snapshot'])
@pytest.mark.parametrize('failure', [
    BrokerConnectionError('Broker Runner unavailable'),
    httpx.ConnectError('All connection attempts failed'),
    BrokerConnectionError('IB contract qualification timed out during qualify_contract'),
])
async def test_adapter_unavailable_is_not_silently_retried_as_generic_contract(monkeypatch, operation, failure):
    client = SimpleNamespace(qualify_contract=AsyncMock(side_effect=failure),
        get_manifest=AsyncMock(return_value={'adapter_id': 'ibkr_paper'}),
        get_historical_data=AsyncMock())
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = client
    recovery = AsyncMock()
    monkeypatch.setattr(service, '_request_broker_runner_restart', recovery)
    # Avoid any automatic runtime action while checking the request boundary.
    scheduled = []
    monkeypatch.setattr(service, '_schedule_qualification_recovery', lambda config, exc: scheduled.append(exc))
    config = MarketDataSubscription(symbol='MNQ', sec_type='FUT', exchange='CME',
        enable_bars=True, enable_dom=False, enable_ticker=False, bar_timeframe='bar_5m')
    with pytest.raises(ContractQualificationServiceUnavailableError) as caught:
        async with asyncio.timeout(.5):
            if operation == 'subscription':
                await service.upsert_subscription(config, owner_id='test-owner')
            else:
                await service._fetch_latest_price_snapshot(config=config, is_active=False, symbol='MNQ',
                    sec_type='FUT', exchange='CME', currency='USD', local_symbol=None)
    assert caught.value.__cause__ is failure
    client.qualify_contract.assert_awaited_once()
    client.get_historical_data.assert_not_awaited()
    assert scheduled == [failure]
    assert not service._contract_qualification_tasks and not service._contract_qualification_waiters
    assert not service._subscriptions and config.contract is None
    recovery.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['subscription', 'snapshot'])
async def test_native_routes_preserve_qualification_503_without_another_request(monkeypatch, operation):
    failure = BrokerConnectionError('IB contract qualification timed out during qualify_contract')
    client = SimpleNamespace(qualify_contract=AsyncMock(side_effect=failure),
        get_manifest=AsyncMock(return_value={'adapter_id': 'ibkr_paper'}))
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = client
    monkeypatch.setattr(service, '_schedule_qualification_recovery', lambda *_: None)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as http:
        async with asyncio.timeout(.5):
            if operation == 'subscription':
                response = await http.post('/market/subscription/start', json={
                    'symbol': 'MNQ', 'sec_type': 'FUT', 'owner_id': 'test-owner', 'source': 'test',
                    'enable_latest_price': True, 'enable_dom': False, 'enable_ticker': False,
                    'enable_bars': False})
            else:
                response = await http.get('/market/price/latest?symbol=MNQ&snapshot=true&force_refresh=true')
    assert response.status_code == 503
    assert 'IB contract qualification timed out during qualify_contract' in response.json()['detail']
    client.qualify_contract.assert_awaited_once()
