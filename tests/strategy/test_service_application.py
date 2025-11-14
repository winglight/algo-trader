import asyncio
import logging
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from src.data_layer import (
    BusSubscriptionToken,
    DataSubscriptionToken,
    reset_data_source_manager,
    set_data_source_manager,
)
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.server.market_data import MarketDataSubscriptionStopResponse
from src.shared.service_config import ResolvedRedisConfig, ResolvedServiceConfig
from src.strategy.repository import (
    StrategyRecord,
    StrategyRiskSettingsRepository as BaseRiskRepository,
)
from src.strategy.registry import StrategyConfigModel
from src.strategy_service.application import create_app
from src.strategy.resources import StrategyServiceResources
from src.strategies.candle import CandleSubscriptionStrategy
from tests.common.market_data import build_subscription_response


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
        self.storage: dict[str, dict[str, str]] = {}

    async def ping(self) -> bool:
        await asyncio.sleep(0)
        return True

    def pubsub(self) -> _StubPubSub:
        return self.pubsub_instance

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        await asyncio.sleep(0)
        return 1

    async def hset(self, key: str, field: str, value: str) -> int:
        bucket = self.storage.setdefault(key, {})
        created = field not in bucket
        bucket[field] = value
        await asyncio.sleep(0)
        return 1 if created else 0

    async def hdel(self, key: str, field: str) -> int:
        bucket = self.storage.get(key)
        if bucket is None or field not in bucket:
            await asyncio.sleep(0)
            return 0

        del bucket[field]
        if not bucket:
            self.storage.pop(key, None)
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

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "market_data_rest_base_url": "http://127.0.0.1:8102",
        }
    )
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
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_REDIS", "true")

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


def test_dom_service_bootstrapper_ready_before_dom_monitor(
    monkeypatch, strategy_settings_factory
) -> None:
    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_DATABASE", "false")

    resources = StrategyServiceResources()
    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "market_data_rest_base_url": "http://127.0.0.1:8102",
        }
    )
    # Simulate services initialising before Redis is configured
    resources.initialise(settings)
    assert resources.market_data_bootstrapper is None
    assert resources.dom_service is None

    manager = RedisClientManager(RedisSettings())
    resources.redis_manager = manager

    create_app(settings=settings, resources=resources)

    dom_service = resources.dom_service
    assert dom_service is not None
    assert getattr(dom_service, "_bootstrapper", None) is not None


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
            return build_subscription_response(
                subscription_id=subscription_id,
                symbol=payload.get("symbol", "UNKNOWN"),
                status="created",
                historical_bars=[],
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
            "market_data_rest_base_url": "http://market.local",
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


@pytest.mark.anyio("asyncio")
async def test_restart_starts_persisted_dom_strategy(
    monkeypatch, strategy_settings_factory, anyio_backend
) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Strategy restart test requires asyncio backend")
    class _RecordingOrderExecutor:
        def __init__(self) -> None:
            self.orders: list[tuple[str, list[dict[str, object]]]] = []

        async def handle_orders(self, strategy, orders) -> None:
            payload = [dict(order) for order in orders]
            self.orders.append((strategy.name, payload))

    class _StubStrategyRepository:
        session_factory = None

        def __init__(self, records: list[StrategyRecord]) -> None:
            self._records_by_name = {record.title: record for record in records}
            self._records_by_id = {record.id: record for record in records}

        async def list(self) -> list[StrategyRecord]:
            return list(self._records_by_name.values())

        async def get_record(self, key):
            return self._records_by_name.get(key) or self._records_by_id.get(key)

    class _StubRiskRepository:
        session_factory = None

        async def list(self):
            return []

    now = datetime.now(timezone.utc)
    record = StrategyRecord(
        id=1,
        strategy_type="dom_momentum",
        strategy_origin="internal",
        title="Alpha",
        description="Alpha DOM",
        file_path=None,
        enabled=True,
        parameters={},
        schedule=None,
        scanner_profile=None,
        scanner_schedule=None,
        scanner_filter_definitions=None,
        child_strategy_type=None,
        child_parameters={},
        max_children=None,
        selection_limit=None,
        primary_symbol="ES",
        data_source=None,
        trigger_count=0,
        last_triggered_at=None,
        created_at=now,
        updated_at=now,
    )
    repository = _StubStrategyRepository([record])
    risk_repository = _StubRiskRepository()
    order_executor = _RecordingOrderExecutor()
    pubsub = _StubPubSub()

    class _StubMarketDataClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float = 5.0,
            transport=None,
            base_url_resolver=None,
        ) -> None:
            self.base_url = base_url
            self.timeout = timeout
            self.transport = transport
            self.closed = False

        async def start_subscription(self, request):
            if hasattr(request, "model_dump"):
                payload = request.model_dump()
            else:
                payload = dict(request)
            subscription_id = f"{payload['symbol']}-{payload.get('timeframe') or 'none'}"
            return build_subscription_response(
                subscription_id=subscription_id,
                symbol=payload.get("symbol", "UNKNOWN"),
                status="created",
                historical_bars=[],
            )

        async def stop_subscription(self, subscription):
            if hasattr(subscription, "subscription_id"):
                subscription_id = subscription.subscription_id
            else:
                subscription_id = str(subscription)
            return MarketDataSubscriptionStopResponse(subscription_id=subscription_id)

        async def list_subscriptions(self):
            return []

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "src.common.market_data.bootstrap.MarketDataServiceClient",
        _StubMarketDataClient,
    )

    resources = StrategyServiceResources(
        repository=repository,
        risk_repository=risk_repository,
        order_executor=order_executor,
    )
    resources.set_market_data_dependencies(pubsub=pubsub)

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "publish_metric_events": False,
            "service_registry_enabled": False,
            "service_discovery_enabled": False,
        }
    )
    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        runner = app.state.strategy_runner
        manager = app.state.strategy_manager
        strategy = manager.get("Alpha")
        assert strategy.active is True

        await runner.dispatch_market_event(
            "Alpha", {"bid_volume": 400, "ask_volume": 10}
        )

        async def _wait_for_orders() -> None:
            while not order_executor.orders:
                await asyncio.sleep(0.05)

        await asyncio.wait_for(_wait_for_orders(), timeout=1.0)

        recorded_name, recorded_orders = order_executor.orders[0]
        assert recorded_name == "Alpha"
        assert recorded_orders
        assert recorded_orders[0]["side"] == "BUY"


@pytest.mark.anyio("asyncio")
async def test_unified_startup_preserves_unified_candle_subscription(
    monkeypatch, caplog, strategy_settings_factory, anyio_backend
) -> None:
    if anyio_backend != "asyncio":
        pytest.skip("Unified candle startup test requires asyncio backend")
    monkeypatch.setenv("DATA_LAYER_MODE", "unified")
    reset_data_source_manager()

    class _StubEventBus:
        def __init__(self) -> None:
            self.subscriptions: list[str] = []

        def subscribe(self, pattern: str, callback):  # noqa: D401 - simple stub
            token = BusSubscriptionToken(
                topic=pattern, identifier=f"token-{len(self.subscriptions)}"
            )
            self.subscriptions.append(pattern)
            return token

        def unsubscribe(self, token: BusSubscriptionToken) -> None:
            self.subscriptions = [
                pattern for pattern in self.subscriptions if pattern != token.topic
            ]

    class _StubUnifiedManager:
        def __init__(self) -> None:
            self.event_bus = _StubEventBus()
            self.history_calls: list[object] = []
            self.subscribe_requests: list[object] = []
            self.unsubscribe_tokens: list[DataSubscriptionToken] = []
            self.resolver = None

        def set_base_url_resolver(self, resolver) -> None:  # noqa: D401 - simple stub
            self.resolver = resolver

        async def history(self, request):
            self.history_calls.append(request)
            return []

        async def subscribe(self, request):
            self.subscribe_requests.append(request)
            return DataSubscriptionToken(
                channel=getattr(request, "channel", "market.bar"),
                symbol=getattr(request, "symbol", ""),
                identifier=f"sub-{len(self.subscribe_requests)}",
                options=getattr(request, "options", None),
            )

        async def unsubscribe(self, token: DataSubscriptionToken) -> None:
            self.unsubscribe_tokens.append(token)

    class _StubOrderExecutor:
        def __init__(self) -> None:
            self.orders: list[tuple[str, list[dict[str, object]]]] = []

        async def handle_orders(self, strategy, orders) -> None:
            payload = [dict(order) for order in orders]
            self.orders.append((strategy.name, payload))

    class _StubRepository:
        session_factory = None

        async def list(self) -> list[StrategyRecord]:
            return []

        async def get_record(self, key):  # noqa: ARG002
            return None

    class _StubRiskRepository:
        session_factory = None

        async def list(self):
            return []

    order_executor = _StubOrderExecutor()
    stub_manager = _StubUnifiedManager()
    repository = _StubRepository()
    risk_repository = _StubRiskRepository()

    class _StubMarketDataClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float = 5.0,
            transport=None,
            base_url_resolver=None,
        ) -> None:
            self.base_url = base_url
            self.timeout = timeout
            self.transport = transport
            self.closed = False

        async def start_subscription(self, request):
            if hasattr(request, "model_dump"):
                payload = request.model_dump()
            else:
                payload = dict(request)
            subscription_id = f"{payload['symbol']}-{payload.get('timeframe') or 'none'}"
            return build_subscription_response(
                subscription_id=subscription_id,
                symbol=payload.get("symbol", "UNKNOWN"),
                status="created",
                historical_bars=[],
            )

        async def stop_subscription(self, subscription):
            if hasattr(subscription, "subscription_id"):
                subscription_id = subscription.subscription_id
            else:
                subscription_id = str(subscription)
            return MarketDataSubscriptionStopResponse(subscription_id=subscription_id)

        async def list_subscriptions(self):
            return []

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "src.common.market_data.bootstrap.MarketDataServiceClient",
        _StubMarketDataClient,
    )

    resources = StrategyServiceResources(
        repository=repository,
        risk_repository=risk_repository,
        order_executor=order_executor,
    )

    def _fake_ensure_manager(self, settings=None) -> None:  # noqa: D401 - simple stub
        self.shared_dependencies["data_layer_manager"] = stub_manager
        self.data_layer_manager = stub_manager
        set_data_source_manager(stub_manager)

    monkeypatch.setattr(
        StrategyServiceResources,
        "ensure_data_layer_manager",
        _fake_ensure_manager,
        raising=False,
    )

    async def _fake_load(self) -> list[str]:  # noqa: D401 - simple stub
        strategy = CandleSubscriptionStrategy(
            name="Unified Candle",
            symbol="ES",
            interval="1m",
        )
        self.manager.register(strategy, auto_start=False)
        config = StrategyConfigModel(
            id=1,
            strategy_type="CandleSubscriptionStrategy",
            title="Unified Candle",
            description="Unified Candle",
            enabled=True,
            parameters={},
            primary_symbol="ES",
        )
        self._strategy_configs[strategy.name] = config
        self._record_strategy_identity(strategy.name, config.id)
        return [strategy.name]

    monkeypatch.setattr(
        StrategyServiceResources,
        "load_persisted_strategies",
        _fake_load,
        raising=False,
    )

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "publish_metric_events": False,
            "service_registry_enabled": False,
            "service_discovery_enabled": False,
            "market_data_rest_base_url": "http://market-data",  # avoid resolver lookups
        }
    )
    app = create_app(settings=settings, resources=resources)

    caplog.set_level(logging.WARNING, logger="strategy.Unified Candle")

    try:
        async with app.router.lifespan_context(app):
            manager = app.state.strategy_manager
            strategy = manager.get("Unified Candle")
            assert getattr(strategy, "_use_unified_data") is True
            assert getattr(strategy, "_data_layer_subscription") is not None
            assert stub_manager.subscribe_requests
            warning_messages = [
                message
                for message in caplog.messages
                if "Unified candle subscription" in message
            ]
            assert not warning_messages
    finally:
        reset_data_source_manager()


def _install_resolver_stub(monkeypatch, config_map):
    class _FakeEndpoint:
        def __init__(self, url: str | None) -> None:
            self._url = url

        async def refresh(self, *, force: bool = False) -> str | None:  # noqa: ARG002
            return self._url

        async def resolve(self) -> str | None:
            return self._url

    class _FakeResolver:
        config = config_map

        def __init__(
            self,
            name,
            *,
            explicit_base_url=None,
            explicit_channel_prefix=None,
            explicit_channels=None,
            **_,
        ) -> None:
            base_url: str | None
            channel_prefix: str | None
            channels: dict[str, str]
            if name in self.config:
                base_url, channel_prefix, channels = self.config[name]
            else:
                base_url = explicit_base_url
                channel_prefix = explicit_channel_prefix
                channels = dict(explicit_channels or {})
            self._config = ResolvedServiceConfig(
                base_url=base_url,
                redis=ResolvedRedisConfig(
                    channel_prefix=channel_prefix,
                    channels=dict(channels),
                ),
                instance=None,
            )
            self._endpoint = _FakeEndpoint(base_url)

        @property
        def endpoint(self):
            return self._endpoint

        async def resolve(self, *, force: bool = False):  # noqa: ARG002
            return self._config

    monkeypatch.setattr(
        "src.strategy_service.application.ServiceConfigResolver",
        _FakeResolver,
    )


def _configure_stub_redis(monkeypatch):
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
    return stub_redis


def test_health_endpoint_reports_ok(monkeypatch, strategy_settings_factory) -> None:
    stub_redis = _configure_stub_redis(monkeypatch)
    settings = strategy_settings_factory({"publish_status_events": False})
    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["dependencies"]["redis"] is True
    assert "timestamp" in payload


def test_health_endpoint_reports_degraded_when_redis_missing(
    monkeypatch, strategy_settings_factory
) -> None:
    stub_redis = _configure_stub_redis(monkeypatch)
    settings = strategy_settings_factory({"publish_status_events": False})
    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        client.app.state.redis_client = None
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["dependencies"]["redis"] is False


def test_strategy_application_uses_discovery_config(
    monkeypatch, strategy_settings_factory
) -> None:
    stub_redis = _configure_stub_redis(monkeypatch)
    discovery_map = {
        "orders": (
            "http://orders.discovery",
            "disc.orders.",
            {"status": "disc.orders.status", "fills": "disc.orders.fill"},
        ),
        "market-data": (
            "http://market.discovery",
            "disc.market.",
            {
                "dom": "disc.market.dom",
                "ticker": "disc.market.ticker",
                "bar": "disc.market.bar",
            },
        ),
    }
    _install_resolver_stub(monkeypatch, discovery_map)

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "orders_service_base_url": "http://fallback-orders",
            "orders_channel_prefix": "fallback.orders.",
            "orders_status_channel": "fallback.orders.status",
            "orders_fill_channel": "fallback.orders.fill",
            "market_data_rest_base_url": "http://fallback-market",
            "market_data_channel_prefix": "fallback.market.",
            "market_data_dom_channel": "fallback.market.dom",
            "market_data_ticker_channel": "fallback.market.ticker",
            "market_data_bar_channel": "fallback.market.bar",
        }
    )

    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        resolved = client.app.state.strategy_settings
        assert resolved.orders_service_base_url == "http://orders.discovery"
        assert resolved.orders_channel_prefix == "disc.orders."
        assert resolved.orders_status_channel == "disc.orders.status"
        assert resolved.orders_fill_channel == "disc.orders.fill"
        assert resolved.market_data_rest_base_url == "http://market.discovery"
        assert resolved.market_data_channel_prefix == "disc.market."
        assert resolved.market_data_dom_channel == "disc.market.dom"
        assert resolved.market_data_ticker_channel == "disc.market.ticker"
        assert resolved.market_data_bar_channel == "disc.market.bar"

        bridge = client.app.state.orders_event_bridge
        assert bridge is not None
        assert bridge._channel_prefix == "disc.orders."  # type: ignore[attr-defined]
        assert bridge._status_channel == "disc.orders.status"  # type: ignore[attr-defined]
        assert bridge._fill_channel == "disc.orders.fill"  # type: ignore[attr-defined]


def test_strategy_application_uses_fallback_config_when_discovery_missing(
    monkeypatch, strategy_settings_factory
) -> None:
    stub_redis = _configure_stub_redis(monkeypatch)
    _install_resolver_stub(monkeypatch, {})

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "orders_service_base_url": "http://explicit-orders",
            "orders_channel_prefix": "explicit.orders.",
            "orders_status_channel": "explicit.orders.status",
            "orders_fill_channel": "explicit.orders.fill",
            "market_data_rest_base_url": "http://explicit-market",
            "market_data_channel_prefix": "explicit.market.",
            "market_data_dom_channel": "explicit.market.dom",
            "market_data_ticker_channel": "explicit.market.ticker",
            "market_data_bar_channel": "explicit.market.bar",
        }
    )

    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        resolved = client.app.state.strategy_settings
        assert resolved.orders_service_base_url == "http://explicit-orders"
        assert resolved.orders_channel_prefix == "explicit.orders."
        assert resolved.orders_status_channel == "explicit.orders.status"
        assert resolved.orders_fill_channel == "explicit.orders.fill"
        assert resolved.market_data_rest_base_url == "http://explicit-market"
        assert resolved.market_data_channel_prefix == "explicit.market."
        assert resolved.market_data_dom_channel == "explicit.market.dom"
        assert resolved.market_data_ticker_channel == "explicit.market.ticker"
        assert resolved.market_data_bar_channel == "explicit.market.bar"

        bridge = client.app.state.orders_event_bridge
        assert bridge is not None
        assert bridge._channel_prefix == "explicit.orders."  # type: ignore[attr-defined]
        assert bridge._status_channel == "explicit.orders.status"  # type: ignore[attr-defined]
        assert bridge._fill_channel == "explicit.orders.fill"  # type: ignore[attr-defined]


def test_strategy_application_uses_default_orders_channels_when_unset(
    monkeypatch, strategy_settings_factory
) -> None:
    stub_redis = _configure_stub_redis(monkeypatch)
    _install_resolver_stub(monkeypatch, {})

    settings = strategy_settings_factory(
        {
            "publish_status_events": False,
            "publish_metric_events": False,
            "service_discovery_enabled": False,
            "service_registry_enabled": False,
            "orders_status_channel": None,
            "orders_fill_channel": None,
        }
    )

    manager = RedisClientManager(
        RedisSettings(), client_factory=lambda _: stub_redis
    )
    resources = StrategyServiceResources(redis_manager=manager)
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        resolved = client.app.state.strategy_settings
        assert resolved.orders_status_channel == "orders.status"
        assert resolved.orders_fill_channel == "orders.fill"

        bridge = client.app.state.orders_event_bridge
        assert bridge is not None
        assert bridge._status_channel == "orders.status"  # type: ignore[attr-defined]
        assert bridge._fill_channel == "orders.fill"  # type: ignore[attr-defined]
