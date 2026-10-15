import asyncio
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.errors import BrokerError, BrokerConnectionError
from src.market_data.service import MarketDataService, _SubscriptionHandle, SubscriptionFeatureState
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['bars','dom','ticker'])
@pytest.mark.parametrize('unavailable', [False, True])
async def test_business_rejection_does_not_retry_or_change_selected_features(kind, unavailable):
    service = MarketDataService(MarketDataServiceSettings(auto_restart=True, restart_delay_seconds=.01))
    service._live_market_data_paused = lambda **kwargs:(False,0)
    config = MarketDataSubscription(symbol='SPY',enable_bars=kind=='bars',enable_dom=kind=='dom',
        enable_ticker=kind=='ticker',enable_latest_price=False,restart_delay_seconds=.01,bar_timeframe='bar_1m')
    handle = _SubscriptionHandle(service,config,object())
    service._subscriptions[config.subscription_id] = handle
    owner = SubscriptionFeatureState()
    owner.add_reference('risk-service',config)
    service._subscription_owners[config.subscription_id] = {'risk-service':owner}
    service._ensure_ib_client = AsyncMock(return_value=None) if unavailable else AsyncMock(side_effect=BrokerError('native permission or qualification rejection'))
    handle.ensure_bar_stream_started()
    handle.ensure_dom_stream_started()
    handle.ensure_ticker_stream_started()
    try:
        await until(lambda: bool(handle.blocked_streams))
        await asyncio.sleep(.15)
        assert service._ensure_ib_client.await_count == 1
        assert getattr(config, 'enable_'+kind)
        assert not any(service._active_streams_for_handle(handle,{'risk-service':owner}).values())
        # An actual dependency recovery, not elapsed time, restores intent.
        await handle.start()
        await until(lambda: service._ensure_ib_client.await_count == 2)
        await asyncio.sleep(.15)
        assert service._ensure_ib_client.await_count == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_declared_transport_disconnect_reconnects_without_native_error_message_matching():
    service = MarketDataService(MarketDataServiceSettings())
    service._live_market_data_paused = lambda **kwargs:(False,0)
    config = MarketDataSubscription(symbol='SPY',enable_bars=False,enable_ticker=True,auto_restart=True,restart_delay_seconds=.01)
    handle = _SubscriptionHandle(service,config,object())
    service._subscriptions[config.subscription_id] = handle
    service._ensure_ib_client = AsyncMock(side_effect=[BrokerConnectionError('transport'), BrokerError('business')])
    handle.ensure_ticker_stream_started()
    try:
        await until(lambda: bool(handle.blocked_streams))
        assert service._ensure_ib_client.await_count == 2
    finally:
        await service.shutdown()
