from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from collections.abc import Mapping

import httpx
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from server import AppResources, AppSettings, create_app, load_app_settings
from server.application import _sync_discovered_managed_services
from server.discovery import ServiceDiscovery, ServiceInstance
from server.security import AuthenticatedUser, get_current_user
from server.services import ServiceRegistry, ServiceStatus
from server.ai_model_ops import JobAcceptedResponse
from server.market_data import MarketDataServiceClient
from server.news import NewsQueryResponse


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


class DummyMarketDataClient:
    async def aclose(self) -> None:  # pragma: no cover - simple stub
        return None


class DummyServiceStatus:
    def __init__(self, payload: Mapping[str, object]) -> None:
        self._payload = dict(payload)

    def to_dict(self) -> dict[str, object]:
        return dict(self._payload)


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

    app = create_app(settings=settings, resources=resources)

    assert app.title == "Test Backend"
    assert app.version == "1.2.3"

    with TestClient(app) as client:
        health_response = client.get("/healthz")
        metrics_response = client.get("/metrics")

    assert health_response.status_code == 200
    assert metrics_response.status_code == 200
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
    assert isinstance(payload["metrics"], dict)

    assert "# HELP backtest_run_latency_seconds" in metrics_response.text


@pytest.mark.asyncio
async def test_market_stream_manager_disabled_with_redis_by_default() -> None:
    redis_manager = DummyRedisManager()
    resources = AppResources(
        redis_manager=redis_manager,
        market_data_client=DummyMarketDataClient(),
    )
    settings = AppSettings(
        service_discovery_enabled=False,
        market_data_service_url=None,
    )

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        assert app.state.market_stream_manager is None
        assert app.state.settings.enable_market_data_polling is False


@pytest.mark.asyncio
async def test_market_stream_manager_respects_explicit_enable_flag() -> None:
    redis_manager = DummyRedisManager()
    resources = AppResources(
        redis_manager=redis_manager,
        market_data_client=DummyMarketDataClient(),
    )
    settings = AppSettings(
        service_discovery_enabled=False,
        enable_market_data_polling=True,
    )

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        assert app.state.market_stream_manager is not None
        assert app.state.settings.enable_market_data_polling is True


@pytest.mark.asyncio
async def test_market_stream_manager_enabled_without_redis() -> None:
    resources = AppResources(
        market_data_client=DummyMarketDataClient(),
    )
    settings = AppSettings(service_discovery_enabled=False)

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        assert app.state.market_stream_manager is not None
        assert app.state.settings.enable_market_data_polling is True


def test_create_app_auto_configures_redis_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SERVER_AUTO_CONFIGURE_REDIS", "1")
    monkeypatch.setenv(
        "REDIS_URL",
        "rediss://user:secret@redis.internal:6385/4?ssl=false&decode_responses=1&"
        "socket_timeout=1.5&health_check_interval=7.5",
    )

    app = create_app(
        settings=AppSettings(service_discovery_enabled=False),
        resources=AppResources(),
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

    app = create_app(
        settings=AppSettings(service_discovery_enabled=False),
        resources=AppResources(),
    )

    manager = app.state.resources.redis_manager
    assert manager is not None

    settings = getattr(manager, "_settings", None)
    assert settings is not None
    assert settings.password is None
    assert "username" not in settings.extra_options


@pytest.mark.asyncio
async def test_create_app_bootstraps_discovery_with_running_loop() -> None:
    discovery = InMemoryServiceDiscovery()
    discovery.instances = {
        name: ServiceInstance(name=name, url=f"http://{name}.svc")
        for name in (
            "account",
            "orders",
            "market-data",
            "risk",
            "strategy",
            "optimizer",
        )
    }

    resources = AppResources(
        service_discovery=discovery,
        queues={"default": DummyQueue()},
    )
    settings = AppSettings(
        service_discovery_enabled=True,
        backfill_queue_name=None,
    )

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        assert app.state.settings.account_service_url == "http://account.svc"
        assert app.state.settings.orders_service_url == "http://orders.svc"
        assert app.state.settings.market_data_service_url == "http://market-data.svc"
        assert app.state.settings.risk_service_url == "http://risk.svc"
        assert app.state.settings.strategy_service_url == "http://strategy.svc"
        assert app.state.settings.optimizer_service_url == "http://optimizer.svc"

        assert app.state.account_client is not None
        assert app.state.orders_client is not None
        assert app.state.market_data_client is not None
        assert app.state.risk_client is not None
        assert app.state.strategy_client is not None
        assert app.state.optimizer_client is not None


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

    app = create_app(settings=settings, resources=resources)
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

    app = create_app(settings=settings, resources=resources)
    health_checker.registry_provider = lambda: app.state.service_registry

    with TestClient(app) as client:
        initial = client.get("/services")
        assert initial.status_code == 200
        assert initial.json()["services"] == []

        discovery.instances["strategy"] = ServiceInstance(
            name="strategy",
            url="http://strategy.local",
        )
        merged, discovered_map = _sync_discovered_managed_services(
            settings=app.state.settings,
            service_discovery=discovery,
            discovery_snapshot=app.state.service_discovery_snapshot,
            registry=app.state.service_registry,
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
    app = create_app(settings=settings)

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
    app = create_app(settings=settings, resources=AppResources())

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
    app = create_app(settings=settings, resources=AppResources())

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
    app = create_app(settings=settings, resources=AppResources())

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
    app = create_app(settings=settings, resources=AppResources())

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
    app = create_app(settings=settings, resources=AppResources())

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


@pytest.mark.asyncio
async def test_manual_service_status_refresh_broadcasts_update() -> None:
    settings = AppSettings(
        service_discovery_enabled=False,
        service_status_refresh_interval=5.0,
    )
    app = create_app(settings=settings, resources=AppResources())

    hub = app.state.websocket_hub
    captured: list[tuple[str, dict[str, object], bool]] = []

    async def fake_broadcast(
        event: str,
        payload: dict[str, object],
        *,
        include_metadata: bool = False,
    ) -> None:
        captured.append((event, payload, include_metadata))

    hub.broadcast = fake_broadcast  # type: ignore[assignment]

    status_payload = {
        "name": "orders",
        "status": "online",
        "healthy": True,
        "last_checked": "2024-01-01T00:00:00+00:00",
        "latency_ms": 12.5,
        "error": None,
        "status_code": 200,
        "health_url": "http://orders/health",
        "restart": {"available": False, "mode": "disabled"},
    }

    service_health_checker = app.state.service_health_checker

    async def fake_check_all() -> list[DummyServiceStatus]:
        return [DummyServiceStatus(status_payload)]

    service_health_checker.check_all = fake_check_all  # type: ignore[assignment]

    result = await app.state.refresh_service_status_cache()

    assert result is True
    assert captured and captured[0][0] == "services.status"
    assert captured[0][2] is False

    broadcast_payload = captured[0][1]
    assert broadcast_payload["services"] == [status_payload]

    cache_payload = broadcast_payload["cache"]
    assert cache_payload["status"] == "ready"
    assert cache_payload["error"] is None
    assert cache_payload["refresh_interval"] == pytest.approx(
        app.state.service_status_refresh_interval
    )
    assert cache_payload["next_refresh_in"] == pytest.approx(
        app.state.service_status_refresh_interval
    )
    datetime.fromisoformat(cache_payload["last_updated"])

    assert app.state.service_status_cache["services"] == [status_payload]
    assert app.state.service_status_cache["status"] == "ready"
    assert app.state.service_status_cache["error"] is None


@pytest.mark.asyncio
async def test_manual_service_status_refresh_broadcasts_error() -> None:
    settings = AppSettings(
        service_discovery_enabled=False,
        service_status_refresh_interval=3.5,
    )
    app = create_app(settings=settings, resources=AppResources())

    hub = app.state.websocket_hub
    captured: list[tuple[str, dict[str, object], bool]] = []

    async def fake_broadcast(
        event: str,
        payload: dict[str, object],
        *,
        include_metadata: bool = False,
    ) -> None:
        captured.append((event, payload, include_metadata))

    hub.broadcast = fake_broadcast  # type: ignore[assignment]

    error_message = "health check failure"
    service_health_checker = app.state.service_health_checker

    async def failing_check_all() -> list[DummyServiceStatus]:
        raise RuntimeError(error_message)

    service_health_checker.check_all = failing_check_all  # type: ignore[assignment]

    result = await app.state.refresh_service_status_cache()

    assert result is False
    assert captured and captured[0][0] == "services.status"

    broadcast_payload = captured[0][1]
    assert broadcast_payload["services"] == []

    cache_payload = broadcast_payload["cache"]
    assert cache_payload["status"] == "error"
    assert cache_payload["error"] == error_message
    assert cache_payload["refresh_interval"] == pytest.approx(
        app.state.service_status_refresh_interval
    )
    assert cache_payload["next_refresh_in"] == pytest.approx(
        app.state.service_status_refresh_interval
    )
    datetime.fromisoformat(cache_payload["last_updated"])

    assert app.state.service_status_cache["services"] == []
    assert app.state.service_status_cache["status"] == "error"
    assert app.state.service_status_cache["error"] == error_message


@pytest.mark.asyncio
async def test_ai_model_ops_client_refreshes_when_discovery_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubModelOpsServiceClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float,
            transport: object | None = None,
        ) -> None:
            self.base_url = base_url.rstrip("/")
            self._timeout = timeout
            self._transport = transport
            self.closed = False
            self.calls: list[str] = []

        async def aclose(self) -> None:
            self.closed = True

        async def submit_training_job(self, payload: object) -> JobAcceptedResponse:
            self.calls.append(self.base_url)
            return JobAcceptedResponse(job_id="job-123", status="accepted")

    monkeypatch.setattr(
        "server.application.ModelOpsServiceClient",
        StubModelOpsServiceClient,
    )

    discovery = InMemoryServiceDiscovery()
    discovery.instances["ai-model-ops"] = ServiceInstance(
        name="ai-model-ops",
        url="http://ai-model-ops.initial",
    )
    resources = AppResources(service_discovery=discovery)
    settings = AppSettings(service_discovery_enabled=True)

    app = create_app(settings=settings, resources=resources)

    async def override_user() -> AuthenticatedUser:
        now = datetime.now(timezone.utc)
        return AuthenticatedUser(
            username="tester",
            roles=(),
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )

    app.dependency_overrides[get_current_user] = override_user

    async with app.router.lifespan_context(app):
        initial_client = app.state.ai_model_ops_client
        assert isinstance(initial_client, StubModelOpsServiceClient)
        initial_url = initial_client.base_url
        assert initial_client.closed is False

        discovery.instances["ai-model-ops"] = ServiceInstance(
            name="ai-model-ops",
            url="http://ai-model-ops.updated",
        )
        updated_settings = replace(
            app.state.settings,
            ai_model_ops_service_url="http://ai-model-ops.updated",
        )
        app.state.settings = updated_settings
        app.state.ensure_runtime_dependencies()
        await asyncio.sleep(0)

        new_client = app.state.ai_model_ops_client
        assert isinstance(new_client, StubModelOpsServiceClient)
        assert new_client is not initial_client
        assert resources.ai_model_ops_client is new_client
        assert new_client.base_url == "http://ai-model-ops.updated"
        assert app.state.ai_model_ops_client_url == "http://ai-model-ops.updated"
        assert initial_client.closed is True
        assert new_client.base_url != initial_url

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post(
                "/ai-model-ops/train_jobs",
                json={
                    "symbol": "AAPL",
                    "timeframe": "1h",
                    "start_at": "2024-01-01T00:00:00Z",
                    "end_at": "2024-01-01T12:00:00Z",
                    "features": ["rsi"],
                    "fusion": {"enable_news_features": False},
                },
            )

        assert response.status_code == 202
        assert new_client.calls == ["http://ai-model-ops.updated"]

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_refresh_service_cache_rebuilds_news_client_after_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubNewsServiceClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float,
            transport: object | None = None,
        ) -> None:
            self.base_url = base_url.rstrip("/")
            self._timeout = timeout
            self._transport = transport
            self.closed = False
            self.calls: list[str] = []

        async def aclose(self) -> None:
            self.closed = True

        async def list_news(self, params: object) -> NewsQueryResponse:
            self.calls.append(self.base_url)
            return NewsQueryResponse(items=[], total=0)

    monkeypatch.setattr(
        "server.application.NewsServiceClient",
        StubNewsServiceClient,
    )

    discovery = InMemoryServiceDiscovery()
    resources = AppResources(service_discovery=discovery)
    settings = AppSettings(service_discovery_enabled=True)

    app = create_app(settings=settings, resources=resources)

    async def override_user() -> AuthenticatedUser:
        now = datetime.now(timezone.utc)
        return AuthenticatedUser(
            username="tester",
            roles=(),
            issued_at=now,
            expires_at=now + timedelta(minutes=5),
        )

    app.dependency_overrides[get_current_user] = override_user

    async with app.router.lifespan_context(app):
        current_resources = app.state.resources
        app.state.settings = replace(app.state.settings, news_service_url=None)
        app.state.news_service_client = None
        current_resources.news_service_client = None
        app.state.ensure_runtime_dependencies()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/news-service/news")

        assert response.status_code == 503

        discovery.instances["news-service"] = ServiceInstance(
            name="news-service",
            url="http://news.internal",
        )

        await app.state.refresh_service_status_cache()
        await asyncio.sleep(0)

        new_client = app.state.news_service_client
        assert isinstance(new_client, StubNewsServiceClient)
        assert new_client.base_url == "http://news.internal"
        assert app.state.settings.news_service_url == "http://news.internal"

        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/news-service/news")

        assert response.status_code == 200
        assert response.json() == {"items": [], "total": 0}
        assert new_client.calls == ["http://news.internal"]

    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_market_data_client_updates_base_url_when_settings_change() -> None:
    requests: list[httpx.URL] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if request.url.path == "/market/subscription":
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "subscription_id": "sub-1",
                "symbol": "ES",
                "sec_type": "FUT",
            },
        )

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient(
        "http://initial:8102",
        transport=transport,
    )
    resources = AppResources(market_data_client=client)
    settings = AppSettings(market_data_service_url="http://initial:8102")

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        runtime_client = app.state.market_data_client
        assert runtime_client is client
        assert runtime_client.base_url == "http://initial:8102"

        await runtime_client.list_subscriptions()
        assert requests[0].host == "initial"

        updated_settings = replace(
            app.state.settings,
            market_data_service_url="http://updated:8102",
        )
        app.state.settings = updated_settings
        app.state.ensure_runtime_dependencies()

        assert app.state.market_data_client is runtime_client
        assert runtime_client.base_url == "http://updated:8102"

        await runtime_client.list_subscriptions()
        assert requests[1].host == "updated"

    await client.aclose()
