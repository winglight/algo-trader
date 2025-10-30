from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

from src.data_layer import DataSubscriptionRequest, DataSubscriptionToken, reset_data_source_manager
from src.server.market_data import MarketDataBarPayload, MarketDataRangeResponse
from src.strategy.resources import StrategyServiceResources
from src.strategy.runtime import DomRuntimeTelemetryService
from src.strategies.candle import CandleSubscriptionStrategy
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings


class _StubListener:
    def __aiter__(self):  # pragma: no cover - interface stub
        return self

    async def __anext__(self):  # pragma: no cover - interface stub
        await asyncio.sleep(0.1)
        raise StopAsyncIteration


class _StubPubSub:
    async def listen(self, pattern: str):  # pragma: no cover - interface stub
        return _StubListener()


class _StubMarketDataClient:
    def __init__(self, base_url: str, *, timeout: Any = None, base_url_resolver=None, transport=None) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.resolver = base_url_resolver
        self.closed = False
        self.history_calls: list[tuple[str, str]] = []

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
        self.history_calls.append((symbol, timeframe))
        bar = MarketDataBarPayload(
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            open=100.0,
            high=101.0,
            low=99.5,
            close=100.5,
            volume=12.0,
        )
        return MarketDataRangeResponse(symbol=symbol, timeframe=timeframe, count=1, items=[bar])

    async def aclose(self) -> None:
        self.closed = True

    def set_base_url_resolver(self, resolver) -> None:
        self.resolver = resolver


@pytest.fixture(autouse=True)
def _reset_data_source_manager_fixture() -> None:
    reset_data_source_manager()
    yield
    reset_data_source_manager()


@pytest.mark.anyio("asyncio")
async def test_strategy_resources_provides_unified_manager(monkeypatch, strategy_settings_factory) -> None:
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    monkeypatch.setenv("MARKET_DATA_REDIS_BAR_CHANNEL", "market.bar")

    monkeypatch.setattr(
        "src.strategy.resources.MarketDataServiceClient",
        _StubMarketDataClient,
    )

    settings = strategy_settings_factory({
        "market_data_rest_base_url": "http://market.test",
        "publish_status_events": False,
        "MARKET_DATA_REDIS_BAR_CHANNEL": "market.bar",
    })

    redis_manager = RedisClientManager(RedisSettings(), client_factory=lambda _: None)
    resources = StrategyServiceResources(redis_manager=redis_manager)
    pubsub = _StubPubSub()
    resources.pubsub_channel = pubsub  # type: ignore[assignment]
    resources.shared_dependencies["pubsub"] = pubsub

    resources.initialise(settings)

    manager = resources.data_layer_manager
    assert manager is not None
    assert resources.shared_dependencies["data_layer_manager"] is manager

    request = DataSubscriptionRequest(channel="market.bar", symbol="ES", interval="1m")
    token = await manager.subscribe(request)
    assert isinstance(token, DataSubscriptionToken)

    strategy = CandleSubscriptionStrategy(name="alpha", symbol="ES")
    telemetry = DomRuntimeTelemetryService(stale_after=1.0, max_logs=5)
    bar_channel = resources.shared_dependencies.get("bar_channel")
    assert bar_channel == "market.bar"

    strategy.set_dependencies(
        event_dispatcher=lambda *_: None,
        runtime_telemetry=telemetry,
        bar_channel=bar_channel,
    )

    expected_channel = "market.bar-ES"
    assert strategy._resolve_bar_channel() == expected_channel
    assert strategy._resolve_unified_event_channel() == expected_channel

    assert strategy.start() is True
    assert strategy._use_unified_data is True
    client = getattr(manager, "_client", None)
    assert client is not None
    assert getattr(client, "history_calls", []) == [("ES", "1m")]

    strategy.stop()
    await manager.unsubscribe(token)
    await manager.aclose()
