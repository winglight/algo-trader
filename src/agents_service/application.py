from __future__ import annotations

import asyncio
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
from src.common.discovery import RedisServiceDiscovery
from src.common.audit_middleware import install_audit_http_middleware
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.database.engine import AsyncEngine, create_async_engine
from src.database.settings import DatabaseSettings
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from src.redis_client.settings import RedisSettings
from src.llm import (
    LlmLogStore,
    LlmPromptTemplateRepository,
    LlmPromptTemplateStore,
    LlmProviderConfigRepository,
    LlmProviderConfigStore,
    LlmService,
    default_prompt_templates,
    resolve_llm_log_path,
    resolve_llm_prompt_templates_path,
    resolve_llm_provider_config_path,
)

from .api import router
from .config import AgentsServiceSettings, load_agents_service_settings
from .repository import (
    AgentChatSessionRepository,
    AgentChatSessionStore,
    AgentRunRepository,
    AgentRunStore,
    AgentsRegistryRepository,
    AgentsRegistryStore,
)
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
    if parsed.username and parsed.password:
        settings.extra_options["username"] = parsed.username
    if parsed.path and parsed.path.strip("/"):
        db_segment = parsed.path.strip("/")
        try:
            settings.db = int(db_segment)
        except ValueError as exc:
            raise ValueError("Redis URL database must be an integer") from exc
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        if not key:
            continue
        value = values[-1] if values else ""
        lowered = key.strip().lower()
        bool_value = _parse_bool(value)
        if lowered in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if lowered == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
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
                LOGGER.warning("Invalid socket_connect_timeout value in REDIS_URL: %s", value)
            continue
        if lowered == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning("Invalid health_check_interval value in REDIS_URL: %s", value)
            continue
        if lowered == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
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


def _should_auto_configure_database(env: dict[str, str]) -> bool:
    return "MARIADB_URL" in env


def _require_database_engine(env: dict[str, str]) -> AsyncEngine:
    if not _should_auto_configure_database(env):
        raise RuntimeError("Agents service requires MARIADB_URL; JSON fallback has been removed")
    db_settings = DatabaseSettings.from_env(env=env)
    return create_async_engine(db_settings)


def create_app(settings: AgentsServiceSettings | None = None) -> FastAPI:
    env_map = dict(os.environ)
    settings = settings or load_agents_service_settings(env_map)
    logging_config = build_logging_config(
        module_name="agents_service",
        app_name=settings.app_name,
        fallback_module_name="agents_service",
    )
    audit_reporter = build_audit_reporter_from_env(env_map, service="agents")

    database_engine = _require_database_engine(env_map)
    registry_repository = AgentsRegistryRepository(database_engine.session_factory())
    session_repository = AgentChatSessionRepository(database_engine.session_factory())
    run_repository = AgentRunRepository(database_engine.session_factory())

    registry_store = AgentsRegistryStore(
        _resolve_path(settings.agent_registry_path),
        repository=registry_repository,
    )
    session_store = AgentChatSessionStore(
        _resolve_path(settings.chat_session_path),
        repository=session_repository,
    )
    run_store = AgentRunStore(
        _resolve_path(settings.action_run_path),
        repository=run_repository,
    )
    llm_config_repository = LlmProviderConfigRepository(database_engine.session_factory())
    llm_template_repository = LlmPromptTemplateRepository(database_engine.session_factory())
    llm_config_store = LlmProviderConfigStore(
        resolve_llm_provider_config_path(settings.llm_provider_config_path),
        repository=llm_config_repository,
    )
    llm_template_store = LlmPromptTemplateStore(
        resolve_llm_prompt_templates_path(settings.prompt_templates_path),
        repository=llm_template_repository,
        defaults=default_prompt_templates(),
    )
    llm_log_store = LlmLogStore(resolve_llm_log_path(f"{settings.log_dir}/llm_requests.log"))
    llm_service = LlmService(
        config_store=llm_config_store,
        template_store=llm_template_store,
        log_store=llm_log_store,
    )
    event_publisher: PubSubChannel | None = None
    service_discovery: RedisServiceDiscovery | None = None

    redis_manager: RedisClientManager | None = None
    redis_url = (env_map.get("REDIS_URL") or "").strip()
    if redis_url:
        try:
            redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
            event_publisher = PubSubChannel(redis_manager)
            service_discovery = RedisServiceDiscovery(
                redis_manager,
                registry_key=settings.service_registry_key,
            )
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
        await session_store.initialize()
        await run_store.initialize()
        await llm_config_store.initialize()
        await llm_template_store.initialize()

        registrar: ServiceRegistrar | None = None
        registration_config: ServiceRegistrationConfig | None = None
        background_tasks: list[asyncio.Task[None]] = []
        if redis_manager is not None:
            try:
                redis_client = await redis_manager.init_pool()
            except Exception:
                LOGGER.exception(
                    "Failed to initialise Redis client; agents service will continue and retry in background"
                )
                redis_client = None
            app.state.redis_client = redis_client
            if settings.service_registry_enabled:
                if hasattr(redis_manager, "get_client"):
                    registration_config = ServiceRegistrationConfig(
                        name=settings.service_registry_name,
                        registry_key=settings.service_registry_key,
                        url=settings.service_registry_url,
                        scheme=settings.service_registry_scheme,
                        host=settings.service_registry_host,
                        port=settings.service_registry_port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry_heartbeat,
                    )
                else:  # pragma: no cover - defensive branch for stubs
                    LOGGER.warning(
                        "Redis manager does not expose get_client(); skipping service discovery registration"
                    )
            if redis_client is not None and registration_config is not None:
                registrar = ServiceRegistrar(
                    redis_manager,
                    registration_config,
                    retry_attempts=settings.service_registry_registration_attempts,
                )
                try:
                    await registrar.start()
                    app.state.service_registrar = registrar
                except Exception:
                    LOGGER.exception("Failed to start agents service registrar")
                    registrar = None

            async def _bootstrap_redis() -> None:
                nonlocal registrar
                delay = 1.0
                max_delay = 30.0
                while True:
                    ok = await redis_manager.ensure_connected()
                    if ok:
                        try:
                            app.state.redis_client = await redis_manager.get_client()
                        except Exception:
                            await asyncio.sleep(0.5)
                            continue
                        if (
                            registration_config is not None
                            and settings.service_registry_enabled
                            and registrar is None
                        ):
                            registrar = ServiceRegistrar(
                                redis_manager,
                                registration_config,
                                retry_attempts=settings.service_registry_registration_attempts,
                            )
                            try:
                                await registrar.start()
                                app.state.service_registrar = registrar
                            except Exception:
                                LOGGER.exception("Failed to start agents service registrar")
                        break
                    await asyncio.sleep(delay)
                    delay = min(max_delay, delay * 2)

            background_tasks.append(asyncio.create_task(_bootstrap_redis()))

        app.state.agents_service = AgentsService(
            settings,
            registry_store=registry_store,
            session_store=session_store,
            run_store=run_store,
            llm_service=llm_service,
            llm_log_store=llm_log_store,
            event_publisher=event_publisher,
            service_discovery=service_discovery,
        )
        app.state.service_discovery = service_discovery
        app.state.llm_config_store = llm_config_store
        app.state.llm_template_store = llm_template_store
        app.state.llm_log_store = llm_log_store
        app.state.llm_service = llm_service
        app.state.settings = settings

        yield

        for task in background_tasks:
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        if registrar is not None:
            try:
                await registrar.stop()
            except ServiceRegistrationError:
                LOGGER.exception("Failed to unregister agents service from Redis")
        if audit_reporter is not None:
            await audit_reporter.aclose()
        if redis_manager is not None:
            await redis_manager.close()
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
