"""FastAPI application factory for the backtest service."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, Callable

from fastapi import FastAPI

from ..database.engine import AsyncEngine, create_async_engine
from ..database.engine import create_session_factory as build_session_factory
from ..database.settings import DatabaseSettings
from ..redis_client.manager import RedisClientManager
from ..redis_client.pubsub import PubSubChannel
from ..redis_client.settings import RedisSettings
from ..server.middleware import AuthMiddleware, RequestIdMiddleware
from .publisher import RedisRunStatePublisher, RunStatePublisher
from .repository import RunRepository
from .service import BacktestService
from .settings import BacktestAppSettings
from .state import RunStateMachine
from .tasks import BacktestTaskRegistry
from .routes import router, get_backtest_service_dependency

LOGGER = logging.getLogger(__name__)

__all__ = ["create_app"]


def create_app(
    *,
    settings: BacktestAppSettings | None = None,
    database_settings: DatabaseSettings | None = None,
    redis_settings: RedisSettings | None = None,
    engine: AsyncEngine | None = None,
    session_factory: Callable[[], Any] | None = None,
    redis_manager: RedisClientManager | None = None,
    repository: RunRepository | None = None,
    state_machine: RunStateMachine | None = None,
    task_registry: BacktestTaskRegistry | None = None,
    state_publisher: RunStatePublisher | None = None,
    service: BacktestService | None = None,
) -> FastAPI:
    """Create and configure a FastAPI application instance."""

    resolved_settings = settings or BacktestAppSettings.from_env()
    db_settings = database_settings or resolved_settings.database
    redis_conf = redis_settings or resolved_settings.redis

    app = FastAPI(
        title="Backtest Service",
        version="0.1.0",
        docs_url=resolved_settings.docs_url,
        openapi_url=resolved_settings.openapi_url,
    )

    if engine is None:
        engine = create_async_engine(db_settings)
    if session_factory is None:
        session_factory = build_session_factory(engine)
    if repository is None:
        repository = RunRepository(session_factory, retry_policy=db_settings.retry_policy)
    if state_machine is None:
        state_machine = RunStateMachine()
    if task_registry is None:
        task_registry = BacktestTaskRegistry()

    internal_redis_manager = redis_manager
    if state_publisher is None:
        internal_redis_manager = redis_manager or RedisClientManager(redis_conf)
        pubsub_channel = PubSubChannel(internal_redis_manager)
        state_publisher = RedisRunStatePublisher(
            pubsub_channel, prefix=resolved_settings.redis_channel_prefix
        )

    if service is None:
        service = BacktestService(repository, state_machine, task_registry, state_publisher)

    @asynccontextmanager
    async def lifespan(app_: FastAPI):
        try:
            yield
        finally:
            if internal_redis_manager is not None:
                try:
                    await internal_redis_manager.close()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to close Redis client manager")
            if engine is not None:
                try:
                    await engine.dispose()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to dispose database engine")

    app.router.lifespan_context = lifespan  # type: ignore[assignment]

    app.state.settings = resolved_settings
    app.state.database_settings = db_settings
    app.state.redis_settings = redis_conf
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.redis_manager = internal_redis_manager
    app.state.run_repository = repository
    app.state.state_machine = state_machine
    app.state.task_registry = task_registry
    app.state.state_publisher = state_publisher
    app.state.backtest_service = service

    app.dependency_overrides[get_backtest_service_dependency] = lambda: service

    app.add_middleware(
        RequestIdMiddleware,
        header_name=resolved_settings.request_id_header,
    )
    app.add_middleware(
        AuthMiddleware,
        secret=resolved_settings.jwt_secret,
        exempt_paths=("/healthz",),
    )

    app.include_router(router)

    return app
