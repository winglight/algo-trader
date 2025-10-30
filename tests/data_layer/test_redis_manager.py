from __future__ import annotations

import asyncio
import json
import httpx
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Mapping, Sequence

import pytest

from src.data_layer import DataSubscriptionRequest, EventEnvelope
from src.data_layer.redis_manager import RedisDataLayerManager
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.settings import RedisSettings
from src.server.market_data import (
    MarketDataBarPayload,
    MarketDataRangeResponse,
    MarketDataServiceClient,
)


class _StubPubSub:
    class _Listener(AsyncIterator[Mapping[str, Any]]):
        def __init__(
            self,
            parent: "_StubPubSub",
            pattern: str,
            loop: asyncio.AbstractEventLoop,
            queue: asyncio.Queue[Mapping[str, Any]],
        ) -> None:
            self._parent = parent
            self._pattern = pattern
            self.loop = loop
            self._queue = queue
            self._closed = False

        def __aiter__(self) -> "_StubPubSub._Listener":
            return self

        async def __anext__(self) -> Mapping[str, Any]:
            if self._closed:
                raise StopAsyncIteration
            return await self._queue.get()

        async def aclose(self) -> None:
            if self._closed:
                return
            self._closed = True
            listeners = self._parent._streams.get(self._pattern)
            if listeners and (self.loop, self._queue) in listeners:
                listeners.remove((self.loop, self._queue))

    def __init__(self) -> None:
        self._streams: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Mapping[str, Any]]]]] = {}

    async def listen(self, pattern: str) -> AsyncIterator[Mapping[str, Any]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue()
        self._streams.setdefault(pattern, []).append((loop, queue))
        return self._Listener(self, pattern, loop, queue)

    def emit(self, pattern: str, payload: Mapping[str, Any]) -> None:
        for loop, queue in list(self._streams.get(pattern, [])):
            future = asyncio.run_coroutine_threadsafe(queue.put(dict(payload)), loop)
            future.result()


class _StubMarketDataClient:
    def __init__(self) -> None:
        self.fetch_calls: list[tuple[str, str]] = []
        self.closed = False

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str,
        start=None,
        end=None,
        source: str | None = None,
        force_ib: bool | None = None,
    ) -> MarketDataRangeResponse:
        self.fetch_calls.append((symbol, timeframe))
        bar = MarketDataBarPayload(
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            open=10.0,
            high=11.0,
            low=9.5,
            close=10.5,
            volume=7.0,
        )
        return MarketDataRangeResponse(
            symbol=symbol,
            timeframe=timeframe,
            count=1,
            items=[bar],
        )

    async def aclose(self) -> None:
        self.closed = True

    def set_base_url_resolver(self, resolver) -> None:  # pragma: no cover - stub
        self.resolver = resolver


class _LoopAwarePubSub:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue()
        self.patterns: list[str] = []
        self.channels: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.channels.append(channel)

    async def psubscribe(self, pattern: str) -> None:
        self.patterns.append(pattern)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)

    async def punsubscribe(self, pattern: str) -> None:
        self.unsubscribed.append(pattern)

    def listen(self) -> AsyncIterator[Mapping[str, Any]]:
        async def _iterator() -> AsyncIterator[Mapping[str, Any]]:
            try:
                while True:
                    message = await self.queue.get()
                    yield message
            finally:
                self.closed = True

        return _iterator()

    def close(self) -> None:
        self.closed = True


class _LoopAwareRedisClient:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.pubsub_instances: list[_LoopAwarePubSub] = []
        self.closed = False
        self.close_calls: list[asyncio.AbstractEventLoop] = []

    async def ping(self) -> bool:
        return True

    def pubsub(self) -> _LoopAwarePubSub:
        loop = asyncio.get_running_loop()
        pubsub = _LoopAwarePubSub(loop)
        self.pubsub_instances.append(pubsub)
        return pubsub

    async def close(self) -> None:
        self.closed = True
        self.close_calls.append(asyncio.get_running_loop())


@pytest.mark.anyio
async def test_redis_data_layer_manager_history_and_events(anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Redis data layer manager tests require asyncio backend")
    settings = RedisSettings()
    redis_manager = RedisClientManager(settings, client_factory=lambda _: None)
    pubsub = _StubPubSub()
    client = _StubMarketDataClient()
    manager = RedisDataLayerManager(
        redis_manager,
        market_data_client=client,
        pubsub=pubsub,  # type: ignore[arg-type]
    )

    request = DataSubscriptionRequest(
        channel="market.bar",
        symbol="ES",
        interval="1m",
    )
    history = await manager.history(request)
    assert history
    assert history[0]["symbol"] == "ES"
    assert client.fetch_calls == [("ES", "1m")]

    received: list[Any] = []

    def _callback(envelope) -> None:
        received.append(envelope)

    token = manager.event_bus.subscribe("market.bar.1m", _callback)
    pubsub.emit(
        "market.bar.1m",
        {
            "symbol": "ES",
            "bar": {
                "timestamp": datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc).isoformat(),
                "open": 10.5,
                "high": 11.0,
                "low": 10.0,
                "close": 10.8,
                "volume": 5.0,
            },
        },
    )

    await asyncio.sleep(0.05)
    assert received
    manager.event_bus.unsubscribe(token)

    await manager.aclose()
    assert client.closed is True


@pytest.mark.anyio
async def test_event_bus_subscribes_from_secondary_loop(anyio_backend) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Redis data layer manager tests require asyncio backend")

    created_clients: list[_LoopAwareRedisClient] = []

    def _factory(_: dict[str, Any]) -> _LoopAwareRedisClient:
        loop = asyncio.get_running_loop()
        client = _LoopAwareRedisClient(loop)
        created_clients.append(client)
        return client

    settings = RedisSettings()
    redis_manager = RedisClientManager(settings, client_factory=_factory)
    pubsub_channel = PubSubChannel(redis_manager)
    market_client = _StubMarketDataClient()
    manager = RedisDataLayerManager(
        redis_manager,
        market_data_client=market_client,
        pubsub=pubsub_channel,
    )

    received: list[EventEnvelope] = []

    def _callback(envelope: EventEnvelope) -> None:
        received.append(envelope)

    token = manager.event_bus.subscribe("events.*", _callback)

    await asyncio.sleep(0.05)
    assert created_clients, "Expected loop-specific Redis client to be created"

    client = created_clients[0]
    assert client.loop is not asyncio.get_running_loop()
    assert client.pubsub_instances, "Expected pubsub instance to be created for event loop"
    pubsub = client.pubsub_instances[0]
    payload = {
        "type": "pmessage",
        "channel": "events.foo",
        "data": json.dumps({"symbol": "ES"}),
    }
    future = asyncio.run_coroutine_threadsafe(pubsub.queue.put(payload), pubsub.loop)
    future.result(timeout=1)

    await asyncio.sleep(0.05)
    assert received, "Expected callback to receive message from secondary loop"
    assert received[0].topic == "events.*"
    assert received[0].payload["symbol"] == "ES"

    manager.event_bus.unsubscribe(token)
    await asyncio.sleep(0.05)

    await manager.aclose()

    assert pubsub.closed is True
    assert client.closed is True
    assert client.close_calls, "Expected Redis pubsub client to be closed"
    assert all(call is client.loop for call in client.close_calls)


def test_history_across_sequential_event_loops() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "symbol": "ES",
                "timeframe": "1m",
                "count": 1,
                "items": [
                    {
                        "timestamp": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
                        "open": 10.0,
                        "high": 11.0,
                        "low": 9.5,
                        "close": 10.5,
                        "volume": 7.0,
                    }
                ],
            },
        )

    transport = httpx.MockTransport(_handler)
    client = MarketDataServiceClient("http://example.test", transport=transport)
    settings = RedisSettings()
    redis_manager = RedisClientManager(settings, client_factory=lambda _: None)
    manager = RedisDataLayerManager(
        redis_manager,
        market_data_client=client,
        pubsub=_StubPubSub(),  # type: ignore[arg-type]
    )

    request = DataSubscriptionRequest(
        channel="market.bar",
        symbol="ES",
        interval="1m",
    )

    def _run_history() -> Sequence[Mapping[str, Any]]:
        return asyncio.run(manager.history(request))

    first = _run_history()
    second = _run_history()

    assert len(first) == 1
    assert len(second) == 1
    assert second == first

    asyncio.run(manager.aclose())
