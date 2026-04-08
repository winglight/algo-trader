"""FastAPI application factory for the News service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.audit import build_audit_reporter_from_env
from src.common.audit_middleware import install_audit_http_middleware
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.database.engine import AsyncEngine, create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.redis_client.manager import RedisClientManager, RedisDependencyError
from src.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from src.redis_client.settings import RedisSettings
from src.common.discovery import RedisServiceDiscovery, ServiceEndpointResolver

from .api import router
from .background.news_fetch_scheduler import NewsFetchScheduler
from .background.news_llm_scheduler import NewsLlmScheduler
from .config import NewsServiceSettings, load_settings
from .dependencies import _create_container
from .market_data import MarketDataClient
from .news_llm import NewsLlmPayloadBuilder
from .trade_signal_repository import NewsTradeSignalRepository

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)

APP_TITLE = "News Sentiment Service"
APP_VERSION = "0.1.0"
APP_DOCS_URL = "/docs"
APP_OPENAPI_URL = "/openapi.json"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSEY = {"0", "false", "no", "off"}


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalised = value.strip().lower()
    if not normalised:
        return None
    if normalised in _TRUTHY:
        return True
    if normalised in _FALSEY:
        return False
    return None


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"}:
        raise ValueError("Redis URL must use redis:// or rediss:// scheme")
    if not parsed.hostname:
        raise ValueError("Redis URL must include a hostname")

    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.username and parsed.password:
        settings.extra_options["username"] = parsed.username
    if parsed.path and parsed.path.strip("/"):
        db_segment = parsed.path.strip("/")
        try:
            settings.db = int(db_segment)
        except ValueError as exc:  # pragma: no cover - configuration error
            raise ValueError("Redis URL database must be an integer") from exc

    settings.use_ssl = parsed.scheme == "rediss"

    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        if not raw_key:
            continue
        value = raw_values[-1] if raw_values else ""
        key = raw_key.strip()
        normalized = key.lower()
        bool_value = _parse_bool(value)
        if normalized in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if normalized == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
            continue
        if normalized == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if normalized == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s",
                    value,
                )
            continue
        if normalized == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s",
                    value,
                )
            continue
        if normalized == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value

    return settings


def _should_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("NEWS_SERVICE_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("NEWS_SERVICE_REDIS_URL") or env.get("REDIS_URL"))


def _should_configure_database(env: Mapping[str, str]) -> bool:
    raw = env.get("NEWS_SERVICE_AUTO_CONFIGURE_DATABASE")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return "MARIADB_URL" in env


def _resolve_database_engine(env: Mapping[str, str]) -> AsyncEngine | None:
    if not _should_configure_database(env):
        return None
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None
    return create_async_engine(settings)


def _resolve_redis_manager(env: Mapping[str, str]) -> RedisClientManager | None:
    if not _should_configure_redis(env):
        return None

    redis_url = env.get("NEWS_SERVICE_REDIS_URL") or env.get("REDIS_URL")
    if not redis_url:
        return None
    try:
        settings = _redis_settings_from_url(redis_url)
    except ValueError as exc:
        LOGGER.warning("Invalid Redis configuration for News service: %s", exc)
        return None

    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0

    return RedisClientManager(settings)


def _build_registration_metadata(settings: NewsServiceSettings) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry.url,
            settings.service_registry.scheme,
            settings.service_registry.host,
            settings.service_registry.port,
            settings.service_registry.remote_ip,
        ),
        remote_ip=settings.service_registry.remote_ip,
    )

    redis_channels = {
        key: value
        for key, value in {
            "signals": settings.publisher.signal_channel,
            "trade_signals": settings.publisher.trade_signal_channel,
            "activation": settings.inference.activation_channel,
        }.items()
        if value
    }
    redis_config = None
    if redis_channels:
        redis_config = ServiceRedisConfig(channels=redis_channels)

    config_metadata = ServiceConfigMetadata(redis=redis_config, rest=rest_config)
    extra: dict[str, str] = {}
    if settings.service_registry.restart_mode:
        extra["restart_mode"] = settings.service_registry.restart_mode
    if settings.service_registry.docker_container:
        extra["docker_container"] = settings.service_registry.docker_container
    if settings.service_registry.docker_host:
        extra["docker_host"] = settings.service_registry.docker_host

    return build_service_metadata(
        version=APP_VERSION,
        docs_url=APP_DOCS_URL,
        openapi_url=APP_OPENAPI_URL,
        config=config_metadata,
        extra_metadata=extra or None,
    )


def create_app(
    *,
    env: Mapping[str, str] | None = None,
    redis_manager: RedisClientManager | None = None,
) -> FastAPI:
    """Create and configure the News FastAPI application."""

    env_map: dict[str, str] = dict(env or {})
    env_map.update(os.environ)
    audit_reporter = build_audit_reporter_from_env(env_map, service="news")

    logging_config = build_logging_config(
        module_name="news_service",
        app_name=APP_TITLE,
        env=env_map,
        fallback_module_name="news_service",
    )

    manager = redis_manager
    manager_created = False
    if manager is None:
        manager = _resolve_redis_manager(env_map)
        manager_created = manager is not None

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        docs_url=APP_DOCS_URL,
        openapi_url=APP_OPENAPI_URL,
    )
    install_audit_http_middleware(app, service="news", reporter=audit_reporter)
    settings = load_settings()
    if settings.cors_enabled:
        allow_origin_regex = None
        allow_origins = [origin for origin in settings.cors_allow_origins if origin != "*"]
        if "*" in settings.cors_allow_origins and settings.cors_allow_credentials:
            allow_origin_regex = ".*"
        elif "*" in settings.cors_allow_origins:
            allow_origins = ["*"]
        if "*" in settings.cors_allow_methods:
            allow_methods = ["*"]
        else:
            allow_methods = sorted(
                {method.upper() for method in settings.cors_allow_methods if method}
                | {"OPTIONS"}
            )
        if "*" in settings.cors_allow_headers:
            allow_headers = ["*"]
        else:
            allow_headers = sorted(
                {header.lower() for header in settings.cors_allow_headers if header}
            )
        cors_kwargs = dict(
            allow_origins=allow_origins,
            allow_methods=allow_methods,
            allow_headers=allow_headers,
            allow_credentials=settings.cors_allow_credentials,
        )
        if allow_origin_regex is not None:
            cors_kwargs["allow_origin_regex"] = allow_origin_regex
        app.add_middleware(CORSMiddleware, **cors_kwargs)

    @app.get("/swagger", include_in_schema=False)
    async def swagger_redirect() -> RedirectResponse:
        return RedirectResponse(url=APP_DOCS_URL)

    @app.get("/healthz", summary="Health check")
    async def health(request: Request) -> dict[str, object]:
        """Return overall News service health information."""

        redis_ready = True
        if getattr(request.app.state, "redis_manager", None) is not None:
            redis_ready = getattr(request.app.state, "redis_client", None) is not None

        dependencies = {"redis": redis_ready}
        status = "ok" if all(dependencies.values()) else "degraded"

        return {
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "dependencies": dependencies,
        }

    app.include_router(router)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        logger_handle = setup_logging(logging_config)
        application.state.logger = logger_handle
        if audit_reporter is not None:
            await audit_reporter.start()
        application.state.audit_reporter = audit_reporter

        application.state.settings = settings

        database_engine = _resolve_database_engine(env_map)
        if database_engine is not None:
            session_factory = create_session_factory(database_engine)
            trade_signal_repository = NewsTradeSignalRepository(session_factory)
            await trade_signal_repository.ensure_schema()
            application.state.trade_signal_repository = trade_signal_repository
            application.state.database_engine = database_engine

        registrar: ServiceRegistrar | None = None
        redis_client = None
        service_discovery = None
        market_data_resolver = None
        market_data_client = None
        scheduler: NewsLlmScheduler | None = None
        fetch_scheduler: NewsFetchScheduler | None = None
        try:
            if manager is not None:
                try:
                    redis_client = await manager.init_pool()
                except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                    raise RuntimeError(
                        "Redis support is required but the dependency is not available."
                    ) from exc
                application.state.redis_client = redis_client
                application.state.redis_manager = manager

                if settings.service_registry.enabled:
                    registration = ServiceRegistrationConfig(
                        name=settings.service_registry.name,
                        registry_key=settings.service_registry.key,
                        url=settings.service_registry.url,
                        scheme=settings.service_registry.scheme,
                        host=settings.service_registry.host,
                        remote_ip=settings.service_registry.remote_ip,
                        port=settings.service_registry.port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry.heartbeat,
                    )
                    registrar = ServiceRegistrar(
                        manager,
                        registration,
                        retry_attempts=settings.service_registry.registration_attempts,
                    )
                    await registrar.start()
                    application.state.service_registrar = registrar
                    service_discovery = RedisServiceDiscovery(
                        manager,
                        registry_key=settings.service_registry.key,
                    )
                    application.state.service_discovery = service_discovery

            if service_discovery is not None:
                market_data_resolver = ServiceEndpointResolver(
                    service_discovery,
                    "market-data",
                    default_url=settings.market_data.url,
                )

            if settings.market_data.url or market_data_resolver is not None:
                market_data_client = MarketDataClient(
                    settings.market_data.url,
                    timeout_seconds=settings.market_data.timeout_seconds,
                    base_url_resolver=(
                        market_data_resolver.resolve if market_data_resolver else None
                    ),
                )
                application.state.market_data_client = market_data_client
                application.state.news_llm_payload_builder = NewsLlmPayloadBuilder(
                    market_data_client
                )
                try:
                    container = _create_container()
                    container.source_registry.set_market_data_client(market_data_client)
                except Exception:
                    LOGGER.exception("Failed to inject market_data client into source registry")
            else:
                application.state.market_data_client = None
                application.state.news_llm_payload_builder = NewsLlmPayloadBuilder(None)

            if settings.news_llm_scheduler.enabled:
                trade_signal_repository = getattr(
                    application.state, "trade_signal_repository", None
                )
                trade_signal_channel = settings.publisher.trade_signal_channel
                scheduler = NewsLlmScheduler(
                    app=application,
                    redis_manager=manager,
                    trade_signal_repository=trade_signal_repository,
                    trade_signal_channel=trade_signal_channel,
                )
                await scheduler.start()
                application.state.news_llm_scheduler = scheduler

            fetch_scheduler = NewsFetchScheduler()
            await fetch_scheduler.start()
            application.state.news_fetch_scheduler = fetch_scheduler

            try:
                yield
            except asyncio.CancelledError:
                LOGGER.info("News service lifespan cancelled; shutting down")
        finally:
            if fetch_scheduler is not None:
                await fetch_scheduler.stop()
                application.state.news_fetch_scheduler = None  # type: ignore[attr-defined]
            if scheduler is not None:
                await scheduler.stop()
                application.state.news_llm_scheduler = None  # type: ignore[attr-defined]
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.warning(
                        "Failed to unregister News service cleanly", exc_info=True
                    )
                application.state.service_registrar = None  # type: ignore[attr-defined]
            if redis_client is not None:
                application.state.redis_client = None  # type: ignore[attr-defined]
            application.state.market_data_client = None  # type: ignore[attr-defined]
            application.state.news_llm_payload_builder = None  # type: ignore[attr-defined]
            application.state.service_discovery = None  # type: ignore[attr-defined]
            if manager is not None and manager_created:
                await manager.close()
            if database_engine is not None:
                await database_engine.dispose()
                application.state.trade_signal_repository = None  # type: ignore[attr-defined]
                application.state.database_engine = None  # type: ignore[attr-defined]
            if audit_reporter is not None:
                await audit_reporter.aclose()
            application.state.audit_reporter = None  # type: ignore[attr-defined]
            application.state.logger = None  # type: ignore[attr-defined]

    app.router.lifespan_context = lifespan
    return app
