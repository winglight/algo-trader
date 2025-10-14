"""FastAPI application factory for the Strategy service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..database.engine import AsyncEngine, create_async_engine
from ..database.settings import DatabaseSettings
from ..server.docs_ui import configure_redoc_docs
from ..server.middleware import RequestIdMiddleware
from ..strategy.registry import StrategyRegistrationError
from ..strategy.repository import (
    StrategyRepository,
    StrategyRiskSettingsRepository,
)
from ..strategy.resources import StrategyServiceResources
from ..strategy.routes import include_routes
from .config import StrategyServiceSettings, load_strategy_service_settings

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    raw = env.get("STRATEGY_AUTO_CONFIGURE_DATABASE")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "MARIADB_URL" in env


def _create_database_engine(env: Mapping[str, str]) -> AsyncEngine | None:
    try:
        settings = DatabaseSettings.from_env()
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None
    return create_async_engine(settings)


def create_app(
    settings: StrategyServiceSettings | None = None,
    resources: StrategyServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Strategy FastAPI application."""

    settings = settings or load_strategy_service_settings()
    provided_resources = resources
    resources = resources or StrategyServiceResources()
    resources.initialise(settings)

    # Ensure the metrics scheduler honours the configured refresh interval when we
    # manage the resources internally. Provided resources may already customise
    # the scheduler and should not be overridden.
    if (
        provided_resources is None
        and resources.performance_service is not None
        and resources.metrics_scheduler is not None
    ):
        resources.metrics_scheduler = resources.metrics_scheduler.__class__(
            resources.performance_service,
            interval_seconds=settings.metrics_refresh_interval,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runner = resources.create_runner()
        metrics_scheduler = resources.metrics_scheduler
        performance_service = resources.performance_service
        repository = resources.repository
        risk_repository = resources.risk_repository

        database_engine: AsyncEngine | None = None
        if repository is None and _should_auto_configure_database(os.environ):
            database_engine = _create_database_engine(os.environ)
            if database_engine is not None:
                session_factory = database_engine.session_factory()
                repository = StrategyRepository(session_factory)
                resources.repository = repository
                if risk_repository is None:
                    risk_repository = StrategyRiskSettingsRepository(session_factory)
                    resources.risk_repository = risk_repository
            else:
                LOGGER.warning(
                    "Strategy repository was not provided and automatic configuration failed",
                )

        if repository is not None and risk_repository is None:
            risk_repository = StrategyRiskSettingsRepository(repository.session_factory)
            resources.risk_repository = risk_repository

        if repository is not None:
            try:
                loaded = await resources.load_persisted_strategies()
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to load persisted strategies: %s", exc)
                loaded = []
            for strategy_id in loaded:
                if repository is None:
                    continue
                config = await repository.get(strategy_id)
                if config is None:
                    continue
                runner.register_config(strategy_id, config.model_dump())
            if loaded:
                try:
                    resources.manager.synchronize()
                except StrategyRegistrationError:
                    LOGGER.exception("Failed to synchronize strategies on startup")

        app.state.strategy_manager = resources.manager
        app.state.strategy_registry = resources.registry
        app.state.strategy_runner = runner
        app.state.strategy_performance = performance_service
        app.state.strategy_metrics_scheduler = metrics_scheduler
        app.state.strategy_repository = repository
        app.state.strategy_risk_repository = risk_repository
        app.state.strategy_resources = resources
        app.state.strategy_settings = settings

        try:
            yield
        finally:
            await runner.shutdown()
            if metrics_scheduler is not None:
                await metrics_scheduler.shutdown()
            if database_engine is not None:
                await database_engine.dispose()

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
