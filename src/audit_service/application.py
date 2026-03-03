"""FastAPI application factory for audit service."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.database import DatabaseSettings, create_async_engine
from src.llm import (
    LlmLogStore,
    LlmProviderConfigRepository,
    LlmProviderConfigStore,
    LlmPromptTemplateRepository,
    LlmPromptTemplateStore,
    LlmService,
    default_prompt_templates,
    resolve_llm_log_path,
    resolve_llm_prompt_templates_path,
    resolve_llm_provider_config_path,
)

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
        llm_config_store = None
        llm_template_store = None
        llm_log_store = None
        llm_service = None
        session_factory = None
        nonlocal engine
        try:
            db_settings = DatabaseSettings.from_env()
            engine = create_async_engine(db_settings)
            session_factory = engine.session_factory()
        except Exception as exc:
            LOGGER.warning("Failed to initialize audit database engine: %s", exc)

        try:
            llm_config_repository = (
                LlmProviderConfigRepository(session_factory) if session_factory else None
            )
            llm_template_repository = (
                LlmPromptTemplateRepository(session_factory) if session_factory else None
            )
            llm_config_store = LlmProviderConfigStore(
                resolve_llm_provider_config_path(),
                repository=llm_config_repository,
            )
            llm_template_store = LlmPromptTemplateStore(
                resolve_llm_prompt_templates_path(),
                repository=llm_template_repository,
                defaults=default_prompt_templates(),
            )
            if llm_config_store is not None:
                await llm_config_store.initialize()
            if llm_template_store is not None:
                await llm_template_store.initialize()
            llm_log_store = LlmLogStore(resolve_llm_log_path())
            if llm_config_store is not None and llm_template_store is not None and llm_log_store is not None:
                llm_service = LlmService(
                    config_store=llm_config_store,
                    template_store=llm_template_store,
                    log_store=llm_log_store,
                )
        except Exception:
            LOGGER.exception("Failed to initialize audit LLM services")

        nonlocal ai_service
        ai_service = AuditAiService(
            repository,
            llm_service,
            max_events=settings.ai_report_max_events,
        )
        app.state.logger = logger
        app.state.audit_repository = repository
        app.state.audit_ai_service = ai_service
        app.state.audit_collector_url = settings.collector_url
        app.state.audit_collector_timeout_seconds = settings.collector_timeout_seconds
        app.state.audit_api_service_url = settings.api_service_url
        app.state.audit_api_timeout_seconds = settings.api_timeout_seconds
        app.state.audit_orders_service_url = settings.orders_service_url
        app.state.audit_account_service_url = settings.account_service_url
        if llm_config_store is not None:
            app.state.llm_config_store = llm_config_store
        if llm_template_store is not None:
            app.state.llm_template_store = llm_template_store
        if llm_log_store is not None:
            app.state.llm_log_store = llm_log_store
        if llm_service is not None:
            app.state.llm_service = llm_service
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

    app.include_router(router, prefix=settings.api_prefix)

    return app
