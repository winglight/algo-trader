from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Mapping

import pytest

from src.data_layer import DataSubscriptionRequest
from src.data_layer.redis_manager import RedisDataLayerManager
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.server.market_data import MarketDataBarPayload, MarketDataRangeResponse


class _StubPubSub:
    def __init__(self) -> None:
        self._streams: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Mapping[str, Any]]]]] = {}

    async def listen(self, pattern: str) -> AsyncIterator[Mapping[str, Any]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Mapping[str, Any]] = asyncio.Queue()
        self._streams.setdefault(pattern, []).append((loop, queue))

        async def _iterator() -> AsyncIterator[Mapping[str, Any]]:
            try:
                while True:
                    payload = await queue.get()
                    yield payload
            finally:
                listeners = self._streams.get(pattern)
                if listeners is not None and (loop, queue) in listeners:
                    listeners.remove((loop, queue))

        return _iterator()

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
