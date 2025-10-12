"""FastAPI application factory for the Risk service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..app_logging.environment import build_logging_config
from ..app_logging.setup import setup_logging
from ..database.engine import AsyncEngine, create_async_engine
from ..database.settings import DatabaseSettings
from ..redis_client.pubsub import PubSubChannel
from ..server.docs_ui import configure_redoc_docs
from ..server.middleware import RequestIdMiddleware
from ..risk.repository import RiskRuleRepository
from .config import RiskServiceSettings
from .resources import RiskServiceResources
from .routes import include_routes
from .service import RiskService

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


_TRUTHY = {"1", "true", "yes", "on"}


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    raw = env.get("RISK_AUTO_CONFIGURE_DATABASE")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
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
    settings: RiskServiceSettings | None = None,
    resources: RiskServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Risk FastAPI application."""

    settings = settings or RiskServiceSettings()
    provided_resources = resources
    resources = resources or RiskServiceResources()

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="risk_service",
            app_name=settings.app_name,
            fallback_module_name="risk_service",
        )

    if resources.database_factory is None and _should_auto_configure_database(os.environ):
        auto_factory = _build_database_factory_from_env(os.environ)
        if auto_factory is not None:
            resources.database_factory = auto_factory
        else:
            LOGGER.warning(
                "Risk service database factory was not provided and automatic configuration failed"
            )

    risk_service = RiskService(
        settings,
        engine=resources.engine,
        publisher=resources.publisher,
        repository=resources.repository,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
        database_engine: AsyncEngine | None = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger

        redis_client = None
        if resources.redis_manager is not None:
            redis_client = await resources.redis_manager.init_pool()
            app.state.redis_client = redis_client
            if resources.publisher is None:
                risk_service.set_publisher(PubSubChannel(resources.redis_manager))
        else:
            risk_service.set_publisher(resources.publisher)

        repository = resources.repository
        if repository is None:
            if resources.database_factory is None:
                raise RuntimeError(
                    "Risk repository requires a database factory or explicit repository instance"
                )
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            session_factory = database_engine.session_factory()
            repository = RiskRuleRepository(session_factory)

        risk_service.set_repository(repository)
        resources.repository = repository

        app.state.risk_service = risk_service
        app.state.risk_repository = repository

        await risk_service.startup()

        try:
            yield
        finally:
            await risk_service.shutdown()
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                await database_engine.dispose()
            if logger is not None:
                close = getattr(logger, "close", None)
                if callable(close):
                    close()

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

    configure_redoc_docs(
        app,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
