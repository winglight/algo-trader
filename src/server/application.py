"""FastAPI application factory integrating shared backend resources."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app_logging.setup import setup_logging
from redis_client.manager import RedisDependencyError

from .config import AppSettings
from .resources import AppResources
from .routes import include_routes


__all__ = ["create_app"]


def create_app(
    settings: AppSettings | None = None,
    resources: AppResources | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""

    settings = settings or AppSettings()
    resources = resources or AppResources()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger

        if resources.redis_manager is not None:
            try:
                app.state.redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - requires redis package
                raise RuntimeError("Redis support is required but not installed") from exc

        app.state.queues = dict(resources.queues)

        database_engine = None
        if resources.database_factory is not None:
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine

        try:
            yield
        finally:
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                dispose = getattr(database_engine, "dispose", None)
                if callable(dispose):
                    await dispose()
            for queue in app.state.queues.values():
                await queue.requeue_inflight()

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
