"""Depth is explicit intent; ordinary lease refresh is not source recovery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker import BrokerCapabilityError
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService, _SubscriptionHandle


async def _until(predicate):
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError('stream did not reach expected state')


def _service(monkeypatch):
    service = MarketDataService(MarketDataServiceSettings(auto_restart=True))
    monkeypatch.setattr(service, '_live_market_data_paused', lambda **kwargs: (False, 0))
    monkeypatch.setattr(service, '_ensure_stream_watchdog', lambda: None)
    monkeypatch.setattr(service, '_ensure_bootstrap_task', lambda *args, **kwargs: None)
    monkeypatch.setattr(service, '_prepare_adapter_qualified_contract', AsyncMock())
    return service


@pytest.mark.asyncio
async def test_repeated_lease_upsert_does_not_restart_permanently_rejected_dom(monkeypatch):
    service = _service(monkeypatch)
    broker = SimpleNamespace(stream_market_depth=AsyncMock(side_effect=BrokerCapabilityError(
        'DOM strategies are deprecated and incompatible with broker runner v1'
    )))
    monkeypatch.setattr(service, '_ensure_ib_client', AsyncMock(return_value=broker))

    contract = SimpleNamespace(symbol='MNQ', secType='FUT', exchange='CME', currency='USD')

    def request():
        return MarketDataSubscription(symbol='MNQ', sec_type='FUT', exchange='CME', currency='USD',
                                      contract=contract, local_symbol='MNQZ6', enable_dom=True,
                                      enable_ticker=False, metadata={'source': 'ws:depth'})

    try:
        await service.upsert_subscription(request(), owner_id='ws:depth:dom')
        handle = service._subscriptions['MNQ']
        await _until(lambda: 'dom' in handle.blocked_streams)
        for _ in range(4):
            await service.upsert_subscription(request(), owner_id='ws:depth:dom')
            await asyncio.sleep(0)
        assert broker.stream_market_depth.await_count == 1
        assert handle.config.enable_dom is True  # intent is retained, not globally removed
        assert service._subscription_owners['MNQ']['ws:depth:dom'].dom == 1

        # A real dependency/source recovery rebuilds the retained explicit request.
        await handle.start()
        await _until(lambda: broker.stream_market_depth.await_count == 2)
        await _until(lambda: 'dom' in handle.blocked_streams)
        service._ensure_handle_streams(handle)
        await asyncio.sleep(0)
        assert broker.stream_market_depth.await_count == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_dom_stream_does_not_start_when_marked_unsupported(monkeypatch):
    service = _service(monkeypatch)
    broker = SimpleNamespace(stream_market_depth=AsyncMock())
    monkeypatch.setattr(service, '_ensure_ib_client', AsyncMock(return_value=broker))
    handle = _SubscriptionHandle(service, MarketDataSubscription(
        symbol='MNQ', enable_dom=True, enable_ticker=False), object())
    handle.unsupported_streams['dom'] = 'adapter lacks depth'
    handle.ensure_dom_stream_started()
    await asyncio.sleep(0)
    assert handle.dom_task is None
    broker.stream_market_depth.assert_not_called()


@pytest.mark.asyncio
async def test_default_dashboard_route_and_lease_never_request_broker_depth(monkeypatch):
    """Exercise the frontend default-topic contract through real route/upsert code."""
    from src.market_data.routes.subscription import (
        SubscriptionRequest, SubscriptionStopRequest, start_subscription, stop_subscription,
    )
    from src.server.market_data import MarketDataSubscriptionResponse, MarketDataSubscriptionStopResponse
    from src.server.market_subscriptions import MarketSubscriptionCoordinator

    service = _service(monkeypatch)
    contract = SimpleNamespace(symbol='MNQ', secType='FUT', exchange='CME', currency='USD')

    async def qualify(config):
        config.contract = contract
        config.local_symbol = 'MNQZ6'
        config.currency = 'USD'

    monkeypatch.setattr(service, '_prepare_adapter_qualified_contract', qualify)
    monkeypatch.setattr(service, '_resolve_contract', AsyncMock(return_value=contract))
    broker = SimpleNamespace(stream_market_depth=AsyncMock(side_effect=BrokerCapabilityError(
        'DOM strategies are deprecated and incompatible with broker runner v1'
    )))
    monkeypatch.setattr(service, '_ensure_ib_client', AsyncMock(return_value=broker))

    async def idle_stream(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(_SubscriptionHandle, '_run_bar_stream', idle_stream)
    monkeypatch.setattr(_SubscriptionHandle, '_run_price_stream', idle_stream)

    class RouteClient:
        async def list_subscriptions(self):
            return []

        async def start_subscription(self, request):
            response = await start_subscription(
                SubscriptionRequest.model_validate(request.model_dump(exclude_none=True)), service
            )
            return MarketDataSubscriptionResponse.model_validate(response.model_dump())

        async def stop_subscription(self, request):
            response = await stop_subscription(
                SubscriptionStopRequest.model_validate(request.model_dump(exclude_none=True)), service
            )
            return MarketDataSubscriptionStopResponse.model_validate(response.model_dump())

    coordinator = MarketSubscriptionCoordinator(RouteClient())
    try:
        await coordinator.subscribe('dashboard', symbol='MNQ', timeframe='bar_1m', topics=[
            'market.price.latest-MNQ', 'market.bar-MNQ', 'market.indicators-MNQ',
        ])
        for _ in range(4):
            await coordinator.refresh_client_lease('dashboard')
            await asyncio.sleep(0)
        assert service._subscriptions
        assert all(not handle.config.enable_dom for handle in service._subscriptions.values())
        assert all(not state.dom for owners in service._subscription_owners.values()
                   for state in owners.values())
        broker.stream_market_depth.assert_not_called()
        assert any(handle.config.enable_bars for handle in service._subscriptions.values())
        assert any(handle.config.enable_latest_price for handle in service._subscriptions.values())

        # Explicit depth consumers still register. A normal chart must not inherit
        # their ownership, and a per-topic release targets the physical symbol key.
        for client, topic in [('book-a', 'market.dom'), ('book-b', 'market.depth')]:
            await coordinator.subscribe(client, symbol='MNQ', timeframe='bar_1m',
                                        topics=[f'{topic}-MNQ', 'market.bar-MNQ'])
        await _until(lambda: broker.stream_market_depth.await_count == 1)
        await coordinator.unsubscribe('book-a', ['market.dom-MNQ'])
        assert sum(state.dom for state in service._subscription_owners['MNQ'].values()) == 1
        await coordinator.unsubscribe('book-b', ['market.depth-MNQ'])
        assert sum(state.dom for state in service._subscription_owners['MNQ'].values()) == 0
        assert service._subscriptions['MNQ|bar_1m'].config.enable_bars
        for client in ['book-a', 'book-b', 'dashboard']:
            await coordinator.refresh_client_lease(client)
        assert sum(state.dom for state in service._subscription_owners['MNQ'].values()) == 0
        for client in ['book-a', 'book-b', 'dashboard']:
            await coordinator.release_client(client)
        assert not any(state.dom or state.bars or state.latest_price
                       for owners in service._subscription_owners.values() for state in owners.values())
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_explicit_supported_depth_is_consumed_and_rebuilt_after_source_change(monkeypatch):
    service = _service(monkeypatch)
    snapshot = object()

    async def snapshots():
        yield snapshot
        await asyncio.Event().wait()

    broker = SimpleNamespace(stream_market_depth=AsyncMock(side_effect=lambda *args, **kwargs: snapshots()))
    monkeypatch.setattr(service, '_ensure_ib_client', AsyncMock(return_value=broker))
    monkeypatch.setattr(service, '_handle_dom_snapshot', AsyncMock())
    handle = _SubscriptionHandle(service, MarketDataSubscription(
        symbol='MNQ', enable_dom=True, enable_ticker=False), object())
    service._subscriptions['MNQ'] = handle
    try:
        await handle.start()
        await _until(lambda: service._handle_dom_snapshot.await_count == 1)
        assert not handle.blocked_streams
        assert handle.config.enable_dom
        await handle.stop(reason='source_changed')
        await handle.start()
        await _until(lambda: service._handle_dom_snapshot.await_count == 2)
        assert broker.stream_market_depth.await_count == 2
    finally:
        await service.shutdown()
