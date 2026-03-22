"""FastAPI application factory for Strategy Studio."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.audit import build_audit_reporter_from_env
from src.common.audit_logging import install_audit_log_handler
from src.common.audit_middleware import install_audit_http_middleware
from src.common.market_data.api import MarketDataServiceClient
from src.database.engine import AsyncEngine, create_async_engine
from src.database.settings import DatabaseSettings
from src.llm import (
    LlmLogStore,
    LlmPromptTemplateRepository,
    LlmPromptTemplateStore,
    LlmProviderConfigRepository,
    LlmProviderConfigStore,
    LlmService,
    default_prompt_templates,
    resolve_llm_log_path,
    resolve_llm_prompt_templates_path,
    resolve_llm_provider_config_path,
)
from src.redis_client.manager import RedisClientManager, RedisDependencyError
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.settings import RedisSettings
from src.server.middleware import RequestIdMiddleware

from .api import router
from .config import (
    StrategyStudioServiceSettings,
    load_strategy_studio_service_settings,
)
from .repository import (
    StrategyStudioBindingStore,
    StrategyStudioBindingRepository,
    StrategyStudioWorkflowTemplateStore,
    StrategyStudioWorkflowTemplateRepository,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowDefinitionRepository,
    StrategyStudioWorkflowRunStore,
    StrategyStudioWorkflowRunRepository,
    StrategyStudioWorkspaceRepository,
    StrategyStudioWorkspaceStore,
    resolve_strategy_studio_binding_path,
    resolve_strategy_studio_run_path,
    resolve_strategy_studio_template_path,
    resolve_strategy_studio_workflow_path,
    resolve_strategy_studio_workspace_path,
)
from .service import StrategyStudioService

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)
_TRUTHY = {"1", "true", "yes", "on"}


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    return "MARIADB_URL" in env


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("STRATEGY_STUDIO_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("REDIS_URL"))


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("Redis URL must include a valid redis:// host")
    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.path and parsed.path.strip("/"):
        settings.db = int(parsed.path.strip("/"))
    settings.use_ssl = parsed.scheme == "rediss"
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        value = values[-1] if values else ""
        lowered = key.strip().lower()
        bool_value = _parse_bool(value)
        if lowered in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        settings.extra_options[key] = value
    return settings


def create_app(
    settings: StrategyStudioServiceSettings | None = None,
) -> FastAPI:
    env_map: dict[str, str] = dict(os.environ)
    settings = settings or load_strategy_studio_service_settings(env_map)
    logging_config = build_logging_config(
        module_name="strategy_studio_service",
        app_name=settings.app_name,
        fallback_module_name="strategy_studio_service",
    )
    audit_reporter = build_audit_reporter_from_env(env_map, service="strategy_studio")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = setup_logging(logging_config)
        app.state.logger = logger

        if audit_reporter is not None:
            await audit_reporter.start()
            install_audit_log_handler(audit_reporter, service="strategy_studio")
        app.state.audit_reporter = audit_reporter

        database_engine: AsyncEngine | None = None
        workspace_repository: StrategyStudioWorkspaceRepository | None = None
        workflow_repository: StrategyStudioWorkflowDefinitionRepository | None = None
        binding_repository: StrategyStudioBindingRepository | None = None
        run_repository: StrategyStudioWorkflowRunRepository | None = None
        template_repository: StrategyStudioWorkflowTemplateRepository | None = None
        workspace_store: StrategyStudioWorkspaceStore | None = None
        workflow_store: StrategyStudioWorkflowDefinitionStore | None = None
        binding_store: StrategyStudioBindingStore | None = None
        run_store: StrategyStudioWorkflowRunStore | None = None
        template_store: StrategyStudioWorkflowTemplateStore | None = None
        redis_manager: RedisClientManager | None = None
        publisher: PubSubChannel | None = None
        llm_service: LlmService | None = None
        llm_config_store: LlmProviderConfigStore | None = None
        llm_template_store: LlmPromptTemplateStore | None = None
        llm_log_store: LlmLogStore | None = None
        market_data_client: MarketDataServiceClient | None = None
        try:
            if _should_auto_configure_database(env_map):
                try:
                    db_settings = DatabaseSettings.from_env(env=env_map)
                    database_engine = create_async_engine(db_settings)
                    workspace_repository = StrategyStudioWorkspaceRepository(
                        database_engine.session_factory()
                    )
                    workflow_repository = StrategyStudioWorkflowDefinitionRepository(
                        database_engine.session_factory()
                    )
                    binding_repository = StrategyStudioBindingRepository(
                        database_engine.session_factory()
                    )
                    run_repository = StrategyStudioWorkflowRunRepository(
                        database_engine.session_factory()
                    )
                    template_repository = StrategyStudioWorkflowTemplateRepository(
                        database_engine.session_factory()
                    )
                except Exception:
                    LOGGER.exception("Failed to initialize Strategy Studio database")

            workspace_store = StrategyStudioWorkspaceStore(
                resolve_strategy_studio_workspace_path(settings.workspace_path),
                repository=workspace_repository,
            )
            await workspace_store.initialize()
            workflow_store = StrategyStudioWorkflowDefinitionStore(
                resolve_strategy_studio_workflow_path(),
                repository=workflow_repository,
                workspace_store=workspace_store,
            )
            await workflow_store.initialize()
            binding_store = StrategyStudioBindingStore(
                resolve_strategy_studio_binding_path(),
                repository=binding_repository,
                workspace_store=workspace_store,
            )
            await binding_store.initialize(workflow_store)
            run_store = StrategyStudioWorkflowRunStore(
                resolve_strategy_studio_run_path(),
                repository=run_repository,
                workspace_store=workspace_store,
            )
            await run_store.initialize()
            template_store = StrategyStudioWorkflowTemplateStore(
                resolve_strategy_studio_template_path(settings.template_path),
                repository=template_repository,
                workflow_store=workflow_store,
            )
            await template_store.initialize()

            try:
                llm_config_repository = (
                    LlmProviderConfigRepository(workspace_repository.session_factory)
                    if workspace_repository is not None
                    else None
                )
                llm_template_repository = (
                    LlmPromptTemplateRepository(workspace_repository.session_factory)
                    if workspace_repository is not None
                    else None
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
                await llm_config_store.initialize()
                await llm_template_store.initialize()
                llm_log_store = LlmLogStore(resolve_llm_log_path())
                llm_service = LlmService(
                    config_store=llm_config_store,
                    template_store=llm_template_store,
                    log_store=llm_log_store,
                )
            except Exception:
                LOGGER.exception("Failed to initialize LLM service for Strategy Studio")

            if _should_auto_configure_redis(env_map):
                redis_url = (env_map.get("REDIS_URL") or "").strip()
                if redis_url:
                    try:
                        redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
                        await redis_manager.init_pool()
                        publisher = PubSubChannel(redis_manager)
                    except RedisDependencyError as exc:
                        raise RuntimeError("Redis dependency is unavailable for Strategy Studio") from exc
                    except Exception:
                        LOGGER.exception("Failed to initialize Strategy Studio Redis publisher")

            if settings.market_data_service_url:
                try:
                    market_data_client = MarketDataServiceClient(
                        settings.market_data_service_url,
                        timeout=settings.market_data_request_timeout,
                    )
                except Exception:
                    LOGGER.exception("Failed to initialize Strategy Studio market data client")

            service = StrategyStudioService(
                workspace_store=workspace_store,
                workflow_store=workflow_store,
                binding_store=binding_store,
                run_store=run_store,
                template_store=template_store,
                signal_channel=settings.signal_channel,
                stage_job_channel=settings.stage_job_channel,
                workflow_run_channel=settings.workflow_run_channel,
                market_data_service_url=settings.market_data_service_url,
                market_data_request_timeout=settings.market_data_request_timeout,
                publisher=publisher,
                llm_service=llm_service,
                audit_reporter=audit_reporter,
                market_data_client=market_data_client,
            )
            app.state.strategy_studio_service = service
            app.state.llm_config_store = llm_config_store
            app.state.llm_template_store = llm_template_store
            app.state.llm_log_store = llm_log_store
            yield
        finally:
            if market_data_client is not None:
                await market_data_client.aclose()
            if redis_manager is not None:
                await redis_manager.close()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            if database_engine is not None:
                await database_engine.dispose()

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
    install_audit_http_middleware(app, service="strategy_studio", reporter=audit_reporter)
    return app


app = create_app()
