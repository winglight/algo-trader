from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.audit import build_audit_reporter_from_env
from src.common.audit_middleware import install_audit_http_middleware
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.redis_client.manager import RedisClientManager
from src.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig
from src.redis_client.settings import RedisSettings

from .api import router
from .config import AgentsServiceSettings, load_agents_service_settings
from .repository import AgentChatSessionStore, AgentRunStore, AgentsRegistryStore
from .service import AgentsService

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
        settings.extra_options[key] = value
    return settings


def _build_registration_metadata(settings: AgentsServiceSettings) -> dict[str, str]:
    config = ServiceConfigMetadata(
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        )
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


def _resolve_path(path_value: str) -> Path:
    path = Path(path_value)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def create_app(settings: AgentsServiceSettings | None = None) -> FastAPI:
    env_map = dict(os.environ)
    settings = settings or load_agents_service_settings(env_map)
    logging_config = build_logging_config(
        module_name="agents_service",
        app_name=settings.app_name,
        fallback_module_name="agents_service",
    )
    audit_reporter = build_audit_reporter_from_env(env_map, service="agents")

    registry_store = AgentsRegistryStore(_resolve_path(settings.agent_registry_path))
    session_store = AgentChatSessionStore(_resolve_path(settings.chat_session_path))
    run_store = AgentRunStore(_resolve_path(settings.action_run_path))

    redis_manager: RedisClientManager | None = None
    redis_url = (env_map.get("REDIS_URL") or "").strip()
    if redis_url:
        try:
            redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
        except Exception:
            LOGGER.exception("Failed to prepare Agents Redis client")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = setup_logging(logging_config)
        app.state.logger = logger
        if audit_reporter is not None:
            await audit_reporter.start()
        app.state.audit_reporter = audit_reporter

        await registry_store.initialize()

        registrar: ServiceRegistrar | None = None
        if redis_manager is not None:
            try:
                await redis_manager.init_pool()
                app.state.redis_client = await redis_manager.get_client()
                if settings.service_registry_enabled:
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
            except Exception:
                LOGGER.exception("Failed to initialize Agents Redis/service registry")

        app.state.agents_service = AgentsService(
            settings,
            registry_store=registry_store,
            session_store=session_store,
            run_store=run_store,
        )
        app.state.settings = settings

        yield

        if registrar is not None:
            try:
                await registrar.stop()
            except Exception:
                LOGGER.exception("Failed to unregister Agents service")
        if audit_reporter is not None:
            await audit_reporter.aclose()
        if redis_manager is not None:
            await redis_manager.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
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
    install_audit_http_middleware(app, service="agents", reporter=audit_reporter)
    app.include_router(router)
    return app
