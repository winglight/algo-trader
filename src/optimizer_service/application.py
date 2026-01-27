"""FastAPI application factory for the optimizer service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from src.database.engine import AsyncEngine, create_async_engine
from src.database.settings import DatabaseSettings
from src.queue_manager.queue import TaskQueue
from src.redis_client.manager import RedisDependencyError
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from src.server.docs_ui import configure_redoc_docs
from src.server.middleware import RequestIdMiddleware
from src.optimizer_service.backtest import GridSearchBacktestEngine
from src.optimizer_service.config import (
    OptimizerServiceSettings,
    load_optimizer_example_defaults,
    load_optimizer_service_settings,
)
from src.optimizer_service.data_loader import DOMDatasetLoader
from src.optimizer_service.generation import StrategyGenerator
from src.optimizer_service.plan_repository import OptimizerPlanRepository
from src.optimizer_service.plan_store import OptimizerPlanStore
from src.optimizer_service.repository import OptimizerJobRepository
from src.optimizer_service.resources import OptimizerServiceResources
from src.optimizer_service.service import OptimizerService
from src.optimizer_service.routes import include_routes
from src.optimizer_service.ui import mount_optimizer_ui
from src.optimizer_service.schemas import PLAN_REPORT_SCHEMA_VERSION

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


_TRUTHY = {"1", "true", "yes", "on"}


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    return "MARIADB_URL" in env


def _build_database_factory_from_env(env: Mapping[str, str]) -> Callable[[], AsyncEngine] | None:
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None

    def factory() -> AsyncEngine:
        return create_async_engine(settings)

    return factory


def _build_registration_metadata(settings: OptimizerServiceSettings) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry_url,
            settings.service_registry_scheme,
            settings.service_registry_host,
            settings.service_registry_port,
        )
    )
    redis_channels = {
        key: value
        for key, value in {
            "progress": settings.progress_channel,
            "results": settings.result_channel,
        }.items()
        if value
    }
    redis_config = None
    if redis_channels:
        redis_config = ServiceRedisConfig(channels=redis_channels)

    config_metadata = ServiceConfigMetadata(rest=rest_config, redis=redis_config)
    extra_metadata: dict[str, str] = {}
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


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalised = value.strip().lower()
    if normalised in {"1", "true", "yes", "on"}:
        return True
    if normalised in {"0", "false", "no", "off"}:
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
        except ValueError as exc:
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
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
            continue
        if normalized == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s", value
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


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("OPTIMIZER_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return "OPTIMIZER_REDIS_URL" in env or "REDIS_URL" in env


def _auto_configure_redis_manager(
    resources: OptimizerServiceResources, env: Mapping[str, str]
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("OPTIMIZER_REDIS_URL") or env.get("REDIS_URL")
    if not redis_url:
        return

    redis_url = redis_url.strip()
    if not redis_url:
        return

    try:
        settings = _redis_settings_from_url(redis_url)
    except ValueError as exc:
        LOGGER.warning("Skipping Redis auto-configuration: %s", exc)
        return

    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0

    resources.redis_manager = RedisClientManager(settings)
    LOGGER.info("Configured RedisClientManager from %s", redis_url)

def _summarise_batch_configuration(
    settings: OptimizerServiceSettings,
) -> tuple[int, str]:
    chunk_cap = max(1, int(settings.chunk_max_combinations))
    components = [f"chunk_max={chunk_cap}"]
    estimate = chunk_cap
    vector_cap = settings.vector_batch_max_combinations
    if vector_cap is None:
        components.append("vector_max=unbounded")
    else:
        try:
            numeric_cap = max(1, int(vector_cap))
        except (TypeError, ValueError):
            numeric_cap = chunk_cap
        estimate = min(estimate, numeric_cap)
        components.append(f"vector_max={numeric_cap}")
    return estimate, ", ".join(components)


def _log_runtime_configuration(
    *, settings: OptimizerServiceSettings, engine: object | None
) -> None:
    backend_name = (settings.execution_backend or "synchronous").strip() or "synchronous"
    scheduler = settings.execution_scheduler or "default"
    gpu_state = "enabled" if settings.enable_gpu else "disabled"
    engine_name = engine.__class__.__name__ if engine is not None else "UnknownEngine"

    LOGGER.info(
        "Optimizer runtime configured: engine=%s backend=%s scheduler=%s workers=%d gpu=%s",
        engine_name,
        backend_name,
        scheduler,
        int(settings.execution_max_workers),
        gpu_state,
    )

    batch_estimate, components = _summarise_batch_configuration(settings)
    LOGGER.info(
        "Optimizer batch estimate: <= %d combinations (%s, target_memory=%.1f MiB)",
        batch_estimate,
        components,
        float(settings.vector_batch_target_memory_mb),
    )

    LOGGER.info(
        "Top combination limit: %d (schema=%s exposes combinations_uri/top_combinations)",
        int(settings.topk_summary_limit),
        PLAN_REPORT_SCHEMA_VERSION,
    )


def create_app(
    settings: OptimizerServiceSettings | None = None,
    resources: OptimizerServiceResources | None = None,
) -> FastAPI:
    """Create and configure the optimizer FastAPI application."""

    baseline_env = load_optimizer_example_defaults()
    env_map: dict[str, str] = dict(baseline_env)
    env_map.update(os.environ)

    if settings is None:
        settings = load_optimizer_service_settings(env_map)
    provided_resources = resources
    resources = resources or OptimizerServiceResources()

    if provided_resources is None:
        _auto_configure_redis_manager(resources, env_map)

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="optimizer_service",
            app_name=settings.app_name,
            fallback_module_name="optimizer_service",
        )

    if resources.database_factory is None and _should_auto_configure_database(env_map):
        LOGGER.info("Auto-configuring database factory from environment")
        auto_factory = _build_database_factory_from_env(env_map)
        if auto_factory is not None:
            resources.database_factory = auto_factory
            LOGGER.info("Database factory auto-configuration successful")
        else:
            LOGGER.warning(
                "Database factory was not provided and automatic configuration failed"
            )
    elif resources.database_factory is None:
        LOGGER.warning("Database factory is None and MARIADB_URL not found in environment")
    else:
        LOGGER.info("Database factory already provided")

    repository = resources.repository
    plan_repository = resources.plan_repository
    publisher = resources.publisher
    queue = resources.queue

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = None
        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle

        redis_client = None
        registrar: ServiceRegistrar | None = None
        if resources.redis_manager is not None:
            try:
                redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            app.state.redis_client = redis_client
            app.state.redis_manager = resources.redis_manager
            if publisher is None:
                publisher_obj = PubSubChannel(resources.redis_manager)
            else:
                publisher_obj = publisher
            if settings.service_registry_enabled:
                if hasattr(resources.redis_manager, "get_client"):
                    registration = ServiceRegistrationConfig(
                        name=settings.service_registry_name,
                        registry_key=settings.service_registry_key,
                        url=settings.service_registry_url,
                        scheme=settings.service_registry_scheme,
                        host=settings.service_registry_host,
                        port=settings.service_registry_port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry_heartbeat,
                    )
                    registrar = ServiceRegistrar(
                        resources.redis_manager,
                        registration,
                        retry_attempts=settings.service_registry_registration_attempts,
                    )
                else:  # pragma: no cover - defensive branch for stubs
                    LOGGER.warning(
                        "Redis manager does not expose get_client(); skipping service discovery registration",
                    )
        else:
            publisher_obj = publisher

        database_engine = None
        session_factory = None
        repository_obj = repository
        plan_repository_obj = plan_repository
        if repository_obj is None or plan_repository_obj is None:
            if resources.database_factory is None:
                raise RuntimeError(
                    "Optimizer service requires a database factory to create repositories"
                )
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            session_factory = database_engine.session_factory()
        if repository_obj is None:
            assert session_factory is not None  # for mypy
            repository_obj = OptimizerJobRepository(session_factory)
        if plan_repository_obj is None:
            if session_factory is None:
                if resources.database_factory is None:  # pragma: no cover - defensive
                    raise RuntimeError("Optimizer service requires a database factory for plans")
                database_engine = resources.database_factory()
                app.state.database_engine = database_engine
                session_factory = database_engine.session_factory()
            plan_repository_obj = OptimizerPlanRepository(session_factory)

        queue_obj = queue or TaskQueue(settings.queue_settings)

        generator_obj = resources.generator or StrategyGenerator.from_settings(settings, Path(__file__).resolve().parents[2])
        engine_obj = resources.engine
        if engine_obj is None:
            loader = DOMDatasetLoader(
                base_path=Path(settings.market_data_root),
                dom_subdirectory=settings.market_data_dom_subdirectory,
                minimum_points=settings.market_data_min_points,
            )
            engine_obj = GridSearchBacktestEngine({}, loader=loader, settings=settings)
        plan_store = resources.plan_store or OptimizerPlanStore(
            plan_repository_obj, lock=asyncio.Lock()
        )
        await plan_store.startup()

        service = OptimizerService(
            settings=settings,
            queue=queue_obj,
            engine=engine_obj,
            publisher=publisher_obj,
            repository=repository_obj,
            generator=generator_obj,
            plan_store=plan_store,
        )

        service.set_plan_store(plan_store)

        await service.startup()

        _log_runtime_configuration(settings=settings, engine=engine_obj)

        service.add_job_result_handler(plan_store.handle_job_result)

        worker = service.create_worker()

        resources.generator = generator_obj
        await worker.start()

        resources.repository = repository_obj
        resources.plan_repository = plan_repository_obj
        resources.queue = queue_obj
        resources.publisher = publisher_obj
        resources.plan_store = plan_store
        resources.engine = engine_obj

        app.state.optimizer_service = service
        app.state.optimizer_worker = worker
        app.state.optimizer_repository = repository_obj
        app.state.optimizer_plan_repository = plan_repository_obj
        app.state.optimizer_queue = queue_obj
        app.state.optimizer_plan_store = plan_store
        app.state.resources = resources
        app.state.settings = settings

        try:
            if registrar is not None:
                await registrar.start()
                app.state.service_registrar = registrar

            yield
        except ServiceRegistrationError as exc:
            attempts = settings.service_registry_registration_attempts
            attempt_description = (
                f"{attempts} attempts"
                if attempts and attempts > 0
                else "multiple attempts"
            )
            cause = exc.__cause__ or exc
            LOGGER.critical(
                "Failed to register optimizer service in Redis after %s: %s",
                attempt_description,
                cause,
            )
            registrar = None
            raise SystemExit(1) from exc
        finally:
            await worker.stop()
            await service.shutdown()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister optimizer service from Redis")
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                await database_engine.dispose()
            if logger_handle is not None:
                closer = getattr(logger_handle, "close", None)
                if callable(closer):
                    closer()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
        docs_url=None,
        redoc_url=None,
        openapi_url=settings.openapi_url,
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.resources = resources

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)

    if settings.cors_enabled:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allow_origins),
            allow_methods=list(settings.cors_allow_methods),
            allow_headers=list(settings.cors_allow_headers),
            allow_credentials=True,
        )

    include_routes(app)
    mount_optimizer_ui(app, settings)

    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
