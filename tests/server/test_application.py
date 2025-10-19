from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

import pytest

import asyncio

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from server import AppResources, AppSettings, create_app, load_app_settings
from server.application import _sync_discovered_managed_services
from server.discovery import ServiceDiscovery, ServiceInstance
from server.services import ServiceRegistry, ServiceStatus
from server.security import AuthenticatedUser, get_current_user
from server.orders import OrderListResponse


class DummyRedisManager:
    def __init__(self) -> None:
        self.initialized = False
        self.closed = False

    async def init_pool(self) -> str:
        self.initialized = True
        return "redis"

    async def close(self) -> None:
        self.closed = True


class DummyEngine:
    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class DummyQueue:
    def __init__(self) -> None:
        self.requeue_called = False

    async def requeue_inflight(self) -> None:
        self.requeue_called = True


class InMemoryServiceDiscovery(ServiceDiscovery):
    def __init__(self) -> None:
        self.instances: dict[str, ServiceInstance] = {}
        self.requested: list[str] = []

    async def get_service(self, name: str) -> ServiceInstance | None:
        self.requested.append(name)
        return self.instances.get(name)


class RegistryDrivenHealthChecker:
    def __init__(self) -> None:
        self.registry_provider: Callable[[], ServiceRegistry] | None = None
        self.calls: int = 0

    async def check_all(self) -> list[ServiceStatus]:
        if self.registry_provider is None:
            raise RuntimeError("registry provider not configured")
        registry = self.registry_provider()
        now = datetime.now(timezone.utc)
        statuses = [
            ServiceStatus(
                service=service,
                status="online",
                healthy=True,
                last_checked=now,
                latency_ms=0.0,
                error=None,
                status_code=200,
            )
            for service in registry.list()
        ]
        self.calls += 1
        return statuses


def test_load_app_settings_from_env() -> None:
    env = {
        "APP_NAME": "Custom Backend",
        "APP_VERSION": "9.9.9",
        "APP_DEBUG": "true",
        "APP_DOCS_URL": "/documentation",
        "APP_REDOC_URL": "",
        "APP_OPENAPI_URL": "/spec.json",
        "APP_CORS_ENABLED": "false",
        "APP_CORS_ALLOW_ORIGINS": "https://a.com,https://b.com",
        "APP_CORS_ALLOW_METHODS": "GET,POST",
        "APP_CORS_ALLOW_HEADERS": "Authorization,Content-Type",
        "APP_CORS_ALLOW_CREDENTIALS": "no",
    }

    settings = load_app_settings(env)

    assert settings.app_name == "Custom Backend"
    assert settings.version == "9.9.9"
    assert settings.debug is True
    assert settings.docs_url == "/documentation"
    assert settings.redoc_url == "/documentation"
    assert settings.openapi_url == "/spec.json"
    assert settings.cors_enabled is False
    assert settings.cors_allow_origins == ("https://a.com", "https://b.com")
    assert settings.cors_allow_methods == ("GET", "POST")
    assert settings.cors_allow_headers == ("Authorization", "Content-Type")
    assert settings.cors_allow_credentials is False


def test_load_app_settings_missing_discovery_does_not_use_env() -> None:
    env = {
        "ACCOUNT_SERVICE_URL": "http://account-env",
        "ORDERS_SERVICE_URL": "http://orders-env",
    }
    discovered_services = {"account": None, "orders": None}

    settings = load_app_settings(env, discovered_services=discovered_services)

    assert settings.account_service_url is None
    assert settings.orders_service_url is None


def test_create_app_initializes_resources() -> None:
    redis_manager = DummyRedisManager()
    engine = DummyEngine()
    queue = DummyQueue()
    resources = AppResources(
        redis_manager=redis_manager,
        database_factory=lambda: engine,
        queues={"default": queue},
    )
    settings = AppSettings(
        app_name="Test Backend",
        version="1.2.3",
        service_discovery_enabled=False,
    )

    app = asyncio.run(create_app(settings=settings, resources=resources))

    assert app.title == "Test Backend"
    assert app.version == "1.2.3"

    with TestClient(app) as client:
        health_response = client.get("/healthz")

    assert health_response.status_code == 200
    assert redis_manager.initialized is True
    assert redis_manager.closed is True
    assert engine.disposed is True
    assert queue.requeue_called is True

    payload = health_response.json()
    assert payload["status"] == "ok"
    dependencies = payload["dependencies"]
    assert dependencies["redis"] is True
    assert dependencies["database"] is True
    assert dependencies["queues"] is True
    assert isinstance(payload["timestamp"], str)


def test_create_app_auto_configures_redis_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVER_AUTO_CONFIGURE_REDIS", "1")
    monkeypatch.setenv(
        "REDIS_URL",
        "rediss://user:secret@redis.internal:6385/4?ssl=false&decode_responses=1&"
        "socket_timeout=1.5&health_check_interval=7.5",
    )

    app = asyncio.run(
        create_app(
            settings=AppSettings(service_discovery_enabled=False),
            resources=AppResources(),
        )
    )

    resources = app.state.resources
    manager = resources.redis_manager
    assert manager is not None

    settings = getattr(manager, "_settings", None)
    assert settings is not None
    assert settings.host == "redis.internal"
    assert settings.port == 6385
    assert settings.db == 4
    assert settings.password == "secret"
    assert settings.use_ssl is False  # overridden via query parameters
    assert settings.decode_responses is True
    assert settings.socket_timeout == 1.5
    assert settings.health_check_interval == 7.5
    assert settings.extra_options.get("username") == "user"


def test_redis_url_without_password_does_not_set_username(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVER_AUTO_CONFIGURE_REDIS", "1")
    monkeypatch.setenv("REDIS_URL", "redis://example-user@redis.host:6379/0")

    app = asyncio.run(
        create_app(
            settings=AppSettings(service_discovery_enabled=False),
            resources=AppResources(),
        )
    )

    manager = app.state.resources.redis_manager
    assert manager is not None

    settings = getattr(manager, "_settings", None)
    assert settings is not None
    assert settings.password is None
    assert "username" not in settings.extra_options


def test_discovered_service_registered_without_managed_services() -> None:
    discovery = InMemoryServiceDiscovery()
    discovery.instances["orders"] = ServiceInstance(
        name="orders",
        url="http://orders.local",
    )
    health_checker = RegistryDrivenHealthChecker()
    resources = AppResources(
        service_discovery=discovery,
        service_health_checker=health_checker,
    )
    settings = AppSettings(
        service_discovery_enabled=True,
        managed_services=(),
        service_status_refresh_interval=1.0,
    )

    app = asyncio.run(create_app(settings=settings, resources=resources))
    health_checker.registry_provider = lambda: app.state.service_registry

    assert any(
        service.name == "orders"
        for service in app.state.service_registry.list()
    ), "discovered service should be registered immediately"

    with TestClient(app) as client:
        response = client.get("/services")
        assert response.status_code == 200
        payload = response.json()
        service_names = {item["name"] for item in payload["services"]}
        assert "orders" in service_names


def test_service_registry_refreshes_after_discovery_update() -> None:
    discovery = InMemoryServiceDiscovery()
    health_checker = RegistryDrivenHealthChecker()
    resources = AppResources(
        service_discovery=discovery,
        service_health_checker=health_checker,
    )
    settings = AppSettings(
        service_discovery_enabled=True,
        managed_services=(),
        service_status_refresh_interval=1.0,
    )

    app = asyncio.run(create_app(settings=settings, resources=resources))
    health_checker.registry_provider = lambda: app.state.service_registry

    with TestClient(app) as client:
        initial = client.get("/services")
        assert initial.status_code == 200
        assert initial.json()["services"] == []

        discovery.instances["strategy"] = ServiceInstance(
            name="strategy",
            url="http://strategy.local",
        )
        merged, discovered_map = asyncio.run(
            _sync_discovered_managed_services(
                settings=app.state.settings,
                service_discovery=discovery,
                discovery_snapshot=app.state.service_discovery_snapshot,
                registry=app.state.service_registry,
            )
        )
        if discovered_map:
            resources.discovered_services.update(discovered_map)
        if merged != app.state.settings.managed_services:
            app.state.settings = replace(app.state.settings, managed_services=merged)
        if merged:
            app.state.service_registry.register_from_config(merged)

        cache = app.state.service_status_cache
        cache["status"] = "cold"
        cache["services"] = []

        response = client.get("/services")
        assert response.status_code == 200
        payload = response.json()
        names = {item["name"] for item in payload["services"]}
        assert "strategy" in names


def test_create_app_configures_logging_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("LOG_MODULE_NAME", "gateway")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("LOG_ROTATION", "H")
    monkeypatch.setenv("LOG_RETENTION_DAYS", "3")
    monkeypatch.setenv("LOG_STREAM", "1")
    monkeypatch.setenv("LOG_JSON", "0")
    monkeypatch.setenv("LOG_FORMAT", "%(levelname)s:%(message)s")
    monkeypatch.setenv("LOG_DATEFMT", "%Y-%m-%d %H:%M:%S")

    settings = AppSettings(app_name="Gateway Backend")
    app = asyncio.run(create_app(settings=settings))

    resources = app.state.resources
    assert resources.logging_config is not None

    config = resources.logging_config
    assert config.module_name == "gateway"
    assert Path(config.log_dir) == tmp_path / "gateway"
    assert config.level == "debug"
    assert config.rotation == "H"
    assert config.retention_days == 3
    assert config.json_format is False
    assert config.stream is True
    assert config.formatter_kwargs == {
        "fmt": "%(levelname)s:%(message)s",
        "datefmt": "%Y-%m-%d %H:%M:%S",
    }


def test_cors_headers_with_credentials_and_wildcard_origin() -> None:
    settings = AppSettings(
        cors_enabled=True,
        cors_allow_origins=("*",),
        cors_allow_credentials=True,
    )
    app = asyncio.run(create_app(settings=settings, resources=AppResources()))

    with TestClient(app) as client:
        response = client.options(
            "/login",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.status_code == 200
    assert (
        response.headers.get("access-control-allow-origin")
        == "http://localhost:5173"
    )
    assert response.headers.get("access-control-allow-credentials") == "true"


def test_docs_ui_includes_enhancements() -> None:
    settings = AppSettings(app_name="Docs Test")
    app = asyncio.run(create_app(settings=settings, resources=AppResources()))

    docs_path = settings.docs_url or "/docs"

    with TestClient(app) as client:
        response = client.get(docs_path)

    assert response.status_code == 200
    assert "cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js" in response.text
    assert 'data-testid="docs-auth-header-input"' in response.text
    assert 'data-testid="docs-auth-token-input"' in response.text
    assert 'data-testid="docs-redoc-container"' in response.text


def test_cors_headers_present_on_failed_login_with_wildcard_origin() -> None:
    settings = AppSettings(
        cors_enabled=True,
        cors_allow_origins=("*",),
        cors_allow_credentials=True,
    )
    app = asyncio.run(create_app(settings=settings, resources=AppResources()))

    with TestClient(app) as client:
        response = client.post(
            "/login",
            headers={"Origin": "http://localhost:5173"},
            json={"username": "bad", "password": "guess"},
        )

    assert response.status_code == 401
    assert (
        response.headers.get("access-control-allow-origin")
        == "http://localhost:5173"
    )
    assert response.headers.get("access-control-allow-credentials") == "true"


def test_cors_headers_present_on_successful_get_with_wildcard_origin() -> None:
    settings = AppSettings(
        cors_enabled=True,
        cors_allow_origins=("*",),
        cors_allow_credentials=True,
    )
    app = asyncio.run(create_app(settings=settings, resources=AppResources()))

    with TestClient(app) as client:
        response = client.get(
            "/healthz",
            headers={"Origin": "http://localhost:5173"},
        )

    assert response.status_code == 200
    assert (
        response.headers.get("access-control-allow-origin")
        == "http://localhost:5173"
    )
    assert response.headers.get("access-control-allow-credentials") == "true"


def test_preflight_without_requested_method_header_returns_success() -> None:
    settings = AppSettings(
        cors_enabled=True,
        cors_allow_origins=("http://localhost:5173",),
        cors_allow_methods=("post",),
        cors_allow_headers=("Content-Type",),
        cors_allow_credentials=True,
    )
    app = asyncio.run(create_app(settings=settings, resources=AppResources()))

    with TestClient(app) as client:
        response = client.options(
            "/login",
            headers={"Origin": "http://localhost:5173"},
        )

    assert response.status_code == 200
    assert (
        response.headers.get("access-control-allow-origin")
        == "http://localhost:5173"
    )
    assert response.headers.get("access-control-allow-credentials") == "true"
    assert response.headers.get("access-control-allow-methods") == "OPTIONS, POST"
    assert response.headers.get("access-control-allow-headers") == "content-type"


@pytest.mark.anyio
async def test_create_app_in_running_loop_uses_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    discovery = InMemoryServiceDiscovery()
    service_urls = {
        "account": "http://account.local",
        "orders": "http://orders.local",
        "market-data": "http://market.local",
        "risk": "http://risk.local",
        "strategy": "http://strategy.local",
        "optimizer": "http://optimizer.local",
    }
    for name, url in service_urls.items():
        discovery.instances[name] = ServiceInstance(name=name, url=url)

    class _StubBaseClient:
        def __init__(self, base_url: str, *, timeout: float = 5.0, **_: object) -> None:
            self.base_url = base_url
            self.timeout = timeout

        async def aclose(self) -> None:  # pragma: no cover - stub helper
            return

    class _StubAccountServiceClient(_StubBaseClient):
        async def fetch_positions(self) -> list[object]:  # pragma: no cover - stub helper
            return []

    class _StubOrderServiceClient(_StubBaseClient):
        def __init__(self, base_url: str, *, timeout: float = 5.0, **kwargs: object) -> None:
            super().__init__(base_url, timeout=timeout, **kwargs)
            self.requests: list[dict[str, object]] = []

        async def list_orders(self, params: dict[str, object]) -> OrderListResponse:
            self.requests.append(params)
            return OrderListResponse(
                items=[],
                total=0,
                page=1,
                page_size=50,
                has_next=False,
            )

    class _StubMarketDataServiceClient(_StubBaseClient):
        async def list_subscriptions(self) -> list[object]:  # pragma: no cover - stub helper
            return []

    class _StubRiskServiceClient(_StubBaseClient):
        pass

    class _StubStrategyServiceClient(_StubBaseClient):
        pass

    class _StubOptimizerServiceClient(_StubBaseClient):
        pass

    monkeypatch.setattr("server.application.AccountServiceClient", _StubAccountServiceClient)
    monkeypatch.setattr(
        "server.routes.account.AccountServiceClient",
        _StubAccountServiceClient,
        raising=False,
    )
    monkeypatch.setattr("server.application.OrderServiceClient", _StubOrderServiceClient)
    monkeypatch.setattr(
        "server.routes.orders.OrderServiceClient",
        _StubOrderServiceClient,
        raising=False,
    )
    monkeypatch.setattr(
        "server.application.MarketDataServiceClient",
        _StubMarketDataServiceClient,
    )
    monkeypatch.setattr("server.application.RiskServiceClient", _StubRiskServiceClient)
    monkeypatch.setattr(
        "server.application.StrategyServiceClient",
        _StubStrategyServiceClient,
    )
    monkeypatch.setattr(
        "server.application.OptimizerServiceClient",
        _StubOptimizerServiceClient,
    )

    resources = AppResources(service_discovery=discovery)
    settings = AppSettings(service_discovery_enabled=True, jwt_secret="secret")

    app = await create_app(settings=settings, resources=resources)

    assert isinstance(app.state.orders_client, _StubOrderServiceClient)
    assert isinstance(app.state.account_client, _StubAccountServiceClient)
    assert isinstance(app.state.market_data_client, _StubMarketDataServiceClient)
    assert isinstance(app.state.risk_client, _StubRiskServiceClient)
    assert isinstance(app.state.strategy_client, _StubStrategyServiceClient)
    assert isinstance(app.state.optimizer_client, _StubOptimizerServiceClient)
    assert app.state.settings.orders_service_url == service_urls["orders"]
    assert app.state.settings.account_service_url == service_urls["account"]

    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        username="tester",
        roles=("trader",),
        issued_at=datetime.now(timezone.utc),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )

    with TestClient(app) as client:
        response = client.get("/orders")

    app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["items"] == []
