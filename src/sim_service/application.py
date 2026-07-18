"""FastAPI application factory for the Simulation service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
)
from src.server.docs_ui import configure_redoc_docs
from src.server.middleware import RequestIdMiddleware

from .api import router
from .config import SimulationServiceSettings, load_sim_service_settings
from .repository import SimulationRepository
from .resources import SimulationServiceResources
from .service import SimulationService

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


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("Redis URL must use redis:// or rediss:// and include a host")
    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.path and parsed.path.strip("/"):
        try:
            settings.db = int(parsed.path.strip("/"))
        except ValueError as exc:
            raise ValueError("Redis URL database must be an integer") from exc
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        value = values[-1] if values else ""
        lowered = key.strip().lower()
        bool_value = _parse_bool(value)
        if lowered in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        settings.extra_options[key] = value
    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0
    return settings


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("SIM_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "SIM_REDIS_URL" in env or "REDIS_URL" in env


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    return "MARIADB_URL" in env


def _build_database_factory_from_env(
    env: Mapping[str, str]
) -> Callable[[], AsyncEngine] | None:
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover
        LOGGER.warning("Failed to load Simulation database settings from environment: %s", exc)
        return None

    def factory() -> AsyncEngine:
        return create_async_engine(settings)

    return factory


def _build_registration_metadata(settings: SimulationServiceSettings) -> dict[str, str]:
    config = ServiceConfigMetadata(
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        ),
    )
    extra: dict[str, str] = {}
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
        extra_metadata=extra or None,
    )


def create_app(
    settings: SimulationServiceSettings | None = None,
    resources: SimulationServiceResources | None = None,
) -> FastAPI:
    env_map: dict[str, str] = dict(os.environ)
    if settings is None:
        settings = load_sim_service_settings(env_map)
    provided_resources = resources
    resources = resources or SimulationServiceResources()

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="sim_service",
            app_name=settings.app_name,
            fallback_module_name="simulation_service",
        )

    logging_config = resources.logging_config
    audit_reporter = build_audit_reporter_from_env(env_map, service="simulation")

    redis_manager: RedisClientManager | None = None
    if _should_auto_configure_redis(env_map):
        redis_url = (env_map.get("SIM_REDIS_URL") or env_map.get("REDIS_URL") or "").strip()
        if redis_url:
            try:
                redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
            except ValueError as exc:
                LOGGER.warning("Skipping Simulation Redis auto-configuration: %s", exc)
    if resources.redis_manager is None:
        resources.redis_manager = redis_manager

    if resources.database_factory is None and _should_auto_configure_database(env_map):
        auto_factory = _build_database_factory_from_env(env_map)
        if auto_factory is not None:
            resources.database_factory = auto_factory
        else:
            LOGGER.warning(
                "Simulation database factory was not provided and automatic configuration failed"
            )

    repository = resources.repository

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
        if logging_config is not None:
            logger = setup_logging(logging_config)
            app.state.logger = logger
        if audit_reporter is not None:
            await audit_reporter.start()
        app.state.audit_reporter = audit_reporter

        registrar: ServiceRegistrar | None = None
        redis_manager_obj = resources.redis_manager
        if redis_manager_obj is not None:
            try:
                await redis_manager_obj.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover
                raise RuntimeError("Redis dependency is unavailable for Simulation service") from exc
            except Exception:
                LOGGER.exception("Failed to initialise Simulation Redis client")
            else:
                app.state.redis_client = await redis_manager_obj.get_client()
                if settings.service_registry_enabled:
                    registrar = ServiceRegistrar(
                        redis_manager_obj,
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
                    try:
                        await registrar.start()
                        app.state.service_registrar = registrar
                    except Exception:
                        LOGGER.exception("Failed to start Simulation service registrar")
                        registrar = None

        database_engine = None
        repository_obj = repository
        if repository_obj is None:
            if resources.database_factory is None:
                raise RuntimeError(
                    "Simulation service requires a database factory or explicit repository"
                )
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            repository_obj = SimulationRepository(database_engine.session_factory())
        if isinstance(repository_obj, SimulationRepository):
            await repository_obj.ensure_compat_schema()

        resources.repository = repository_obj
        simulation_service = SimulationService(settings, repository=repository_obj)
        app.state.simulation_service = simulation_service
        app.state.resources = resources
        app.state.settings = settings
        app.state.redis_manager = resources.redis_manager
        app.state.database_factory = resources.database_factory
        app.state.simulation_repository = repository_obj

        yield

        if registrar is not None:
            try:
                await registrar.stop()
            except Exception:
                LOGGER.exception("Failed to unregister Simulation service from Redis")
        if audit_reporter is not None:
            await audit_reporter.aclose()
        if resources.redis_manager is not None:
            await resources.redis_manager.close()
        if database_engine is not None:
            await database_engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )
    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    install_audit_http_middleware(app, service="simulation", reporter=audit_reporter)
    app.include_router(router)
    return app
