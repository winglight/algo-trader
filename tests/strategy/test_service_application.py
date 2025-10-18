import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.server.market_data import (
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopResponse,
)
from src.strategy.repository import StrategyRiskSettingsRepository as BaseRiskRepository
from src.strategy_service.application import create_app
from src.strategy.resources import StrategyServiceResources


class _StubPubSub:
    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)
        await asyncio.sleep(0)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def listen(self):
        if False:  # pragma: no cover - generator stub
            yield {}
        await asyncio.sleep(0)


class _StubRedis:
    def __init__(self) -> None:
        self.pubsub_instance = _StubPubSub()
        self.published: list[tuple[str, str]] = []

    async def ping(self) -> bool:
        await asyncio.sleep(0)
        return True

    def pubsub(self) -> _StubPubSub:
        return self.pubsub_instance

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        await asyncio.sleep(0)
        return 1

    async def close(self) -> None:
        await asyncio.sleep(0)


def test_create_app_auto_configures_risk_repository(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.setenv("MARIADB_URL", "sqlite:///:memory:")
    monkeypatch.delenv("STRATEGY_AUTO_CONFIGURE_DATABASE", raising=False)

    class _StubRiskRepository(BaseRiskRepository):
        async def list(self):  # type: ignore[override]
            return []

    monkeypatch.setattr(
        "src.strategy_service.application.StrategyRiskSettingsRepository",
        lambda session_factory: _StubRiskRepository(session_factory, ensure_schema=True),
    )

    stub_redis = _StubRedis()

    async def fake_init_pool(self: RedisClientManager) -> _StubRedis:
        self._client = stub_redis
        return stub_redis

    async def fake_shutdown_pool(self: RedisClientManager) -> None:
        await stub_redis.close()
        self._client = None

    monkeypatch.setattr(
        RedisClientManager, "init_pool", fake_init_pool, raising=False
    )
    monkeypatch.setattr(
        RedisClientManager, "shutdown_pool", fake_shutdown_pool, raising=False
    )

    settings = strategy_settings_factory({"publish_status_events": False})
    app = create_app(settings=settings)

    with TestClient(app) as client:
        assert client.app.state.strategy_risk_repository is not None
        assert (
            client.app.state.strategy_risk_repository
            is client.app.state.strategy_resources.risk_repository
        )
        assert client.app.state.logger is not None
        assert client.app.state.strategy_resources.logging_config is not None


def test_create_app_injects_pubsub_dependency(monkeypatch, strategy_settings_factory) -> None:
    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_DATABASE", "false")

    stub_redis = _StubRedis()
    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    settings = strategy_settings_factory({
        "publish_status_events": False,
        "market_data_dom_channel": "test.market.dom",
        "market_data_ticker_channel": "test.market.ticker",
        "market_data_bar_channel": "test.market.bar",
        "orders_channel_prefix": "orders.",
    })
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        deps = client.app.state.strategy_resources.shared_dependencies
        assert "pubsub" in deps
        assert deps["pubsub"] is resources.pubsub_channel
        assert "dom_service" in deps
        manager_state = client.app.state.strategy_manager
    assert manager_state._dependencies["pubsub"] is deps["pubsub"]
    assert manager_state._dependencies["dom_service"] is deps["dom_service"]
    assert deps["dom_channel"] == settings.market_data_dom_channel
    assert deps["ticker_channel"] == settings.market_data_ticker_channel
    assert deps["bar_channel"] == settings.market_data_bar_channel


@pytest.mark.anyio("asyncio")
async def test_strategy_application_bootstraps_market_data(
    monkeypatch, strategy_settings_factory
) -> None:
    start_payloads: list[dict[str, object]] = []
    stop_payloads: list[str] = []
    subscription_ids: list[str] = []
    created_clients: list["_DummyClient"] = []

    monkeypatch.setenv("MARIADB_URL", "sqlite:///:memory:")
    monkeypatch.delenv("STRATEGY_AUTO_CONFIGURE_DATABASE", raising=False)

    class _StubRiskRepository(BaseRiskRepository):
        async def list(self):  # type: ignore[override]
            return []

    monkeypatch.setattr(
        "src.strategy_service.application.StrategyRiskSettingsRepository",
        lambda session_factory: _StubRiskRepository(session_factory, ensure_schema=True),
    )

    class _DummyClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float | httpx.Timeout = 20.0,
            transport=None,
            base_url_resolver=None,
        ) -> None:
            self.base_url = base_url
            self.timeout = timeout
            self.transport = transport
            self.closed = False
            created_clients.append(self)

        async def start_subscription(self, request):
            if hasattr(request, "model_dump"):
                payload = request.model_dump()
            else:  # pragma: no cover - defensive fallback
                payload = dict(request)
            start_payloads.append(payload)
            metadata = payload.get("metadata") or {}
            subscription_id = (
                f"{payload['symbol']}-{metadata.get('owner_id', '')}-{metadata.get('timeframe') or 'none'}"
            )
            subscription_ids.append(subscription_id)
            return MarketDataSubscriptionResponse(
                subscription_id=subscription_id,
                status="created",
                historical_bars=[],
                latest_dom=None,
                latest_ticker=None,
                latest_bar=None,
            )

        async def stop_subscription(self, subscription):
            if isinstance(subscription, str):
                subscription_id = subscription
            else:
                subscription_id = subscription.subscription_id
            stop_payloads.append(subscription_id)
            return MarketDataSubscriptionStopResponse(subscription_id=subscription_id)

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "src.common.market_data.bootstrap.MarketDataServiceClient",
        _DummyClient,
    )

    stub_redis = _StubRedis()

    async def fake_init_pool(self: RedisClientManager) -> _StubRedis:
        self._client = stub_redis
        return stub_redis

    async def fake_shutdown_pool(self: RedisClientManager) -> None:
        await stub_redis.close()
        self._client = None

    monkeypatch.setattr(
        RedisClientManager, "init_pool", fake_init_pool, raising=False
    )
    monkeypatch.setattr(
        RedisClientManager, "shutdown_pool", fake_shutdown_pool, raising=False
    )

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "market_data_rest_instruments": (("ES", "1s"),),
        }
    )
    resources = StrategyServiceResources()
    app = create_app(settings=settings, resources=resources)

    with TestClient(app):
        helper = app.state.market_data_bootstrapper
        assert helper is resources.market_data_bootstrapper

    assert start_payloads, "strategy service should request subscription during startup"
    payload = start_payloads[0]
    assert payload["symbol"] == "ES"
    assert payload["enable_dom"] is True
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is True
    assert payload["dom_throttle_seconds"] == pytest.approx(
        settings.market_data_dom_throttle_seconds
    )
    assert payload["ticker_throttle_seconds"] == pytest.approx(
        settings.market_data_ticker_throttle_seconds
    )
    assert payload["bar_throttle_seconds"] == pytest.approx(
        settings.market_data_bar_throttle_seconds
    )
    assert payload["metadata"]["owner_id"] == "strategy-service"
    assert payload["metadata"]["timeframe"] == "1s"
    assert payload["metadata"]["origin"] == "strategy-settings"
    assert payload["metadata"]["symbol"] == "ES"

    assert stop_payloads == subscription_ids
    assert created_clients and created_clients[0].closed is True
