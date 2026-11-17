"""Real SDK -> Runner HTTP -> publisher -> Market Data, with synthetic broker I/O."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from ib_async import Contract
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.broker.dto import RealTimePrice
from ati_shared_sdk.common.broker.errors import BrokerError
from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings
from src.market_data import service as market_module
from src.market_data.config import MarketDataServiceSettings
from src.market_data.routes.subscription import _get_service, router
from src.market_data.service import MarketDataService
from fastapi import FastAPI


class Listener:
    def __init__(self, bus, channel):
        self.bus, self.channel = bus, channel
        self.queue = asyncio.Queue()
        self.closed = False

    async def __anext__(self):
        return await self.queue.get()

    async def aclose(self):
        self.closed = True
        self.bus.listeners.pop(self.channel, None)


class Bus:
    """Pub/sub drops publications before a listener exists, as Redis does."""

    def __init__(self):
        self.listeners = {}
        self.dropped = []

    async def listen(self, channel):
        listener = Listener(self, channel)
        self.listeners[channel] = listener
        return listener

    async def publish(self, channel, payload):
        listener = self.listeners.get(channel)
        if listener:
            listener.queue.put_nowait(payload)
        else:
            self.dropped.append(payload)


class DelayedHandle(httpx.AsyncBaseTransport):
    def __init__(self, app):
        self.transport = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request):
        response = await self.transport.handle_async_request(request)
        if request.url.path == "/broker/streams/realtime-price":
            # Model a valid network schedule: native data is ready before the
            # HTTP handle reaches the consumer. Never invoke another broker.
            for _ in range(4):
                await asyncio.sleep(0)
        return response


@pytest_asyncio.fixture
async def pipeline(monkeypatch):
    app = create_app(
        BrokerRunnerSettings(
            adapter_entrypoint="src.broker_adapters.sim:create_adapter",
            service_registry_enabled=False,
            redis_url=None,
        )
    )
    async with app.router.lifespan_context(app):
        bus = Bus()
        app.state.stream_manager._publisher = bus
        closed = asyncio.Event()
        source_time = datetime.now(UTC)
        calls = []
        mode = {"reject": False}

        async def prices(_contract, *, snapshot=False):
            calls.append(snapshot)

            async def iterator():
                try:
                    if mode["reject"]:
                        raise BrokerError(
                            "not subscribed",
                            code="broker_market_data_not_subscribed",
                            details={"nativeCode": 354, "recovery": "WAIT_SOURCE"},
                        )
                    yield RealTimePrice("QQQ", 100, 102, 101, 1, 99, source_time)
                    if not snapshot:
                        await asyncio.Event().wait()
                finally:
                    closed.set()

            source = iterator()

            class NativeRequest:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return await anext(source)

                async def aclose(self):
                    await source.aclose()
                    closed.set()

            return NativeRequest()

        monkeypatch.setattr(app.state.adapter, "stream_real_time_price", prices)
        resolver = SimpleNamespace(
            resolve=AsyncMock(return_value=SimpleNamespace(base_url="http://runner"))
        )
        sdk = BrokerRunnerClient(resolver)
        sdk._pubsub = bus
        sdk._base_url = "http://runner"
        async with httpx.AsyncClient(
            transport=DelayedHandle(app), base_url="http://runner"
        ) as client:
            sdk._client = client
            yield SimpleNamespace(
                app=app,
                bus=bus,
                sdk=sdk,
                closed=closed,
                source_time=source_time,
                calls=calls,
                mode=mode,
            )


@pytest.mark.asyncio
async def test_native_snapshot_first_tick_survives_handle_response_race(pipeline):
    stream = await pipeline.sdk.stream_real_time_price({"symbol": "QQQ", "conId": 1}, snapshot=True)
    try:
        tick = await asyncio.wait_for(anext(stream), 0.1)
        assert tick.last == 101 and tick.timestamp == pipeline.source_time
        assert stream._owner_id and not pipeline.bus.dropped
        assert pipeline.calls == [True]
    finally:
        await stream.aclose()
    assert pipeline.closed.is_set() and not pipeline.bus.listeners
    assert pipeline.app.state.stream_manager.active_stream_count == 0


@pytest.mark.asyncio
async def test_latest_price_history_timeout_keeps_first_real_fallback_quote(pipeline, monkeypatch):
    market = MarketDataService(MarketDataServiceSettings())
    monkeypatch.setattr(market_module, "_LATEST_PRICE_HISTORY_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(market_module, "_LATEST_PRICE_SNAPSHOT_TIMEOUT_SECONDS", 0.2)

    async def blocked(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(market, "_fetch_latest_price_bar_snapshot", blocked)
    monkeypatch.setattr(market, "_ensure_ib_client", AsyncMock(return_value=pipeline.sdk))
    monkeypatch.setattr(
        market,
        "_resolve_contract",
        AsyncMock(return_value=Contract(symbol="QQQ", conId=1, secType="STK", currency="USD")),
    )
    monkeypatch.setattr(market, "_live_market_data_paused", lambda **kwargs: (False, None))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: market
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://market"
    ) as client:
        response = await client.get(
            "/market/price/latest?symbol=QQQ&snapshot=true&force_refresh=true"
        )
    assert response.status_code == 200, response.text
    assert response.json()["price"] == 101
    assert (
        datetime.fromisoformat(response.json()["timestamp"].replace("Z", "+00:00"))
        == pipeline.source_time
    )
    assert pipeline.calls == [True] and not pipeline.bus.dropped
    assert pipeline.closed.is_set() and pipeline.app.state.stream_manager.active_stream_count == 0


@pytest.mark.asyncio
async def test_native_rejection_is_delivered_without_a_retry_or_feed_change(pipeline):
    pipeline.mode["reject"] = True
    stream = await pipeline.sdk.stream_real_time_price({"symbol": "QQQ"}, snapshot=True)
    try:
        with pytest.raises(BrokerError) as caught:
            await asyncio.wait_for(anext(stream), 0.1)
        assert caught.value.code == "broker_market_data_not_subscribed"
        assert caught.value.details == {"nativeCode": 354, "recovery": "WAIT_SOURCE"}
        assert pipeline.calls == [True] and not pipeline.bus.dropped
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_closing_continuous_price_stream_releases_native_owner_and_listener(pipeline):
    stream = await pipeline.sdk.stream_real_time_price({"symbol": "QQQ"}, snapshot=False)
    assert (await asyncio.wait_for(anext(stream), 0.1)).last == 101
    assert pipeline.app.state.stream_manager.active_stream_count == 1
    await stream.aclose()
    assert pipeline.closed.is_set() and not pipeline.bus.listeners
    assert pipeline.app.state.stream_manager.active_stream_count == 0


@pytest.mark.asyncio
async def test_old_caller_without_owner_retains_unleased_protocol(pipeline):
    response = await pipeline.sdk._client.post(
        "/broker/streams/realtime-price", json={"contract": {"symbol": "QQQ"}, "snapshot": True}
    )
    assert response.status_code == 200
    assert response.json()["owner_id"] is None and not response.json()["activation_required"]


@pytest.mark.asyncio
async def test_unclaimed_price_handle_expires_and_closes_native_request(pipeline):
    response = await pipeline.sdk._client.post(
        "/broker/streams/realtime-price",
        json={
            "contract": {"symbol": "QQQ"},
            "snapshot": True,
            "owner_id": "consumer-lost-before-listen",
            "heartbeat_timeout_seconds": 1,
        },
    )
    assert response.status_code == 200 and response.json()["activation_required"]
    assert pipeline.app.state.stream_manager.active_stream_count == 1
    assert not pipeline.bus.dropped and not pipeline.closed.is_set()
    await asyncio.wait_for(pipeline.closed.wait(), 2)
    assert pipeline.app.state.stream_manager.active_stream_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", ["invalid", "nan", "inf", "-inf", 0, -1])
async def test_invalid_owner_deadline_cannot_allocate_a_native_stream(pipeline, timeout):
    response = await pipeline.sdk._client.post(
        "/broker/streams/realtime-price",
        json={
            "contract": {"symbol": "QQQ"},
            "owner_id": "owner",
            "heartbeat_timeout_seconds": timeout,
        },
    )
    assert response.status_code == 400, response.text
    assert not pipeline.calls and pipeline.app.state.stream_manager.active_stream_count == 0
