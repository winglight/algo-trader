"""FastAPI application factory for the Risk service."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ..app_logging.setup import setup_logging
from ..redis_client.pubsub import PubSubChannel
from ..server.middleware import RequestIdMiddleware
from .config import RiskServiceSettings
from .resources import RiskServiceResources
from .routes import include_routes
from .service import RiskService

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


def create_app(
    settings: RiskServiceSettings | None = None,
    resources: RiskServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Risk FastAPI application."""

    settings = settings or RiskServiceSettings()
    resources = resources or RiskServiceResources()

    risk_service = RiskService(settings, engine=resources.engine, publisher=resources.publisher)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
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

        app.state.risk_service = risk_service

        await risk_service.startup()

        try:
            yield
        finally:
            await risk_service.shutdown()
            if resources.redis_manager is not None:
                await resources.redis_manager.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        debug=settings.debug,
        docs_url=settings.docs_url,
        redoc_url=settings.redoc_url,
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

    return app
