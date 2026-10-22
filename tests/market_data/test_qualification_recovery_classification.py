import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace as N
import pytest
from algo_trader_broker_sdk import BrokerContractError, BrokerConnectionError
from src.market_data.service import MarketDataService


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter,error,restarts',[
    ('alpaca_paper', BrokerContractError('Unsupported option symbol in stock catalog'), False),
    ('alpaca_paper', BrokerConnectionError('Asset HTTP error projected as a connection error'), False),
    (None, BrokerConnectionError('Adapter manifest temporarily unavailable'), False),
    ('ibkr_paper', BrokerContractError('IB qualification unavailable'), True),
])
async def test_unsupported_asset_does_not_restart_a_connected_non_ib_runner(adapter,error,restarts):
    service=N(_qualification_recovery_task=None,_active_broker_adapter_id=AsyncMock(return_value=adapter),
        _request_broker_runner_restart=AsyncMock())
    config=N(subscription_id='SPY261027C00774000',symbol='SPY261027C00774000',
        enable_bars=False,enable_ticker=False,enable_dom=False,enable_latest_price=True)
    MarketDataService._schedule_qualification_recovery(service, config, error)
    await service._qualification_recovery_task
    assert bool(service._request_broker_runner_restart.await_count) == restarts
