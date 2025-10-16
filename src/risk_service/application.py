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
from ..common.market_data.bootstrap import (
    MarketDataBootstrapper,
    SubscriptionThrottles,
)
from ..database.engine import AsyncEngine, create_async_engine
from ..database.settings import DatabaseSettings
from ..redis_client.manager import RedisDependencyError
from ..redis_client.pubsub import PubSubChannel
from ..redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ..server.docs_ui import configure_redoc_docs
from ..server.market_data import MarketDataServiceClient
from ..server.middleware import RequestIdMiddleware
from ..risk.repository import RiskRuleRepository
from .config import RiskServiceSettings
from .resources import RiskServiceResources
from .routes import include_routes
from .service import RiskService
from .state import RiskStateStore
from .subscribers import RiskDataMonitor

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


def _build_registration_metadata(settings: RiskServiceSettings) -> dict[str, str]:
    metadata: dict[str, str] = {"version": settings.version}
    if settings.docs_url:
        metadata["docs_url"] = settings.docs_url
    if settings.openapi_url:
        metadata["openapi_url"] = settings.openapi_url
    return metadata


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

    market_data_bootstrapper = resources.market_data_bootstrapper
    configured_instruments = tuple(settings.market_data_instruments)

    if market_data_bootstrapper is None and settings.market_data_rest_base_url:
        base_url = settings.market_data_rest_base_url.rstrip("/")
        market_data_bootstrapper = MarketDataBootstrapper(
            MarketDataServiceClient(base_url)
        )
        resources.market_data_bootstrapper = market_data_bootstrapper

    risk_service = RiskService(
        settings,
        engine=resources.engine,
        publisher=resources.publisher,
        repository=resources.repository,
        state_store=resources.state_store,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
        database_engine: AsyncEngine | None = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger

        redis_client = None
        registrar: ServiceRegistrar | None = None
        monitor: RiskDataMonitor | None = resources.monitor
        pubsub_channel: PubSubChannel | None = resources.publisher
        bootstrapper: MarketDataBootstrapper | None = market_data_bootstrapper
        bootstrapped_pairs: list[tuple[str, str | None]] = []
        if resources.redis_manager is not None:
            try:
                redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            app.state.redis_client = redis_client
            if pubsub_channel is None:
                pubsub_channel = PubSubChannel(resources.redis_manager)
                resources.publisher = pubsub_channel
            risk_service.set_publisher(pubsub_channel)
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
                    registrar = ServiceRegistrar(resources.redis_manager, registration)
                else:  # pragma: no cover - defensive branch for stubs
                    LOGGER.warning(
                        "Redis manager does not expose get_client(); skipping service discovery registration",
                    )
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

        state_store = resources.state_store
        if state_store is None:
            state_store = RiskStateStore()
            resources.state_store = state_store
        risk_service.set_state_store(state_store)

        if monitor is None and pubsub_channel is not None:
            monitor = RiskDataMonitor(settings, risk_service, pubsub_channel, state_store)
            resources.monitor = monitor

        if bootstrapper is not None:
            resources.market_data_bootstrapper = bootstrapper
            app.state.market_data_bootstrapper = bootstrapper
            throttles = SubscriptionThrottles(
                enable_dom=False,
                enable_ticker=True,
                enable_bars=False,
                dom_throttle_seconds=settings.market_data_dom_throttle_seconds,
                ticker_throttle_seconds=settings.market_data_ticker_throttle_seconds,
                bar_throttle_seconds=settings.market_data_bar_throttle_seconds,
            )
            for symbol, timeframe in configured_instruments:
                try:
                    await bootstrapper.ensure_subscription(
                        "risk-service",
                        symbol=symbol,
                        timeframe=timeframe,
                        throttles=throttles,
                    )
                    bootstrapped_pairs.append((symbol, timeframe))
                except Exception:  # pragma: no cover - defensive bootstrap logging
                    LOGGER.exception(
                        "Failed to start market data subscription for %s", symbol
                    )

        app.state.risk_service = risk_service
        app.state.risk_repository = repository
        app.state.risk_state_store = state_store
        if monitor is not None:
            app.state.risk_monitor = monitor

        await risk_service.startup()
        if monitor is not None:
            await monitor.start()

        if registrar is not None:
            try:
                await registrar.start()
                app.state.service_registrar = registrar
            except ServiceRegistrationError:
                LOGGER.exception("Failed to register risk service in Redis")
                registrar = None

        try:
            yield
        finally:
            if monitor is not None:
                try:
                    await monitor.stop()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to stop risk data monitor during shutdown")
            await risk_service.shutdown()
            if bootstrapper is not None:
                for symbol, timeframe in bootstrapped_pairs:
                    try:
                        await bootstrapper.release_subscription(
                            "risk-service",
                            symbol=symbol,
                            timeframe=timeframe,
                        )
                    except Exception:  # pragma: no cover - defensive cleanup
                        LOGGER.exception(
                            "Failed to release market data subscription for %s", symbol
                        )
                await bootstrapper.aclose()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister risk service from Redis")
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
