"""FastAPI application factory for the local Screeners service."""

from __future__ import annotations

import logging
import os
import hmac
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
)
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware

from .repository import ScreenersRepository
from .broker_runner_client import ScreenersBrokerRunnerClient
from .catalog_sync import CatalogCoordinator
from .preview import PreviewCoordinator
from .runtime_coordinator import RuntimeCoordinator
from .actions import ScreenerActionCoordinator
from .routes import router
from .service import ScreenersService
from .settings import ScreenersSettings, load_screeners_settings


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class ScreenersResources:
    repository: ScreenersRepository | None = None
    redis_manager: RedisClientManager | None = None
    redis_client: Any | None = None
    broker_runner_client: ScreenersBrokerRunnerClient | None = None
    database_factory: Callable[[], AsyncEngine] | None = None
    broker_runner_resolver: ServiceConfigResolver | None = None
    market_data_resolver: ServiceConfigResolver | None = None
    strategy_spec_resolver: ServiceConfigResolver | None = None
    runtime_coordinator: RuntimeCoordinator | None = None
    action_coordinator: ScreenerActionCoordinator | None = None
    logging_config: LoggingConfig | None = None


def _redis_settings(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("Redis URL must use redis:// or rediss:// and include a host")
    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.username:
        settings.extra_options["username"] = parsed.username
    if parsed.path.strip("/"):
        settings.db = int(parsed.path.strip("/"))
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    typed_float_options = {
        "socket_timeout",
        "socket_connect_timeout",
        "health_check_interval",
    }
    typed_int_options = {"max_connections"}
    for key, values in query.items():
        value = values[-1] if values else ""
        if key in typed_float_options:
            value = float(value)
        elif key in typed_int_options:
            value = int(value)
        settings.extra_options[key] = value
    return settings


def _database_factory(env: dict[str, str]) -> Callable[[], AsyncEngine] | None:
    if "MARIADB_URL" not in env:
        return None
    settings = DatabaseSettings.from_env(env=env)
    return lambda: create_async_engine(settings)


def _registration_metadata(settings: ScreenersSettings) -> dict[str, Any]:
    config = ServiceConfigMetadata(
        redis=ServiceRedisConfig(
            channels={"runtime_summaries": "screeners:runtime:summaries"},
            channel_patterns={
                "runtime_events": "screeners:runtime:*:events",
                "preview_events": "screeners:preview:*:events",
            },
        ),
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        )
    )
    extra: dict[str, Any] = {
        "service_kind": "local-screener",
        "definition_schema": "screener.definition.v1",
        "trace_retention_days": settings.retention_days,
    }
    if settings.service_registry_restart_mode:
        extra["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        extra["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        extra["docker_host"] = settings.service_registry_docker_host
    return build_service_metadata(
        version=settings.version,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        config=config,
        extra_metadata=extra,
    )


def create_app(
    settings: ScreenersSettings | None = None,
    resources: ScreenersResources | None = None,
) -> FastAPI:
    env = dict(os.environ)
    settings = settings or load_screeners_settings(env)
    supplied_resources = resources
    resources = resources or ScreenersResources()
    if supplied_resources is None:
        resources.logging_config = build_logging_config(
            module_name="screeners_service",
            app_name=settings.app_name,
            fallback_module_name="screeners_service",
        )
    if resources.redis_manager is None and settings.redis_url:
        try:
            resources.redis_manager = RedisClientManager(_redis_settings(settings.redis_url))
        except Exception:
            LOGGER.exception("Screeners Redis configuration is invalid")
    if resources.database_factory is None:
        try:
            resources.database_factory = _database_factory(env)
        except Exception:
            LOGGER.exception("Screeners database configuration is invalid")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if resources.logging_config is not None:
            app.state.logger = setup_logging(resources.logging_config)
            LOGGER.disabled = False

        redis_client = resources.redis_client
        if redis_client is None and resources.redis_manager is not None:
            try:
                await resources.redis_manager.init_pool()
                redis_client = await resources.redis_manager.get_client()
            except Exception:
                LOGGER.exception("Screeners Redis dependency initialization failed")

        database_engine: AsyncEngine | None = None
        repository = resources.repository
        if repository is None and resources.database_factory is not None:
            try:
                database_engine = resources.database_factory()
                repository = ScreenersRepository(database_engine.session_factory())
            except Exception:
                LOGGER.exception("Screeners database dependency initialization failed")

        discovery = (
            RedisServiceDiscovery(
                resources.redis_manager,
                registry_key=settings.service_registry_key,
            )
            if settings.service_discovery_enabled and resources.redis_manager is not None
            else None
        )
        broker_resolver = resources.broker_runner_resolver or ServiceConfigResolver(
            settings.broker_runner_service_name,
            discovery=discovery,
            explicit_base_url=settings.broker_runner_service_url,
            metadata_keys=("broker_runner_base_url", "rest_base_url", "api_url", "url"),
        )
        market_data_resolver = resources.market_data_resolver or ServiceConfigResolver(
            settings.market_data_service_name,
            discovery=discovery,
            explicit_base_url=settings.market_data_service_url,
            metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
        )
        strategy_resolver = resources.strategy_spec_resolver or ServiceConfigResolver(
            settings.strategy_spec_service_name,
            discovery=discovery,
            explicit_base_url=settings.strategy_spec_service_url,
            metadata_keys=("strategy_spec_base_url", "rest_base_url", "api_url", "url"),
        )
        broker_runner_client = resources.broker_runner_client
        market_data_client: MarketDataServiceClient | None = None
        if broker_runner_client is None:
            market_endpoint = market_data_resolver.endpoint
            market_data_client = MarketDataServiceClient(
                settings.market_data_service_url or "",
                timeout=settings.dependency_timeout_seconds,
                base_url_resolver=(
                    market_endpoint.resolve if market_endpoint is not None else None
                ),
            )
            broker_runner_client = ScreenersBrokerRunnerClient(
                BrokerRunnerClient(
                    broker_resolver,
                    redis_manager=resources.redis_manager,
                    timeout=settings.dependency_timeout_seconds,
                ),
                market_data_client=market_data_client,
            )
        catalog_coordinator = (
            CatalogCoordinator(
                settings=settings,
                repository=repository,
                redis=redis_client,
                broker_runner=broker_runner_client,
            )
            if repository is not None and redis_client is not None
            else None
        )
        preview_coordinator = (
            PreviewCoordinator(
                repository=repository,
                broker_runner=broker_runner_client,
                redis=redis_client,
                stage_timeout_seconds=settings.preview_stage_timeout_seconds,
                field_timeout_seconds=settings.preview_field_timeout_seconds,
                symbol_concurrency=settings.preview_symbol_concurrency,
            )
            if repository is not None and broker_runner_client is not None
            else None
        )
        runtime_coordinator = resources.runtime_coordinator
        action_coordinator = resources.action_coordinator
        if (
            action_coordinator is None
            and repository is not None
            and callable(getattr(repository, "ensure_screener_action", None))
            and callable(getattr(repository, "recoverable_screener_actions", None))
        ):
            action_coordinator = ScreenerActionCoordinator(
                repository=repository,
                pubsub=(
                    PubSubChannel(resources.redis_manager)
                    if resources.redis_manager is not None
                    else None
                ),
                strategy_spec_resolver=strategy_resolver,
                request_timeout_seconds=settings.dependency_timeout_seconds,
            )
            await action_coordinator.start()
        if (
            runtime_coordinator is None
            and repository is not None
            and broker_runner_client is not None
        ):
            runtime_coordinator = RuntimeCoordinator(
                settings=settings,
                repository=repository,
                broker_runner=broker_runner_client,
                redis=redis_client,
                action_coordinator=action_coordinator,
            )
        elif runtime_coordinator is not None:
            runtime_coordinator.action_coordinator = action_coordinator
        runtime_signals = None
        if resources.redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            runtime_signals = ChangeSignals(resources.redis_manager)
            if isinstance(runtime_coordinator, RuntimeCoordinator):
                runtime_coordinator.start_source_events(runtime_signals)
            if isinstance(broker_runner_client, ScreenersBrokerRunnerClient):
                broker_runner_client.history_signals = runtime_signals
        if preview_coordinator is not None:
            try:
                await preview_coordinator.recover()
            except (AttributeError, NotImplementedError):
                # Lightweight repositories used by contract tests need not
                # implement process-recovery bookkeeping.
                LOGGER.debug("Preview recovery is unavailable for this repository")
        service = ScreenersService(
            settings=settings,
            repository=repository,
            redis_client=redis_client,
            broker_runner_resolver=broker_resolver,
            strategy_spec_resolver=strategy_resolver,
            broker_runner_client=broker_runner_client,
            catalog_coordinator=catalog_coordinator,
            preview_coordinator=preview_coordinator,
            runtime_coordinator=runtime_coordinator,
            action_coordinator=action_coordinator,
        )
        if runtime_coordinator is not None:
            try:
                recovery = await service.recover_runtimes()
                LOGGER.info("Screener runtime recovery completed", extra=recovery)
            except (AttributeError, NotImplementedError):
                LOGGER.debug("Runtime recovery is unavailable for this repository")
            except Exception:
                LOGGER.exception("Screener runtime recovery failed")
        registrar: ServiceRegistrar | None = None
        if settings.service_registry_enabled and resources.redis_manager is not None:
            registrar = ServiceRegistrar(
                resources.redis_manager,
                ServiceRegistrationConfig(
                    name=settings.service_registry_name,
                    registry_key=settings.service_registry_key,
                    url=settings.service_registry_url,
                    scheme=settings.service_registry_scheme,
                    host=settings.service_registry_host,
                    port=settings.service_registry_port,
                    metadata=_registration_metadata(settings),
                    heartbeat_interval=settings.service_registry_heartbeat,
                ),
                retry_attempts=settings.service_registry_registration_attempts,
            )
            try:
                await registrar.start()
                service.registry_ready = True
            except Exception:
                LOGGER.exception("Screeners service registration failed")

        app.state.screeners_service = service
        app.state.screeners_repository = repository
        app.state.redis_manager = resources.redis_manager
        app.state.database_engine = database_engine
        app.state.broker_runner_resolver = broker_resolver
        app.state.market_data_resolver = market_data_resolver
        app.state.screeners_broker_runner_client = broker_runner_client
        app.state.screeners_runtime_coordinator = runtime_coordinator
        app.state.screeners_action_coordinator = action_coordinator
        app.state.strategy_spec_resolver = strategy_resolver
        app.state.service_registrar = registrar
        service_logger = getattr(app.state, "logger", LOGGER)
        service_logger.info(
            "Screeners service lifecycle initialized",
            extra={
                "service": settings.service_registry_name,
                "port": settings.port,
                "retention_days": settings.retention_days,
                "registry_ready": service.registry_ready,
            },
        )
        service.start_background_tasks()
        try:
            yield
        finally:
            await service.stop()
            if runtime_signals is not None:
                await runtime_signals.close()
            if market_data_client is not None:
                await market_data_client.aclose()
            if registrar is not None:
                try:
                    await registrar.stop()
                except Exception:
                    LOGGER.exception("Screeners service unregister failed")
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                await database_engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )
    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)

    @app.middleware("http")
    async def require_gateway_for_screeners(request: Request, call_next):
        if not (
            settings.admin_preview_enabled
            and request.url.path.startswith("/screeners")
        ):
            return await call_next(request)
        expected = settings.gateway_shared_secret or ""
        if not expected:
            return JSONResponse(
                status_code=503,
                content={"detail": {"code": "screeners_gateway_secret_missing"}},
            )
        supplied = request.headers.get("X-Screeners-Gateway-Secret", "")
        if not hmac.compare_digest(supplied, expected):
            return JSONResponse(
                status_code=403,
                content={"detail": {"code": "screeners_gateway_required"}},
            )
        return await call_next(request)

    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    app.include_router(router)
    return app


__all__ = ["ScreenersResources", "create_app"]
