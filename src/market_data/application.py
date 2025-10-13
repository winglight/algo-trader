"""FastAPI application factory for the Market Data API service."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..app_logging.environment import build_logging_config
from ..app_logging.setup import setup_logging
from ..redis_client.manager import RedisDependencyError
from ..redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ..server.docs_ui import configure_redoc_docs
from ..server.middleware import RequestIdMiddleware
from .config import MarketDataApiSettings
from .query import MarketDataQueryService
from .resources import MarketDataApiResources
from .routes import include_routes
from .storage import HistoricalDataProvider, LocalDataIndexer

__all__ = ["create_app"]


LOGGER = logging.getLogger(__name__)


def _ensure_indexer(resources: MarketDataApiResources) -> LocalDataIndexer:
    if resources.indexer is not None:
        return resources.indexer
    indexer = LocalDataIndexer(resources.base_path)
    resources.indexer = indexer
    return indexer


def _ensure_provider(
    resources: MarketDataApiResources, indexer: LocalDataIndexer
) -> HistoricalDataProvider:
    if resources.provider is not None:
        return resources.provider
    provider = HistoricalDataProvider(resources.base_path, indexer=indexer)
    resources.provider = provider
    return provider


def _build_registration_metadata(settings: MarketDataApiSettings) -> dict[str, str]:
    metadata: dict[str, str] = {"version": settings.version}
    if settings.docs_url:
        metadata["docs_url"] = settings.docs_url
    if settings.openapi_url:
        metadata["openapi_url"] = settings.openapi_url
    return metadata


def create_app(
    settings: MarketDataApiSettings | None = None,
    resources: MarketDataApiResources | None = None,
) -> FastAPI:
    """Create and configure the Market Data API FastAPI application."""

    settings = settings or MarketDataApiSettings()
    provided_resources = resources
    resources = resources or MarketDataApiResources()

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="market_data_service",
            app_name=settings.app_name,
            fallback_module_name="market_data_service",
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = None
        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle

        LOGGER.info(
            "Starting Market Data service",
            extra={
                "app_name": settings.app_name,
                "base_path": str(resources.base_path),
                "redis_enabled": resources.redis_manager is not None,
                "service_registry_enabled": settings.service_registry_enabled,
            },
        )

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

        indexer = _ensure_indexer(resources)
        provider = _ensure_provider(resources, indexer)

        query_service = MarketDataQueryService(
            provider,
            indexer=indexer,
            default_timeframe=settings.default_timeframe,
        )

        app.state.market_data_provider = provider
        app.state.market_data_indexer = indexer
        app.state.market_data_query = query_service
        app.state.resources = resources
        app.state.settings = settings

        if registrar is not None:
            try:
                await registrar.start()
                app.state.service_registrar = registrar
            except ServiceRegistrationError:
                LOGGER.exception("Failed to register market data service in Redis")
                registrar = None

        try:
            yield
        finally:
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister market data service from Redis")
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if logger_handle is not None:
                close = getattr(logger_handle, "close", None)
                if callable(close):
                    close()

            LOGGER.info("Market Data service shutdown complete")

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
        allow_origins = settings.cors_allow_origins or ("*",)
        allow_methods = settings.cors_allow_methods or ("*",)
        allow_headers = settings.cors_allow_headers or ("*",)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(allow_origins),
            allow_methods=list(allow_methods),
            allow_headers=list(allow_headers),
        )

    include_routes(app)

    configure_redoc_docs(
        app,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app

