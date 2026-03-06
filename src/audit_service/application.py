"""FastAPI application factory for audit service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.config import load_project_env
from src.database import DatabaseSettings, create_async_engine
from src.server.middleware import RequestIdMiddleware

from .ai import AuditAiService
from .api import router
from .config import load_audit_service_settings
from .repository import AuditRepository


__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = load_audit_service_settings(os.environ)

    logging_config = build_logging_config(
        module_name="audit_service",
        app_name=settings.app_name,
        fallback_module_name="audit_service",
    )

    repository = AuditRepository(retention_limit=settings.events_retention_limit)
    ai_service: AuditAiService | None = None
    engine = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = setup_logging(logging_config)
        session_factory = None
        nonlocal engine
        try:
            load_project_env()
            db_settings = DatabaseSettings.from_env()
            engine = create_async_engine(db_settings)
            session_factory = engine.session_factory()
        except Exception as exc:
            LOGGER.warning("Failed to initialize audit database engine: %s", exc)

        nonlocal ai_service
        ai_service = AuditAiService(
            repository,
            settings.api_service_url,
            settings.api_auth_token,
            max_events=settings.ai_report_max_events,
            timeout_seconds=settings.llm_api_timeout_seconds,
        )
        app.state.logger = logger
        app.state.audit_repository = repository
        app.state.audit_ai_service = ai_service
        app.state.audit_collector_url = settings.collector_url
        app.state.audit_collector_timeout_seconds = settings.collector_timeout_seconds
        app.state.audit_api_service_url = settings.api_service_url
        app.state.audit_api_timeout_seconds = settings.api_timeout_seconds
        app.state.audit_api_auth_token = settings.api_auth_token
        app.state.audit_llm_api_timeout_seconds = settings.llm_api_timeout_seconds
        app.state.audit_orders_service_url = settings.orders_service_url
        app.state.audit_account_service_url = settings.account_service_url
        app.state.audit_session_factory = session_factory
        yield
        if engine is not None:
            await engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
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
    app.add_middleware(RequestIdMiddleware)

    app.include_router(router, prefix=settings.api_prefix)

    return app
