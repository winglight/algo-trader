import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from algo_trader_broker_sdk.errors import BrokerCapabilityError, BrokerError, BrokerConnectionError
from ati_shared_sdk.common.broker.instrument_query import BrokerContract
from fastapi import FastAPI
from src.market_data.service import MarketDataService, _SubscriptionHandle, SubscriptionFeatureState
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes.subscription import router
from tests.orders.test_options_journal_push import until


@pytest.mark.asyncio
async def test_runner_owner_loss_automatically_resubscribes_and_publishes_the_next_qqq_bar(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock
    from ati_shared_sdk.common.broker.client import BrokerRunnerClient, _RemoteStream
    from ati_shared_sdk.common.broker.dto import HistoricalBar, dataclass_to_payload

    class Listener:
        def __init__(self, bar=None):
            self.bar = bar
            self.aclose = AsyncMock()

        async def __anext__(self):
            if self.bar is not None:
                bar, self.bar = self.bar, None
                return bar
            await asyncio.Future()

    service = MarketDataService(MarketDataServiceSettings())
    service._live_market_data_paused = lambda **kwargs: (False, 0)
    service._broker_adapter_is_simulated = AsyncMock(return_value=False)
    service._append_bars_to_redis = AsyncMock()
    service._publish = AsyncMock()
    service._schedule_bar_close_confirmation = Mock()
    monkeypatch.setattr('src.market_data.service.random.uniform', lambda *_: 0)
    config = MarketDataSubscription(symbol='QQQ', bar_timeframe='bar_5m', bar_use_rth=False,
        enable_bars=True, enable_dom=False, enable_ticker=False, auto_restart=True, restart_delay_seconds=.01)
    identity = config.subscription_id
    handle = _SubscriptionHandle(service, config, object())
    service._subscriptions[identity] = handle
    owner = SubscriptionFeatureState()
    owner.add_reference('spec-deployment:43', config)
    service._subscription_owners[identity] = {'spec-deployment:43': owner}
    client = BrokerRunnerClient(object())
    client._delete = AsyncMock()
    listeners = []
    bar_at = datetime.now(timezone.utc)-timedelta(minutes=10)
    bar = HistoricalBar(time=bar_at, open=695, high=696, low=694, close=695, volume=100, wap=None, count=1)

    async def heartbeat(path, _payload):
        if '/lost/' in path:
            raise BrokerError('Stream owner was not found', code='broker_stream_owner_not_found')
        return {'accepted': True}

    async def subscribe(*_args, **_kwargs):
        lost = not listeners
        listener = Listener(None if lost else {'event_kind': 'data', 'payload': dataclass_to_payload(bar)})
        listeners.append(listener)
        stream = _RemoteStream(client=client, stream_id='lost' if lost else 'restored', req_id=len(listeners),
            listener=listener, item_cls=HistoricalBar, owner_id='runtime-owner', heartbeat_timeout_seconds=90)
        stream._heartbeat_interval = .001 if lost else 30
        return stream

    client._post = heartbeat
    client.stream_historical_bars = AsyncMock(side_effect=subscribe)
    service._ensure_ib_client = AsyncMock(return_value=client)
    handle.ensure_bar_stream_started()
    try:
        async with asyncio.timeout(2):
            while not service._publish.await_count:
                await asyncio.sleep(0)
        assert client.stream_historical_bars.await_count == 2
        assert not handle.blocked_streams
        payload = next(call.args[1] for call in service._publish.await_args_list
            if call.args[0] == config.bar_channel_name(service.settings))
        assert payload['symbol'] == 'QQQ'
        assert payload['bar']['close'] == 695
        assert payload['bar']['is_closed'] is True
        assert listeners[0].aclose.await_count == 1
    finally:
        await service.shutdown()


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
async def test_vx_entitlement_rejection_survives_owner_refresh_until_forced_restart():
    service = MarketDataService(MarketDataServiceSettings())
    service._live_market_data_paused = lambda **_: (False, 0)
    service._broker_uses_realtime_latest_price = AsyncMock(return_value=True)
    service._resolve_contract = AsyncMock(return_value=object())
    native = AsyncMock(side_effect=BrokerError(
        'Requested market data is not subscribed.',
        code='broker_market_data_not_subscribed',
        details={'nativeCode': 354, 'recovery': 'WAIT_SOURCE'},
    ))
    service._ensure_ib_client = AsyncMock(return_value=SimpleNamespace(stream_real_time_price=native))
    owner = 'ws:watch::latest_price::ws:watch'

    def request():
        return MarketDataSubscription(
            symbol='VX', sec_type='FUT', exchange='CFE', local_symbol='VXX6',
            enable_latest_price=True, enable_bars=False, enable_ticker=False, enable_dom=False,
        )

    try:
        created = await service.upsert_subscription(request(), owner_id=owner)
        handle = service._subscriptions[created.subscription_id]
        await until(lambda: 'latest_price' in handle.blocked_streams and handle.ticker_task is None)

        refreshed = await service.upsert_subscription(request(), owner_id=owner)
        assert not refreshed.created_new_stream
        assert handle.ticker_task is None
        assert not service._stream_resubscribe_attempts.get(created.subscription_id)
        native.assert_awaited_once()

        await service.upsert_subscription(request(), owner_id=owner, force_restart=True)
        await until(lambda: native.await_count == 2)
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_vx_entitlement_rejection_survives_subscription_recreation_and_quote_reads(caplog):
    service = MarketDataService(MarketDataServiceSettings())
    service._live_market_data_paused = lambda **_: (False, 0)
    service._broker_uses_realtime_latest_price = AsyncMock(return_value=True)
    december = 'VXZ6'
    january = 'VXF7'
    contracts = {
        december: BrokerContract.create(conId=866999753, symbol='VIX', secType='FUT', localSymbol=december),
        january: BrokerContract.create(conId=900000001, symbol='VIX', secType='FUT', localSymbol=january),
    }
    service._resolve_contract = AsyncMock(side_effect=lambda config: contracts[config.local_symbol])

    async def rejected_price():
        raise BrokerCapabilityError(
            'Requested market data is not subscribed.',
            code='broker_market_data_not_subscribed',
            details={'nativeCode': 354, 'recovery': 'WAIT_SOURCE'},
        )
        yield

    native = AsyncMock(side_effect=lambda *_args, **_kwargs: rejected_price())
    service._ensure_ib_client = AsyncMock(return_value=SimpleNamespace(stream_real_time_price=native))

    def request(month, *, ticker=False):
        return MarketDataSubscription(
            symbol='VX', sec_type='FUT', exchange='CFE', local_symbol=month,
            enable_latest_price=not ticker, enable_bars=False, enable_ticker=ticker, enable_dom=False,
        )

    async def subscribe(config, owner, *, force=False):
        result = await service.upsert_subscription(config, owner_id=owner, force_restart=force)
        handle = service._subscriptions[result.subscription_id]
        await until(lambda: bool(handle.blocked_streams) and handle.ticker_task is None)
        return handle

    try:
        first = await subscribe(request(december), 'ws:first')
        await service.remove_subscription(first.config.subscription_id, owner_id='ws:first')
        second = await subscribe(request(december, ticker=True), 'ws:second')
        assert second is not first
        assert 'ticker' in second.blocked_streams
        native.assert_awaited_once()

        app = FastAPI()
        app.include_router(router)
        app.state.market_data_service = service
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
            for subscription_id in (second.config.subscription_id, 'missing'):
                response = await api.get('/market/ticker/latest', params={
                    'subscription_id': subscription_id, 'symbol': 'VX', 'sec_type': 'FUT',
                    'exchange': 'CFE', 'local_symbol': december, 'snapshot': True,
                })
                assert response.status_code == 409
                assert response.json()['detail']['code'] == 'broker_market_data_not_subscribed'
        native.assert_awaited_once()
        errors = [r for r in caplog.records if 'awaits an actual source change' in r.message]
        assert len(errors) == 1

        await subscribe(request(january), 'ws:second')
        assert native.await_count == 2
        assert native.await_args.args[0] is contracts[january]

        await subscribe(request(december, ticker=True), 'ws:second', force=True)
        assert native.await_count == 3
        assert native.await_args.args[0] is contracts[december]

        await service.resubscribe_all()
        await until(lambda: native.await_count == 4)
        assert native.await_args.args[0] is contracts[december]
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
