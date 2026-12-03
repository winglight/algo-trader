"""Explicit quote displays never own the executable-price freshness SLO."""
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes.system import health
from src.market_data.service import MarketDataService, SubscriptionFeatureState, _SubscriptionHandle
from tests.test_server_market_subscription_dependencies import _Client
from src.server.market_subscriptions import MarketSubscriptionCoordinator


@pytest.mark.asyncio
@pytest.mark.parametrize('critical,sec_type,usage,expected', [
    (False, 'STK', 'display', 200), (True, 'STK', 'display', 503),
    (False, 'FUT', 'display', 200), (True, 'FUT', 'display', 503),
    (False, 'FUT', None, 503), (False, 'FUT', 'unknown', 503),
    (False, 'STK', None, 503),
    (False, 'STK', 'unknown', 503),
    (False, 'CASH', 'display', 200), (False, 'FX', 'display', 200),
    (True, 'CASH', 'display', 503), (True, 'FX', 'display', 503),
    (False, 'CASH', None, 503), (False, 'FX', 'unknown', 503),
    (False, 'CMDTY', 'display', 200), (True, 'CMDTY', 'display', 503),
    (False, 'CMDTY', None, 503), (False, 'CMDTY', 'unknown', 503),
])
async def test_display_age_does_not_fail_health_or_restart_but_critical_owners_do(critical, sec_type, usage, expected):
    service = MarketDataService(MarketDataServiceSettings(latest_price_max_delay_seconds=5))
    service._ib_client = SimpleNamespace(connection_state_snapshot=lambda: {'connected': True})
    service._live_market_data_paused = lambda **_: (False, 0)
    symbol = 'XAUUSD' if sec_type == 'CMDTY' else 'USDCNH' if sec_type in {'CASH', 'FX'} else 'UUUU'
    config = MarketDataSubscription(symbol=symbol, sec_type=sec_type, enable_latest_price=True,
        enable_dom=False, enable_ticker=False, enable_bars=False,
        metadata={'price_usage': usage} if usage is not None else {})
    handle = _SubscriptionHandle(service, config, object())
    handle.ticker_started_at = 0
    handle.ticker_task = asyncio.create_task(asyncio.Event().wait())
    state = SubscriptionFeatureState()
    state.add_reference('ws:watch', config)
    owners = {'ws:watch': state}
    if critical:
        guard = SubscriptionFeatureState()
        guard.add_reference('risk:position', replace(config, metadata={}))
        owners['risk:position'] = guard
    service._subscriptions[config.subscription_id] = handle
    service._subscription_owners[config.subscription_id] = owners
    old = (datetime.now(timezone.utc)-timedelta(minutes=2)).isoformat()
    payload = {'timestamp': old, 'observed_at': old, 'price': 10, 'price_source': 'last'}
    service._latest_price[config.subscription_id] = dict(payload)
    service._native_latest_price[config.subscription_id] = dict(payload)
    service._restart_stream = AsyncMock()
    service._recover_stale_latest_price_from_snapshot = AsyncMock()
    service._emit_system_notification = AsyncMock()
    app = SimpleNamespace(state=SimpleNamespace(market_data_service=service, market_data_query=object()))
    try:
        response = await health(Request({'type': 'http', 'app': app}))
        assert response.status_code == expected
        await service._check_stream_activity(timeout_seconds=30)
        if expected == 200:
            service._restart_stream.assert_not_awaited()
            service._emit_system_notification.assert_not_awaited()
            assert not service._latest_price_stream_needs_recovery(handle, stale_after_seconds=5)
            await service._deadlines.sync()
            assert ('stream', config.subscription_id, 'latest_price') not in service._deadlines.timers
        else:
            assert json.loads(response.body)['restart_required'] is True
            service._restart_stream.assert_awaited_once()
        assert service._latest_price[config.subscription_id] == payload
    finally:
        handle.ticker_task.cancel()
        await asyncio.gather(handle.ticker_task, return_exceptions=True)
        for _, _, timer in service._deadlines.timers.values():
            timer.cancel()


@pytest.mark.asyncio
async def test_gateway_marks_quote_only_display_and_removes_tag_when_chart_joins():
    client = _Client()
    coordinator = MarketSubscriptionCoordinator(client)
    await coordinator.subscribe('watch', symbol='SPY', timeframe=None, topics=['market.price.latest-SPY'])
    assert client.starts[-1].metadata['price_usage'] == 'display'
    await coordinator.subscribe('watch', symbol='SPY', timeframe=None, topics=['market.dom-SPY'])
    assert 'price_usage' not in client.starts[-1].metadata


@pytest.mark.asyncio
@pytest.mark.parametrize('order', [('watch', 'chart'), ('chart', 'watch')])
async def test_shared_record_lease_refresh_preserves_each_owners_price_priority(order):
    client = _Client()
    coordinator = MarketSubscriptionCoordinator(client)
    for owner in order:
        topics = ['market.price.latest-SPY']
        if owner == 'chart':
            topics += ['market.dom-SPY', 'market.ticker-SPY']
        await coordinator.subscribe(owner, symbol='SPY', timeframe=None, topics=topics)
    for owner in ('watch', 'chart'):
        await coordinator.refresh_client_lease(owner)
        request = client.starts[-1]
        assert request.owner_id == 'ws:' + owner
        assert request.metadata.get('price_usage') == ('display' if owner == 'watch' else None)
        assert request.to_payload()['bar_use_rth'] is False
    await coordinator.unsubscribe('chart', ['market.dom-SPY'])
    record = await coordinator.get_subscription_record('SPY')
    assert all('price_usage' not in item for item in record.owners['ws:chart'].metadata_items())
    await coordinator.refresh_client_lease('chart')
    assert 'price_usage' not in client.starts[-1].metadata
