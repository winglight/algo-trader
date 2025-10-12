"""FastAPI application factory for the optimizer service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..app_logging.environment import build_logging_config
from ..app_logging.setup import setup_logging
from ..database.engine import AsyncEngine, create_async_engine
from ..database.settings import DatabaseSettings
from ..queue_manager.queue import TaskQueue
from ..redis_client.pubsub import PubSubChannel
from ..server.docs_ui import configure_redoc_docs
from ..server.middleware import RequestIdMiddleware
from .config import OptimizerServiceSettings
from .generation import StrategyGenerator
from .plan_store import OptimizerPlanStore
from .repository import OptimizerJobRepository
from .resources import OptimizerServiceResources
from .service import OptimizerService
from .routes import include_routes
from .ui import mount_optimizer_ui

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    return "MARIADB_URL" in env


def _build_database_factory_from_env(env: Mapping[str, str]) -> Callable[[], AsyncEngine] | None:
    try:
        settings = DatabaseSettings.from_env()
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None

    def factory() -> AsyncEngine:
        return create_async_engine(settings)

    return factory


def create_app(
    settings: OptimizerServiceSettings | None = None,
    resources: OptimizerServiceResources | None = None,
) -> FastAPI:
    """Create and configure the optimizer FastAPI application."""

    settings = settings or OptimizerServiceSettings()
    provided_resources = resources
    resources = resources or OptimizerServiceResources()

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="optimizer_service",
            app_name=settings.app_name,
            fallback_module_name="optimizer_service",
        )

    if resources.database_factory is None and _should_auto_configure_database(os.environ):
        LOGGER.info("Auto-configuring database factory from environment")
        auto_factory = _build_database_factory_from_env(os.environ)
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
    publisher = resources.publisher
    queue = resources.queue

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = None
        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle

        redis_client = None
        if resources.redis_manager is not None:
            redis_client = await resources.redis_manager.init_pool()
            app.state.redis_client = redis_client
            app.state.redis_manager = resources.redis_manager
            if publisher is None:
                publisher_obj = PubSubChannel(resources.redis_manager)
            else:
                publisher_obj = publisher
        else:
            publisher_obj = publisher

        database_engine = None
        repository_obj = repository
        if repository_obj is None:
            if resources.database_factory is None:
                raise RuntimeError("Optimizer service requires a database factory or repository instance")
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            session_factory = database_engine.session_factory()
            repository_obj = OptimizerJobRepository(session_factory)

        queue_obj = queue or TaskQueue(settings.queue_settings)

        generator_obj = resources.generator or StrategyGenerator.from_settings(settings, Path(__file__).resolve().parents[2])
        plan_store = resources.plan_store or OptimizerPlanStore()

        service = OptimizerService(
            settings=settings,
            queue=queue_obj,
            engine=resources.engine,
            publisher=publisher_obj,
            repository=repository_obj,
            generator=generator_obj,
        )

        await service.startup()

        worker = service.create_worker()

        resources.generator = generator_obj
        await worker.start()

        resources.repository = repository_obj
        resources.queue = queue_obj
        resources.publisher = publisher_obj
        resources.plan_store = plan_store

        app.state.optimizer_service = service
        app.state.optimizer_worker = worker
        app.state.optimizer_repository = repository_obj
        app.state.optimizer_queue = queue_obj
        app.state.optimizer_plan_store = plan_store
        app.state.resources = resources
        app.state.settings = settings

        try:
            yield
        finally:
            await worker.stop()
            await service.shutdown()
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
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
