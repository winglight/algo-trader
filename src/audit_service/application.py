"""FastAPI application factory for audit service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.config import load_project_env
from ati_shared_sdk.database import DatabaseSettings, create_async_engine
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
)
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware

from ati_shared_sdk.common.discovery import RedisServiceDiscovery

from .api import router
from .config import AuditServiceSettings, load_audit_service_settings
from .repository import AuditRepository


__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)
_TRUTHY = {"1", "true", "yes", "on"}


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _should_auto_configure_redis(env: dict[str, str]) -> bool:
    raw = env.get("AUDIT_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("AUDIT_REDIS_URL") or env.get("REDIS_URL"))


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("Redis URL must include a valid redis:// host")
    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.path and parsed.path.strip("/"):
        settings.db = int(parsed.path.strip("/"))
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        value = values[-1] if values else ""
        lowered = key.strip().lower()
        bool_value = _parse_bool(value)
        if lowered in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if lowered == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if lowered == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
            continue
        if lowered == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s", value
                )
            continue
        if lowered == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value
    return settings


def _build_registration_metadata(settings: AuditServiceSettings) -> dict[str, str]:
    config_metadata = ServiceConfigMetadata(
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        )
    )
    extra_metadata: dict[str, object] = {
        "audit_ingest": {
            "version": 1, "events_path": "/audit/events/ingest",
            "max_age_seconds": min(300.0, max(30.0, settings.service_registry_heartbeat * 3)),
        }
    }
    if settings.service_registry_restart_mode:
        extra_metadata["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        extra_metadata["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        extra_metadata["docker_host"] = settings.service_registry_docker_host
    return build_service_metadata(
        version=settings.version,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        config=config_metadata,
        extra_metadata=extra_metadata or None,
    )


def create_app() -> FastAPI:
    load_project_env()
    env_map = dict(os.environ)
    settings = load_audit_service_settings(env_map)

    logging_config = build_logging_config(
        module_name="audit_service",
        app_name=settings.app_name,
        fallback_module_name="audit_service",
    )

    repository = AuditRepository(retention_limit=settings.events_retention_limit)
    engine = None
    redis_manager: RedisClientManager | None = None
    if _should_auto_configure_redis(env_map):
        redis_url = (env_map.get("AUDIT_REDIS_URL") or env_map.get("REDIS_URL") or "").strip()
        if redis_url:
            try:
                redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
            except Exception:
                LOGGER.exception("Failed to initialize audit Redis manager from environment")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = setup_logging(logging_config)
        session_factory = None
        registrar: ServiceRegistrar | None = None
        nonlocal engine
        try:
            db_settings = DatabaseSettings.from_env()
            engine = create_async_engine(db_settings)
            session_factory = engine.session_factory()
        except Exception as exc:
            LOGGER.warning("Failed to initialize audit database engine: %s", exc)

        app.state.logger = logger
        app.state.audit_repository = repository
        app.state.audit_collector_url = settings.collector_url
        app.state.audit_collector_discovery = (
            RedisServiceDiscovery(
                redis_manager,
                registry_key=env_map.get("SERVICE_DISCOVERY_REGISTRY_KEY") or settings.service_registry_key,
            )
            if redis_manager is not None else None
        )
        app.state.audit_collector_timeout_seconds = settings.collector_timeout_seconds
        app.state.audit_api_service_url = settings.api_service_url
        app.state.audit_api_timeout_seconds = settings.api_timeout_seconds
        app.state.audit_api_auth_token = settings.api_auth_token
        app.state.audit_orders_service_url = settings.orders_service_url
        app.state.audit_account_service_url = settings.account_service_url
        app.state.audit_session_factory = session_factory
        if redis_manager is not None and settings.service_registry_enabled:
            try:
                await redis_manager.init_pool()
                registrar = ServiceRegistrar(
                    redis_manager,
                    ServiceRegistrationConfig(
                        name=settings.service_registry_name,
                        registry_key=settings.service_registry_key,
                        url=settings.service_registry_url,
                        scheme=settings.service_registry_scheme,
                        host=settings.service_registry_host,
                        port=settings.service_registry_port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry_heartbeat,
                    ),
                    retry_attempts=settings.service_registry_registration_attempts,
                )
                await registrar.start()
                app.state.service_registrar = registrar
            except RedisDependencyError as exc:
                raise RuntimeError("Redis dependency is unavailable for audit service") from exc
            except Exception:
                LOGGER.exception("Failed to start audit service registrar")
        yield
        if registrar is not None:
            await registrar.stop()
        if redis_manager is not None:
            await redis_manager.close()
        if engine is not None:
            await engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestIdMiddleware)

    app.include_router(router, prefix=settings.api_prefix)

    return app

