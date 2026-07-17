"""FastAPI application factory for Strategy Studio."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, time, timedelta
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app_logging.environment import build_logging_config
from src.app_logging.setup import setup_logging
from src.common.audit import build_audit_reporter_from_env
from src.common.audit_logging import install_audit_log_handler
from src.common.audit_middleware import install_audit_http_middleware
from src.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
    stop_discovered_service_clients,
)
from src.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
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
    resolve_llm_log_path,
    resolve_llm_prompt_templates_path,
    resolve_llm_provider_config_path,
)
from src.redis_client.manager import RedisClientManager, RedisDependencyError
from src.redis_client.pubsub import PubSubChannel
from src.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
)
from src.redis_client.settings import RedisSettings
from src.server.middleware import RequestIdMiddleware
from src.server.notification_settings import NotificationDispatcher, NotificationSettingsManager
from src.server.notifications import NOTIFICATIONS_SCHEMA, NotificationManager, NotificationRepository
from src.server.routes.websocket import router as websocket_router
from src.server.websocket import RedisForwarderStatus, WebSocketHub, forward_redis_events
from src.shared.service_config import ServiceConfigResolver
from src.sim_service.repository import SimulationRepository
from src.sim_service.service import SimulationService

from .api import router
from .backtest_api import router as backtest_router
from .backtest_evaluation_repository import StudioBacktestAiEvaluationRepository
from .backtest_evaluation_service import StudioBacktestAiEvaluationService
from .backtest_repository import StudioBacktestRepository
from .backtest_runner import StudioBacktestRunner
from .cloud_credits import report_credit_terminal_failure
from .cloud_notifications import StudioCloudNotificationManager
from .config import (
    StrategyStudioServiceSettings,
    load_strategy_studio_service_settings,
)
from .research_api import router as research_router
from .research_repository import StudioResearchRepository
from .research_service import StudioResearchService
from .monte_carlo_api import router as monte_carlo_router
from .monte_carlo_repository import StudioMonteCarloRepository
from .monte_carlo_runner import StudioMonteCarloRunner
from .market_data_query_client import StudioMarketDataQueryClient
from .monte_carlo_schemas import StudioMonteCarloAnalysisCreateRequest
from .notification_channels import (
    STUDIO_NOTIFICATIONS_REDIS_CHANNEL,
    STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC,
)
from .notification_api import router as notification_router
from .repository import (
    StrategyStudioBindingStore,
    StrategyStudioBindingRepository,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowDefinitionRepository,
    StrategyStudioWorkflowRunStore,
    StrategyStudioWorkflowRunRepository,
)
from .service import StrategyStudioService
from .workflow_encryption import (
    CloudPlatformWorkflowEncryptionProvider,
    CloudPlatformWorkflowStorageCodec,
)
from .simulation_api import router as simulation_router
from .simulation_evaluation_repository import StudioSimulationAiEvaluationRepository
from .simulation_evaluation_service import StudioSimulationAiEvaluationService
from .simulation_repository import StudioSimulationRepository
from .simulation_runner import StudioSimulationRunner

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)

_WORKFLOW_RUN_CLEANUP_TIME_UTC = time(hour=0, minute=5, tzinfo=UTC)


def _workflow_run_cleanup_cutoff() -> datetime:
    now = datetime.now(UTC)
    return datetime.combine(now.date(), time.min, tzinfo=UTC)


def _next_workflow_run_cleanup_delay() -> float:
    now = datetime.now(UTC)
    next_run = datetime.combine(now.date(), _WORKFLOW_RUN_CLEANUP_TIME_UTC)
    if next_run <= now:
        next_run += timedelta(days=1)
    return max(1.0, (next_run - now).total_seconds())


async def _run_workflow_run_cleanup_loop(
    service: StrategyStudioService,
    *,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        cutoff = _workflow_run_cleanup_cutoff()
        try:
            deleted = await service.purge_workflow_runs_started_before(cutoff)
            if deleted:
                LOGGER.info(
                    "Purged %d Strategy Studio workflow run(s) before %s",
                    deleted,
                    cutoff.isoformat(),
                )
        except Exception:
            LOGGER.exception("Failed to purge old Strategy Studio workflow runs")
        delay = _next_workflow_run_cleanup_delay()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            continue
_TRUTHY = {"1", "true", "yes", "on"}


def _studio_websocket_allowed_topics(channels: tuple[str, ...]) -> tuple[str, ...]:
    topics = {item for item in channels if item}
    topics.add(STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC)
    return tuple(sorted(topics))


def _studio_redis_forward_channels(channels: tuple[str, ...]) -> tuple[str, ...]:
    redis_channels: set[str] = set()
    for item in channels:
        if not item:
            continue
        if item == STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC:
            redis_channels.add(STUDIO_NOTIFICATIONS_REDIS_CHANNEL)
        else:
            redis_channels.add(item)
    redis_channels.add(STUDIO_NOTIFICATIONS_REDIS_CHANNEL)
    return tuple(sorted(redis_channels))


def _studio_redis_channel_mappings() -> dict[str, str]:
    return {
        STUDIO_NOTIFICATIONS_REDIS_CHANNEL: STUDIO_NOTIFICATIONS_WEBSOCKET_TOPIC,
    }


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


def _require_database_engine(env: Mapping[str, str]) -> AsyncEngine:
    if not _should_auto_configure_database(env):
        raise RuntimeError("Strategy Studio service requires MARIADB_URL; JSON fallback has been removed")
    db_settings = DatabaseSettings.from_env(env=env)
    return create_async_engine(db_settings)


def _should_auto_configure_redis(settings: StrategyStudioServiceSettings, env: Mapping[str, str]) -> bool:
    raw = env.get("STRATEGY_STUDIO_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(settings.redis_url)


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
        if lowered == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if lowered == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
            continue
        if lowered == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s", value
                )
            continue
        if lowered == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value
    return settings


def _build_registration_metadata(
    settings: StrategyStudioServiceSettings,
) -> dict[str, str]:
    config_metadata = ServiceConfigMetadata(
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        ),
        redis=ServiceRedisConfig(
            channels={
                "signal": settings.signal_channel,
                "stage_job": settings.stage_job_channel,
                "workflow_run": settings.workflow_run_channel,
            }
        ),
    )
    extra_metadata: dict[str, str] = {}
    if settings.service_registry_restart_mode:
        extra_metadata["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        extra_metadata["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        extra_metadata["docker_host"] = settings.service_registry_docker_host
    return build_service_metadata(
        version=settings.version,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        config=config_metadata,
        extra_metadata=extra_metadata or None,
    )


def _load_strategy_studio_env() -> dict[str, str]:
    return dict(os.environ)


def _effective_coded_signal_execution_mode(
    settings: StrategyStudioServiceSettings,
    *,
    worker_mode: bool,
) -> str:
    mode = (settings.coded_signal_execution_mode or "in_process").strip().lower()
    if worker_mode and mode == "disabled":
        return "in_process"
    return mode


def create_app(
    settings: StrategyStudioServiceSettings | None = None,
) -> FastAPI:
    env_map = _load_strategy_studio_env()
    worker_mode = _parse_bool(env_map.get("STUDIO_SIMULATION_WORKER_MODE")) is True
    settings = settings or load_strategy_studio_service_settings(env_map)
    coded_signal_execution_mode = _effective_coded_signal_execution_mode(
        settings,
        worker_mode=worker_mode,
    )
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
        workflow_repository: StrategyStudioWorkflowDefinitionRepository | None = None
        binding_repository: StrategyStudioBindingRepository | None = None
        run_repository: StrategyStudioWorkflowRunRepository | None = None
        research_repository: StudioResearchRepository | None = None
        workflow_store: StrategyStudioWorkflowDefinitionStore | None = None
        binding_store: StrategyStudioBindingStore | None = None
        run_store: StrategyStudioWorkflowRunStore | None = None
        redis_manager: RedisClientManager | None = None
        publisher: PubSubChannel | None = None
        llm_service: LlmService | None = None
        llm_config_store: LlmProviderConfigStore | None = None
        llm_template_store: LlmPromptTemplateStore | None = None
        llm_log_store: LlmLogStore | None = None
        notification_dispatcher: NotificationDispatcher | None = None
        market_data_client: MarketDataServiceClient | None = None
        market_data_query_client: StudioMarketDataQueryClient | None = None
        registrar: ServiceRegistrar | None = None
        simulation_runner: StudioSimulationRunner | None = None
        monte_carlo_runner: StudioMonteCarloRunner | None = None
        client_bootstrap: DiscoveredServiceClientBootstrap | None = None
        client_bootstrap_task: asyncio.Task[None] | None = None
        websocket_forwarder_stop: asyncio.Event | None = None
        websocket_forwarder_task: asyncio.Task[None] | None = None
        workflow_run_cleanup_stop: asyncio.Event | None = None
        workflow_run_cleanup_task: asyncio.Task[None] | None = None
        try:
            database_engine = _require_database_engine(env_map)
            workflow_repository = StrategyStudioWorkflowDefinitionRepository(
                database_engine.session_factory()
            )
            binding_repository = StrategyStudioBindingRepository(
                database_engine.session_factory()
            )
            run_repository = StrategyStudioWorkflowRunRepository(
                database_engine.session_factory()
            )
            research_repository = StudioResearchRepository(database_engine.session_factory())
            notification_repository: NotificationRepository | None = None
            notification_settings = NotificationSettingsManager(
                module_definitions={
                    "strategy_studio.research": "Studio Research",
                    "strategy_studio.backtest": "Studio Backtest",
                    "strategy_studio.simulation": "Studio Simulation",
                    "research.crawl.completed": "Idea Crawl Completed",
                    "research.crawl.failed": "Idea Crawl Failed",
                    "research.collect.completed": "Idea Scheduled Crawl Completed",
                    "research.collect.failed": "Idea Scheduled Crawl Failed",
                    "research.evaluation.completed": "Idea Evaluation Completed",
                    "research.evaluation.failed": "Idea Evaluation Failed",
                    "research.workflow.completed": "Workflow Generation Completed",
                    "research.workflow.failed": "Workflow Generation Failed",
                    "backtest.run.finished": "Backtest Finished",
                    "simulation.run.finished": "Simulation Finished",
                },
                settings_path=None,
            )
            if settings.cloud_platform_url and settings.cloud_service_shared_secret:
                notification_manager: Any = StudioCloudNotificationManager(
                    platform_url=settings.cloud_platform_url,
                    service_secret=settings.cloud_service_shared_secret,
                    default_tenant_id=settings.default_tenant_id,
                    default_user_id=settings.default_owner_user_id,
                )
            else:
                notification_repository = NotificationRepository(database_engine.session_factory())
                notification_dispatcher = NotificationDispatcher(notification_settings)
                notification_manager = NotificationManager(
                    repository=notification_repository,
                    dispatcher=notification_dispatcher,
                )
            backtest_repository = StudioBacktestRepository(database_engine.session_factory())
            backtest_ai_evaluation_repository = StudioBacktestAiEvaluationRepository(database_engine.session_factory())
            simulation_repository = StudioSimulationRepository(database_engine.session_factory())
            simulation_ai_evaluation_repository = StudioSimulationAiEvaluationRepository(database_engine.session_factory())
            monte_carlo_repository = StudioMonteCarloRepository(database_engine.session_factory())
            asset_sim_repository = SimulationRepository(database_engine.session_factory())
            await research_repository.ensure_schema()
            if notification_repository is not None:
                await notification_repository.execute(NOTIFICATIONS_SCHEMA)
            await backtest_repository.ensure_schema()
            await backtest_ai_evaluation_repository.ensure_schema()
            await simulation_repository.ensure_schema()
            await simulation_ai_evaluation_repository.ensure_schema()
            await monte_carlo_repository.ensure_schema()
            await asset_sim_repository.ensure_compat_schema()
            workflow_encryption_provider: CloudPlatformWorkflowEncryptionProvider | None = None
            workflow_storage_codec = None
            if settings.cloud_platform_url and settings.cloud_service_shared_secret:
                workflow_encryption_provider = CloudPlatformWorkflowEncryptionProvider(
                    platform_base_url=settings.cloud_platform_url,
                    service_secret=settings.cloud_service_shared_secret,
                )
                workflow_storage_codec = CloudPlatformWorkflowStorageCodec(workflow_encryption_provider)
            workflow_store = StrategyStudioWorkflowDefinitionStore(
                repository=workflow_repository,
                workflow_encryption_settings_provider=workflow_encryption_provider,
                workflow_storage_codec=workflow_storage_codec,
            )
            await workflow_store.initialize()
            binding_store = StrategyStudioBindingStore(
                repository=binding_repository,
            )
            await binding_store.initialize(workflow_store)
            run_store = StrategyStudioWorkflowRunStore(
                repository=run_repository,
            )
            await run_store.initialize()
            try:
                llm_config_repository = (
                    LlmProviderConfigRepository(database_engine.session_factory())
                    if database_engine is not None
                    else None
                )
                llm_template_repository = (
                    LlmPromptTemplateRepository(database_engine.session_factory())
                    if database_engine is not None
                    else None
                )
                llm_config_store = LlmProviderConfigStore(
                    resolve_llm_provider_config_path(),
                    repository=llm_config_repository,
                )
                llm_template_store = LlmPromptTemplateStore(
                    resolve_llm_prompt_templates_path(),
                    repository=llm_template_repository,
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

            if _should_auto_configure_redis(settings, env_map):
                redis_url = (settings.redis_url or "").strip()
                if redis_url:
                    try:
                        redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
                        await redis_manager.init_pool()
                        publisher = PubSubChannel(redis_manager)
                        app.state.redis_publisher = publisher
                        if settings.service_registry_enabled and not worker_mode:
                            registrar = ServiceRegistrar(
                                redis_manager,
                                ServiceRegistrationConfig(
                                    name=settings.service_registry_name,
                                    registry_key=settings.service_registry_key,
                                    url=settings.service_registry_url,
                                    scheme=settings.service_registry_scheme,
                                    host=settings.service_registry_host,
                                    port=settings.service_registry_port,
                                    metadata=_build_registration_metadata(settings),
                                    heartbeat_interval=settings.service_registry_heartbeat,
                                ),
                                retry_attempts=settings.service_registry_registration_attempts,
                            )
                            await registrar.start()
                            app.state.service_registrar = registrar
                    except RedisDependencyError as exc:
                        raise RuntimeError("Redis dependency is unavailable for Strategy Studio") from exc
                    except Exception as exc:
                        raise RuntimeError(
                            "Strategy Studio Redis publisher is required for WebSocket task progress"
                        ) from exc
            if redis_manager is not None:
                websocket_forwarder_stop = asyncio.Event()
                websocket_forwarder_status = RedisForwarderStatus()
                app.state.websocket_forwarder_status = websocket_forwarder_status
                websocket_forwarder_task = asyncio.create_task(
                    forward_redis_events(
                        redis_manager,
                        app.state.websocket_hub,
                        _studio_redis_forward_channels(settings.websocket_channels),
                        stop_event=websocket_forwarder_stop,
                        status=websocket_forwarder_status,
                        channel_mappings=_studio_redis_channel_mappings(),
                    ),
                    name="strategy-studio-websocket-forwarder",
                )

            def _market_data_client_factory(
                resolver: ServiceConfigResolver,
            ) -> MarketDataServiceClient:
                endpoint = resolver.endpoint
                return MarketDataServiceClient(
                    "",
                    timeout=settings.market_data_request_timeout,
                    base_url_resolver=endpoint.resolve if endpoint is not None else None,
                )

            def _market_data_query_client_factory(
                resolver: ServiceConfigResolver,
            ) -> StudioMarketDataQueryClient:
                endpoint = resolver.endpoint
                return StudioMarketDataQueryClient(
                    "",
                    service_secret=settings.cloud_service_shared_secret or "",
                    timeout=settings.market_data_request_timeout,
                    redis_manager=redis_manager,
                    base_url_resolver=endpoint.resolve if endpoint is not None else None,
                )

            async def _bind_discovered_clients(
                discovery: object | None,
                clients: Mapping[str, object],
                _resolvers: Mapping[str, ServiceConfigResolver],
            ) -> None:
                nonlocal market_data_client, market_data_query_client
                candidate = clients.get("market_data_client")
                if isinstance(candidate, MarketDataServiceClient):
                    market_data_client = candidate
                    app.state.market_data_client = candidate
                    service_obj = getattr(app.state, "strategy_studio_service", None)
                    if isinstance(service_obj, StrategyStudioService):
                        service_obj.update_market_data_client(candidate)
                query_candidate = clients.get("market_data_query_client")
                if isinstance(query_candidate, StudioMarketDataQueryClient):
                    market_data_query_client = query_candidate
                    app.state.market_data_query_client = query_candidate
                    for state_attr in (
                        "strategy_studio_backtest_runner",
                        "strategy_studio_simulation_runner",
                    ):
                        runner = getattr(app.state, state_attr, None)
                        updater = getattr(runner, "update_market_data_query_client", None)
                        if callable(updater):
                            updater(query_candidate)
                    service_obj = getattr(app.state, "strategy_studio_service", None)
                    if isinstance(service_obj, StrategyStudioService):
                        service_obj.update_market_data_query_client(query_candidate)
                app.state.service_discovery = discovery

            client_bootstrap = DiscoveredServiceClientBootstrap(
                redis_manager=redis_manager,
                app_state=app.state,
                registry_key=settings.service_discovery_registry_key,
                enabled=settings.service_discovery_enabled,
                specs=(
                    DiscoveredServiceClientSpec(
                        service_name="market-data",
                        state_attr="market_data_client",
                        factory=_market_data_client_factory,
                        metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
                    ),
                    DiscoveredServiceClientSpec(
                        service_name="studio-market-data",
                        state_attr="market_data_query_client",
                        factory=_market_data_query_client_factory,
                        metadata_keys=("rest_base_url", "api_url", "url"),
                    ),
                ),
                on_update=_bind_discovered_clients,
                logger=LOGGER,
            )
            await client_bootstrap.ensure_once()
            if redis_manager is not None:
                client_bootstrap_task = asyncio.create_task(
                    client_bootstrap.run_forever(),
                    name="strategy-studio-discovery-clients",
                )

            service = StrategyStudioService(
                workflow_store=workflow_store,
                binding_store=binding_store,
                run_store=run_store,
                signal_channel=settings.signal_channel,
                stage_job_channel=settings.stage_job_channel,
                workflow_run_channel=settings.workflow_run_channel,
                market_data_service_url=None,
                market_data_request_timeout=settings.market_data_request_timeout,
                publisher=publisher,
                llm_service=llm_service,
                audit_reporter=audit_reporter,
                market_data_client=market_data_client,
                market_data_query_client=market_data_query_client,
                bundle_signature_key_id=settings.bundle_signature_key_id,
                bundle_signature_secret=settings.bundle_signature_secret,
                coded_signal_execution_mode=coded_signal_execution_mode,
                worker_pool_enabled=settings.worker_pool_enabled,
                worker_pool_container_count=settings.worker_pool_container_count,
                worker_pool_container_concurrency=settings.worker_pool_container_concurrency,
                worker_pool_base_url_template=settings.worker_pool_base_url_template,
                worker_pool_watchdog_url=settings.worker_pool_watchdog_url,
                worker_pool_watchdog_timeout=settings.worker_pool_watchdog_timeout,
                user_worker_concurrency=settings.user_worker_concurrency,
                admin_user_worker_concurrency=settings.admin_user_worker_concurrency,
                workflow_storage_codec=workflow_storage_codec,
            )
            app.state.strategy_studio_service = service
            workflow_run_cleanup_stop = asyncio.Event()
            workflow_run_cleanup_task = asyncio.create_task(
                _run_workflow_run_cleanup_loop(service, stop_event=workflow_run_cleanup_stop),
                name="strategy-studio-workflow-run-cleanup",
            )
            app.state.notifications = notification_manager
            app.state.notification_settings = notification_settings
            backtest_runner = StudioBacktestRunner(
                service,
                repository=backtest_repository,
                notification_manager=notification_manager,
                publisher=publisher,
                market_data_query_client=market_data_query_client,
            )
            await backtest_runner.initialize()
            app.state.strategy_studio_backtest_runner = backtest_runner
            monte_carlo_runner = StudioMonteCarloRunner(
                monte_carlo_repository,
                backtest_runner=backtest_runner,
                simulation_repository=simulation_repository,
            )
            app.state.strategy_studio_monte_carlo_runner = monte_carlo_runner
            async def _schedule_backtest_post_run_mc(run_id: str, request: Any) -> None:
                config = getattr(getattr(request, "post_run_analyses", None), "monte_carlo", None)
                if config is not None and not getattr(config, "enabled", True):
                    return
                stress = dict(getattr(config, "stress", {}) or {}) if config is not None else {}
                if not stress:
                    stress = {
                        "slippageTicks": [0, 1, 2, 4],
                        "commissionMultipliers": [1, 1.5, 2],
                        "fillFailureRates": [0, 0.02, 0.05],
                        "latencySeconds": [0, 5, 30],
                    }
                latest = await monte_carlo_repository.latest_for_source("backtest", run_id)
                if latest is None:
                    await monte_carlo_runner.create_analysis(
                        StudioMonteCarloAnalysisCreateRequest(
                            sourceType="backtest",
                            sourceRunId=run_id,
                            profile=getattr(config, "profile", "deployment_readiness"),
                            seed=getattr(config, "seed", 20260613),
                            iterationCount=getattr(config, "iteration_count", 2000),
                            methods=list(getattr(config, "methods", []) or []),
                            constraints=dict(getattr(config, "constraints", {}) or {}),
                            stress=stress,
                            positionSizing=dict(getattr(config, "position_sizing", {}) or {}),
                        )
                    )
                batch_id = getattr(request, "batch_id", None)
                if not batch_id:
                    return
                batch_runs = [item for item in backtest_runner.list_runs() if item.batch_id == batch_id]
                if not batch_runs:
                    return
                terminal_statuses = {"completed", "passed", "failed", "cancelled"}
                if any(item.status not in terminal_statuses for item in batch_runs):
                    return
                if len([item for item in batch_runs if item.status in {"completed", "passed"}]) < 2:
                    return
                latest_batch = await monte_carlo_repository.latest_for_source("backtest_batch", batch_id)
                if latest_batch is not None:
                    return
                await monte_carlo_runner.create_analysis(
                    StudioMonteCarloAnalysisCreateRequest(
                        sourceType="backtest_batch",
                        sourceRunId=batch_id,
                        profile="overfit_analysis",
                        seed=20260613,
                        iterationCount=1000,
                        methods=["parameter_plateau", "rolling_window", "combined_verdict"],
                    )
                )
            backtest_runner.set_completion_callback(_schedule_backtest_post_run_mc)
            async def _report_backtest_credit_terminal(run_id: str, request: Any, status: str, error: str | None) -> None:
                await report_credit_terminal_failure(
                    platform_url=settings.cloud_platform_url,
                    service_secret=settings.cloud_service_shared_secret,
                    worker_context=getattr(request, "worker_context", None),
                    status=status,
                    product="studio_backtest",
                    run_id=run_id,
                    error=error,
                )
            backtest_runner.set_credit_terminal_callback(_report_backtest_credit_terminal)
            simulation_runner = StudioSimulationRunner(
                service,
                simulation_repository,
                asset_simulation_service=SimulationService(repository=asset_sim_repository),
                backtest_runner=backtest_runner,
                monte_carlo_repository=monte_carlo_repository,
                notification_manager=notification_manager,
                publisher=publisher,
                market_data_query_client=market_data_query_client,
            )
            async def _report_simulation_credit_terminal(run_id: str, request: Any, status: str, error: str | None) -> None:
                await report_credit_terminal_failure(
                    platform_url=settings.cloud_platform_url,
                    service_secret=settings.cloud_service_shared_secret,
                    worker_context=getattr(request, "worker_context", None),
                    status=status,
                    product="studio_simulation",
                    run_id=run_id,
                    error=error,
                )
            simulation_runner.set_credit_terminal_callback(_report_simulation_credit_terminal)
            app.state.strategy_studio_simulation_runner = simulation_runner
            if not worker_mode:
                recovered_simulations = await simulation_runner.recover_interrupted_runs()
                if recovered_simulations:
                    logger.warning(
                        "Reconciled incomplete Strategy Studio simulation run(s) after service startup: %s",
                        ", ".join(recovered_simulations[:5]),
                    )
            app.state.strategy_studio_backtest_ai_evaluation_service = StudioBacktestAiEvaluationService(
                backtest_ai_evaluation_repository,
                runner=backtest_runner,
                llm_service=llm_service,
                monte_carlo_repository=monte_carlo_repository,
            )
            app.state.strategy_studio_simulation_ai_evaluation_service = StudioSimulationAiEvaluationService(
                simulation_ai_evaluation_repository,
                runner=app.state.strategy_studio_simulation_runner,
                llm_service=llm_service,
                monte_carlo_repository=monte_carlo_repository,
            )
            app.state.strategy_studio_research_service = StudioResearchService(
                research_repository,
                llm_service=llm_service,
                studio_service=service,
                publisher=publisher,
                notification_manager=notification_manager,
                tenant_id=settings.default_tenant_id,
                user_id=settings.default_owner_user_id,
                cloud_platform_url=settings.cloud_platform_url,
                cloud_service_shared_secret=settings.cloud_service_shared_secret,
            )
            if not worker_mode:
                await app.state.strategy_studio_research_service.resume_active_batch_run()
            app.state.llm_config_store = llm_config_store
            app.state.llm_template_store = llm_template_store
            app.state.llm_log_store = llm_log_store
            yield
        finally:
            if workflow_run_cleanup_stop is not None:
                workflow_run_cleanup_stop.set()
            if workflow_run_cleanup_task is not None:
                workflow_run_cleanup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await workflow_run_cleanup_task
            if websocket_forwarder_stop is not None:
                websocket_forwarder_stop.set()
            if websocket_forwarder_task is not None:
                websocket_forwarder_task.cancel()
                with suppress(asyncio.CancelledError):
                    await websocket_forwarder_task
            if monte_carlo_runner is not None:
                await monte_carlo_runner.aclose()
            backtest_runner = getattr(app.state, "strategy_studio_backtest_runner", None)
            if isinstance(backtest_runner, StudioBacktestRunner):
                await backtest_runner.aclose()
            if simulation_runner is not None:
                await simulation_runner.aclose()
            simulation_ai_evaluation_service = getattr(app.state, "strategy_studio_simulation_ai_evaluation_service", None)
            if isinstance(simulation_ai_evaluation_service, StudioSimulationAiEvaluationService):
                await simulation_ai_evaluation_service.aclose()
            if registrar is not None:
                await registrar.stop()
            await stop_discovered_service_clients(client_bootstrap_task, client_bootstrap)
            if redis_manager is not None:
                await redis_manager.close()
            if notification_dispatcher is not None:
                await notification_dispatcher.aclose()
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
    app.state.settings = settings
    app.state.auth_optional = bool(settings.websocket_auth_optional)
    app.state.anonymous_username = settings.default_owner_user_id
    app.state.anonymous_roles = ("strategy_studio",)
    app.state.websocket_hub = WebSocketHub(
        allowed_topics=_studio_websocket_allowed_topics(settings.websocket_channels)
    )
    app.include_router(router, prefix=settings.api_prefix)
    app.include_router(backtest_router, prefix=settings.api_prefix)
    app.include_router(simulation_router, prefix=settings.api_prefix)
    app.include_router(monte_carlo_router, prefix=settings.api_prefix)
    app.include_router(research_router, prefix=settings.api_prefix)
    app.include_router(notification_router, prefix=settings.api_prefix)
    app.include_router(websocket_router)
    app.include_router(websocket_router, prefix="/strategy-studio")
    install_audit_http_middleware(app, service="strategy_studio", reporter=audit_reporter)
    return app


app = create_app()
