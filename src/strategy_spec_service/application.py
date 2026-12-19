"""FastAPI application factory for the Strategy Spec service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient
from ati_shared_sdk.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
    stop_discovered_service_clients,
)
from ati_shared_sdk.common.discovery import ServiceInstance
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.workflow_storage_encryption import (
    CloudPlatformJsonStorageCodec,
    CloudPlatformWorkflowEncryptionProvider,
)
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
)
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.common.orders_api import OrderServiceClient
from ati_shared_sdk.common.risk_api import RiskServiceClient
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from ati_shared_sdk.common.env_shared import parse_env_file

from .api import router
from .reports_api import router as reports_router
from .local_llm import LocalLlmProviderStore, LocalLlmService
from .local_llm_api import router as local_llm_router
from .config import (
    StrategySpecServiceSettings,
    load_strategy_spec_service_settings,
)
from .repository import StrategySpecRepository
from .runtime_evaluation_repository import StrategySpecRuntimeEvaluationRepository
from .runtime_evaluation_service import StrategySpecRuntimeEvaluationService
from .service import StrategySpecService

__all__ = ["app", "create_app"]

LOGGER = logging.getLogger(__name__)
_TRUTHY = {"1", "true", "yes", "on"}
_DEFAULT_MARKET_DATA_RETRY_INTERVAL_SECONDS = 5.0
_DEFAULT_MARKET_DATA_SUBSCRIPTION_CHECK_SECONDS = 30.0


async def _resolve_bootstrapped_service(
    bootstrap: DiscoveredServiceClientBootstrap,
    service_name: str,
) -> ServiceInstance | None:
    """Resolve a service after giving deferred Redis discovery a chance to bind."""

    discovery = bootstrap.discovery
    if discovery is None:
        await bootstrap.ensure_once()
        discovery = bootstrap.discovery
    if discovery is None:
        return None
    return await discovery.get_service(service_name)


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def _should_auto_configure_redis(env: dict[str, str]) -> bool:
    raw = env.get("STRATEGY_SPEC_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return bool(env.get("REDIS_URL"))


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    return "MARIADB_URL" in env


def _load_strategy_spec_env() -> dict[str, str]:
    env_map: dict[str, str] = dict(os.environ)
    root_dir = Path(__file__).resolve().parents[2]
    candidate = root_dir / "config" / "strategy_spec_service.env"
    if candidate.exists():
        try:
            parsed = parse_env_file(candidate)
        except Exception:
            LOGGER.exception("Failed to parse Strategy Spec env file: %s", candidate)
        else:
            for key, value in parsed.items():
                if key not in env_map and value is not None:
                    env_map[key] = value
    return env_map


def _build_database_factory_from_env(
    env: Mapping[str, str],
) -> Callable[[], AsyncEngine] | None:
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover
        LOGGER.warning(
            "Failed to load Strategy Spec database settings from environment: %s",
            exc,
        )
        return None

    def factory() -> AsyncEngine:
        return create_async_engine(settings)

    return factory


def _redis_settings_from_url(url: str) -> RedisSettings:
    from urllib.parse import parse_qs, urlparse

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
                    "Invalid socket_connect_timeout value in REDIS_URL: %s",
                    value,
                )
            continue
        if lowered == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s",
                    value,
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
    settings: StrategySpecServiceSettings,
) -> dict[str, str]:
    config = ServiceConfigMetadata(
        rest=ServiceRestConfig(
            base_url=resolve_service_base_url(
                settings.service_registry_url,
                settings.service_registry_scheme,
                settings.service_registry_host,
                settings.service_registry_port,
            )
        ),
    )
    extra: dict[str, str] = {}
    if settings.service_registry_restart_mode:
        extra["restart_mode"] = settings.service_registry_restart_mode
    if settings.service_registry_docker_container:
        extra["docker_container"] = settings.service_registry_docker_container
    if settings.service_registry_docker_host:
        extra["docker_host"] = settings.service_registry_docker_host
    return build_service_metadata(
        version=settings.version,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        config=config,
        extra_metadata=extra or None,
    )


def create_app(
    settings: StrategySpecServiceSettings | None = None,
    *,
    report_replay_engine=None,
) -> FastAPI:
    env_map = _load_strategy_spec_env()
    settings = settings or load_strategy_spec_service_settings(env_map)
    logging_config = build_logging_config(
        module_name="strategy_spec_service",
        app_name=settings.app_name,
        fallback_module_name="strategy_spec_service",
    )
    audit_reporter = build_audit_reporter_from_env(
        env_map, service="strategy_spec",
        discovery_provider=lambda: getattr(app.state, "service_discovery", None),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = setup_logging(logging_config)
        app.state.logger = logger
        app.state.settings = settings
        app.state.redis_manager = None
        app.state.redis_client = None
        app.state.service_registrar = None
        app.state.service_discovery = None
        app.state.orders_client = None
        app.state.risk_client = None
        app.state.redis_publisher = None
        app.state.strategy_spec_service = None
        app.state.strategy_spec_repository = None
        app.state.readiness_signals = None
        app.state.strategy_spec_runtime_evaluation_service = None
        app.state.combination_refresh_service = None
        app.state.screener_execution = None
        app.state.resume_pending_llm_evaluations_task = None
        app.state.llm_service = None
        app.state.local_llm_service = None
        app.state.resume_running_deployments_task = None
        app.state.market_data_subscription_sync_task = None
        app.state.risk_spec_runtime_sync_task = None

        if audit_reporter is not None:
            await audit_reporter.start()
        app.state.audit_reporter = audit_reporter

        database_engine: AsyncEngine | None = None
        repository: StrategySpecRepository | None = None
        runtime_evaluation_repository: StrategySpecRuntimeEvaluationRepository | None = None
        local_llm_service: LocalLlmService | None = None
        if _should_auto_configure_database(env_map):
            auto_factory = _build_database_factory_from_env(env_map)
            if auto_factory is not None:
                database_engine = auto_factory()
                app.state.database_engine = database_engine
                bundle_encryption_provider: CloudPlatformWorkflowEncryptionProvider | None = None
                bundle_storage_codec = None
                if settings.cloud_base_url and settings.cloud_service_shared_secret:
                    bundle_encryption_provider = CloudPlatformWorkflowEncryptionProvider(
                        platform_base_url=settings.cloud_base_url,
                        service_secret=settings.cloud_service_shared_secret,
                    )
                    bundle_storage_codec = CloudPlatformJsonStorageCodec(bundle_encryption_provider)
                repository = StrategySpecRepository(
                    database_engine.session_factory(),
                    bundle_encryption_settings_provider=bundle_encryption_provider,
                    bundle_storage_codec=bundle_storage_codec,
                )
                await repository.ensure_compat_schema()
                app.state.strategy_spec_repository = repository
                runtime_evaluation_repository = StrategySpecRuntimeEvaluationRepository(
                    database_engine.session_factory()
                )
                await runtime_evaluation_repository.ensure_schema()
                from .combination_reports import CombinationReports
                await CombinationReports(repository).ensure_schema()
                from .screener_bindings import ScreenerBindings
                await ScreenerBindings(repository).ensure_schema()
                from .screener_execution_store import ExecutionStore
                await ExecutionStore(repository).ensure_schema()
                local_llm_service = LocalLlmService(
                    LocalLlmProviderStore(
                        database_engine.session_factory(),
                        encryption_secret=settings.bundle_signature_secret,
                    )
                )
                app.state.local_llm_service = local_llm_service
                app.state.llm_service = local_llm_service

        redis_manager: RedisClientManager | None = None
        redis_publisher: PubSubChannel | None = None
        registrar: ServiceRegistrar | None = None
        if _should_auto_configure_redis(env_map):
            redis_url = (env_map.get("REDIS_URL") or "").strip()
            if redis_url:
                try:
                    redis_manager = RedisClientManager(_redis_settings_from_url(redis_url))
                    await redis_manager.init_pool()
                    redis_publisher = PubSubChannel(redis_manager)
                    app.state.redis_manager = redis_manager
                    app.state.redis_client = await redis_manager.get_client()
                    app.state.redis_publisher = redis_publisher
                except RedisDependencyError:
                    LOGGER.exception(
                        "Redis dependency is unavailable for Strategy Spec service"
                    )
                    app.state.redis_manager = redis_manager
                except Exception:
                    LOGGER.exception(
                        "Failed to initialise Strategy Spec Redis client"
                    )
                    app.state.redis_manager = redis_manager
        deployment_changes = None
        report_changes = None
        if redis_manager is not None and repository is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            deployment_changes = ChangeSignals(redis_manager)
            repository.signals = deployment_changes
            app.state.readiness_signals = deployment_changes
        if redis_manager is not None and settings.service_registry_enabled:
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
            try:
                await registrar.start()
                app.state.service_registrar = registrar
            except Exception:
                LOGGER.exception("Failed to start Strategy Spec service registrar")
                registrar = None

        orders_client: OrderServiceClient | None = None
        risk_client: RiskServiceClient | None = None
        market_data_client: MarketDataServiceClient | None = None
        market_data_subscription_sync_on_bind_completed = False
        broker_capability_client: BrokerRunnerClient | None = None

        def _orders_client_factory(resolver: ServiceConfigResolver) -> OrderServiceClient:
            client = OrderServiceClient(
                settings.orders_service_url or "",
                timeout=settings.orders_request_timeout,
            )
            endpoint = resolver.endpoint
            if endpoint is not None:
                client.set_base_url_resolver(endpoint.resolve)
            return client

        def _risk_client_factory(resolver: ServiceConfigResolver) -> RiskServiceClient:
            endpoint = resolver.endpoint
            return RiskServiceClient(
                settings.risk_service_url or "",
                timeout=settings.risk_request_timeout,
                base_url_resolver=endpoint.resolve if endpoint is not None else None,
            )

        def _market_data_client_factory(
            resolver: ServiceConfigResolver,
        ) -> MarketDataServiceClient:
            endpoint = resolver.endpoint
            return MarketDataServiceClient(
                settings.market_data_service_url or "",
                timeout=settings.market_data_request_timeout,
                base_url_resolver=endpoint.resolve if endpoint is not None else None,
            )

        discovery_clients_ready: asyncio.Event | None = (
            asyncio.Event() if redis_manager is not None else None
        )

        async def _bind_discovered_clients(
            discovery: object | None,
            clients: Mapping[str, object],
            _resolvers: Mapping[str, ServiceConfigResolver],
        ) -> None:
            nonlocal redis_publisher, orders_client, risk_client, market_data_client
            nonlocal market_data_subscription_sync_on_bind_completed
            orders_candidate = clients.get("orders_client")
            risk_candidate = clients.get("risk_client")
            market_candidate = clients.get("market_data_client")
            if isinstance(orders_candidate, OrderServiceClient):
                orders_client = orders_candidate
                app.state.orders_client = orders_candidate
            if isinstance(risk_candidate, RiskServiceClient):
                risk_client = risk_candidate
                app.state.risk_client = risk_candidate
            if isinstance(market_candidate, MarketDataServiceClient):
                market_data_client = market_candidate
                app.state.market_data_client = market_candidate
            if redis_manager is not None and redis_publisher is None:
                redis_publisher = PubSubChannel(redis_manager)
                app.state.redis_publisher = redis_publisher
            app.state.service_discovery = discovery
            app.state.strategy_spec_service.update_runtime_clients(
                orders_client=orders_client,
                risk_client=risk_client,
                market_data_client=market_data_client,
                event_publisher=redis_publisher,
            )
            if discovery_clients_ready is not None and not discovery_clients_ready.is_set():
                discovery_clients_ready.set()
            # Discovery refreshes bindings on its retry cadence even when the
            # already-bound client has not changed.  A full subscription
            # snapshot here would turn that housekeeping loop into polling of
            # market-data.  Bootstrap the running deployments once; normal
            # subscription lifecycle actions handle later recovery.
            if (
                market_data_client is not None
                and not market_data_subscription_sync_on_bind_completed
            ):
                market_data_subscription_sync_on_bind_completed = True
                try:
                    await app.state.strategy_spec_service.synchronize_running_market_data_subscriptions()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception(
                        "Failed to synchronize Strategy Spec market-data subscriptions"
                    )

        client_bootstrap = DiscoveredServiceClientBootstrap(
            redis_manager=redis_manager,
            app_state=app.state,
            registry_key=settings.service_discovery_registry_key,
            enabled=settings.service_discovery_enabled,
            retry_interval=max(
                _DEFAULT_MARKET_DATA_RETRY_INTERVAL_SECONDS,
                float(settings.runtime_heartbeat_interval_seconds),
            ),
            specs=(
                DiscoveredServiceClientSpec(
                    service_name="orders",
                    state_attr="orders_client",
                    factory=_orders_client_factory,
                    explicit_base_url=settings.orders_service_url,
                ),
                DiscoveredServiceClientSpec(
                    service_name="risk",
                    state_attr="risk_client",
                    factory=_risk_client_factory,
                    explicit_base_url=settings.risk_service_url,
                ),
                DiscoveredServiceClientSpec(
                    service_name="market-data",
                    state_attr="market_data_client",
                    factory=_market_data_client_factory,
                    explicit_base_url=settings.market_data_service_url,
                    metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
                ),
            ),
            on_update=_bind_discovered_clients,
            logger=LOGGER,
        )
        app.state.service_discovery = None
        app.state.orders_client = None
        app.state.risk_client = None
        app.state.market_data_client = None

        async def _resolve_broker_service(service_name: str) -> ServiceInstance | None:
            return await _resolve_bootstrapped_service(
                client_bootstrap,
                service_name,
            )

        broker_config_resolver = ServiceConfigResolver(
            "broker-runner",
            resolver=_resolve_broker_service,
            explicit_base_url=os.environ.get("BROKER_RUNNER_SERVICE_URL"),
            metadata_keys=("broker_runner_base_url", "rest_base_url", "api_url", "url"),
        )
        broker_capability_client = BrokerRunnerClient(
            broker_config_resolver,
            redis_manager=redis_manager,
            timeout=5.0,
        )

        async def _broker_capability_provider() -> tuple[str, Mapping[str, object]]:
            assert broker_capability_client is not None
            manifest = await broker_capability_client.get_manifest()
            adapter_id = str(manifest.get("adapter_id") or "").strip()
            capabilities = manifest.get("capabilities")
            if not adapter_id or not isinstance(capabilities, Mapping):
                raise RuntimeError("broker manifest capabilities are unavailable")
            return adapter_id, capabilities

        async def _broker_contract_qualifier(
            contract: Mapping[str, object],
        ) -> Mapping[str, object]:
            assert broker_capability_client is not None
            qualified = await broker_capability_client.qualify_contract(contract)
            if not isinstance(qualified, Mapping):
                raise RuntimeError("broker contract qualification returned no identity")
            return qualified

        broker_capability_provider = _broker_capability_provider
        app.state.broker_capability_client = broker_capability_client

        app.state.strategy_spec_service = StrategySpecService(
            repository=repository,
            cloud_base_url=settings.cloud_base_url,
            orders_client=orders_client,
            risk_client=risk_client,
            market_data_client=market_data_client,
            redis_manager=redis_manager,
            event_publisher=redis_publisher,
            runtime_evaluation_repository=runtime_evaluation_repository,
            runtime_heartbeat_interval_seconds=settings.runtime_heartbeat_interval_seconds,
            bundle_signature_key_id=settings.bundle_signature_key_id,
            bundle_signature_secret=settings.bundle_signature_secret,
            require_bundle_signature=settings.require_bundle_signature,
            ml_bundle_signature_key_id=settings.ml_bundle_signature_key_id,
            ml_bundle_signature_secret=settings.ml_bundle_signature_secret,
            require_ml_bundle_signature=settings.require_ml_bundle_signature,
            ml_inference_runtime_url=settings.ml_inference_runtime_url,
            ml_inference_runtime_timeout=settings.ml_inference_runtime_timeout,
            ml_observation_signing_key_id=(
                settings.ml_observation_signing_key_id
            ),
            ml_observation_signing_secret=(
                settings.ml_observation_signing_secret
            ),
            broker_capability_provider=broker_capability_provider,
            broker_contract_qualifier=_broker_contract_qualifier,
            agent_decision_executor=(
                local_llm_service.run_agent_decision
                if local_llm_service is not None
                else None
            ),
            agent_provider_status_provider=(
                local_llm_service.provider
                if local_llm_service is not None
                else None
            ),
        )
        await client_bootstrap.ensure_once()
        app.state.strategy_spec_discovery_client_bootstrap = client_bootstrap
        if redis_manager is not None and discovery_clients_ready is not None:
            app.state.strategy_spec_discovery_clients_task = asyncio.create_task(
                client_bootstrap.run_forever(),
                name="strategy-spec-discovery-clients",
            )
            if client_bootstrap.discovery is not None:
                discovery_clients_ready.set()
            try:
                await asyncio.wait_for(discovery_clients_ready.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                LOGGER.warning(
                    "Strategy Spec service discovery clients were not ready before deployment resume"
                )

        if runtime_evaluation_repository is not None:
            app.state.strategy_spec_runtime_evaluation_service = (
                StrategySpecRuntimeEvaluationService(
                    runtime_evaluation_repository,
                    spec_service=app.state.strategy_spec_service,
                    llm_service=local_llm_service,
                    on_report_updated=app.state.strategy_spec_service.publish_report_update,
                )
            )
        if repository is not None:
            from ati_shared_sdk.common.screeners_api import ScreenersServiceClient
            from .combination_refresh import CombinationRefreshService
            from .combination_engine import create_report_replay_engine

            async def _resolve_report_screeners():
                discovery = getattr(app.state, "service_discovery", None)
                if discovery is None:
                    return None
                return (await ServiceConfigResolver("screeners", discovery=discovery).resolve()).base_url

            app.state.screeners_client = ScreenersServiceClient(base_url_resolver=_resolve_report_screeners)
            from .screener_execution import ScreenerExecution
            from .screener_execution_native import NativeScreenerExecution
            from .combination_calendar import CashEquityCalendar
            screener_calendar = CashEquityCalendar()
            app.state.screener_execution = ScreenerExecution(repository,
                NativeScreenerExecution(app.state.strategy_spec_service,app.state.screeners_client,
                    broker_capability_client,calendar=screener_calendar,
                    fee_profile_id=env_map.get('SCREENER_EXECUTION_FEE_PROFILE_ID','fee_profile.ibkr_default.v2')),
                signals=deployment_changes,calendar=screener_calendar)
            app.state.screener_execution.start()
            engine = report_replay_engine or create_report_replay_engine(
                workflow_builder=app.state.strategy_spec_service._build_workflow_definition,
                market_data_client_provider=lambda: getattr(app.state, "market_data_client", None),
            )
            async def publish_combination_update(combo_id, kind):
                # Push the committed snapshot, not an invalidation that makes every
                # browser refetch all combinations for every historical day.
                from .combination_reports import CombinationReports
                from .combination_updates import publish_combination_snapshot
                await publish_combination_snapshot(
                    CombinationReports(repository, app.state.strategy_spec_service,
                        screeners_client=app.state.screeners_client,
                        refresh_service=report_refresh),
                    app.state.strategy_spec_service.publish_report_update,
                    combo_id, kind)

            if redis_manager is not None:
                report_changes = ChangeSignals(
                    redis_manager, listen_keys=(f"{settings.service_discovery_registry_key}:changes",)
                )
            report_refresh = CombinationRefreshService(
                repository, screeners_client=app.state.screeners_client, engine=engine,
                on_updated=publish_combination_update, signals=report_changes,
            )
            from .combination_instruments import ReplayInstrumentReferences
            report_refresh.instrument_references = ReplayInstrumentReferences(broker_capability_client)
            await report_refresh.jobs.ensure_schema()
            app.state.combination_refresh_service = report_refresh
            report_refresh.start()
            from .report_optimization_repository import OptimizationRepository
            from .report_optimization import ReportOptimizationService
            optimization_repository = OptimizationRepository(repository.session_factory,
                storage_codec=repository._bundle_storage_codec,
                encryption_settings_provider=repository._bundle_encryption_settings_provider,
                publish_update=app.state.strategy_spec_service.publish_report_update)
            await optimization_repository.ensure_schema()
            app.state.report_optimization_service = ReportOptimizationService(
                optimization_repository, repository, app.state.strategy_spec_service,
                getattr(app.state, "orders_client", None))
            app.state.report_optimization_service.loop.broker = broker_capability_client
            app.state.report_optimization_service.loop.start()
            app.state.strategy_spec_service.start_one_shot_candidate_consumer()

            async def _warm_package_list_cache() -> None:
                try:
                    await app.state.strategy_spec_service.list_packages()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Failed to warm Strategy Spec package list cache")

            app.state.strategy_spec_package_cache_warm_task = asyncio.create_task(
                _warm_package_list_cache(),
                name="strategy-spec-package-cache-warm",
            )

            async def _resume_running_deployments() -> None:
                try:
                    await app.state.strategy_spec_service.resume_running_deployments()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Failed to resume Strategy Spec running deployments")

            app.state.resume_running_deployments_task = asyncio.create_task(
                _resume_running_deployments()
            )

            async def _synchronize_market_data_subscriptions() -> None:
                spec_service = app.state.strategy_spec_service
                while True:
                    delay = await spec_service.seconds_until_next_market_data_subscription_check(
                        default_delay_seconds=_DEFAULT_MARKET_DATA_SUBSCRIPTION_CHECK_SECONDS,
                        min_delay_seconds=1.0,
                        max_delay_seconds=900.0,
                    )
                    await asyncio.sleep(delay)
                    try:
                        await spec_service.synchronize_running_market_data_subscriptions()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        LOGGER.exception(
                            "Failed periodic Strategy Spec market-data subscription synchronization"
                        )

            # Backend-owned, timeframe-aware checks recover missing/stale
            # subscriptions and publish runtime updates. The browser continues
            # to consume pushes and does not poll business endpoints.
            app.state.market_data_subscription_sync_task = asyncio.create_task(
                _synchronize_market_data_subscriptions(),
                name="strategy-spec-market-data-subscription-sync",
            )
        conditional_tasks = []
        copilot_signals = None
        live_entry = None
        current_prices = None
        if redis_manager is not None and repository is not None:
            from .copilot_conditional import (
                abandon_live_entry, consume_current_price, consume_latest_price, listen_confirmed_bars,
                restore_automated_entries, restore_manual_price_watches, sweep_conditional_expiry, _now,
            )
            from .copilot_current_price import CurrentPriceMonitor
            from .copilot_live_entry import LiveEntryMonitor

            conditional_service = app.state.strategy_spec_service
            live_entry = LiveEntryMonitor(broker_capability_client, conditional_service._ensure_market_data_client, _now,
                partial(consume_latest_price, conditional_service), partial(abandon_live_entry, conditional_service))
            conditional_service.copilot_live_entry = live_entry
            ready = asyncio.Event()
            app.state.copilot_conditional_listener_ready = ready
            from .copilot_automation import Automation
            from src.copilot_conditional_events import CHANGE_STREAM
            copilot_signals = ChangeSignals(redis_manager, key=CHANGE_STREAM)
            automation = Automation(conditional_service, broker_capability_client, signals=copilot_signals)
            conditional_service.copilot_automation = automation
            def observe_copilot_price(identity, previous, quote):
                automation.observed_price(identity, previous, quote)
                live_entry.observe(identity, quote)

            current_prices = CurrentPriceMonitor(
                _now, partial(consume_current_price, conditional_service), observe_copilot_price,
            )
            conditional_service.copilot_current_prices = current_prices
            await restore_automated_entries(conditional_service)
            await restore_manual_price_watches(conditional_service)
            conditional_tasks = [
                asyncio.create_task(automation.run(), name="copilot-automation"),
                asyncio.create_task(automation.listen_run_changes(), name="copilot-automation-run-events"),
                asyncio.create_task(current_prices.listen(redis_manager), name="copilot-current-price"),
                asyncio.create_task(listen_confirmed_bars(app.state.strategy_spec_service, redis_manager, ready),
                                    name="copilot-conditional-confirmed-bars"),
                asyncio.create_task(sweep_conditional_expiry(app.state.strategy_spec_service),
                                    name="copilot-conditional-expiry"),
            ]
        try:
            yield
        finally:
            for task in conditional_tasks:
                task.cancel()
            if conditional_tasks:
                await asyncio.gather(*conditional_tasks, return_exceptions=True)
            if copilot_signals is not None:
                await copilot_signals.close()
            if current_prices is not None:
                await current_prices.close()
            if live_entry is not None:
                await live_entry.close()

        screener_execution = getattr(app.state,'screener_execution',None)
        if screener_execution is not None:
            await screener_execution.close()
        report_refresh = getattr(app.state, "combination_refresh_service", None)
        if report_refresh is not None:
            await report_refresh.stop()
        if report_changes is not None:
            await report_changes.close()
        warm_task = getattr(app.state, "strategy_spec_package_cache_warm_task", None)
        if isinstance(warm_task, asyncio.Task):
            if not warm_task.done():
                warm_task.cancel()
            try:
                await warm_task
            except asyncio.CancelledError:
                pass
        resume_task = getattr(app.state, "resume_running_deployments_task", None)
        if isinstance(resume_task, asyncio.Task):
            if not resume_task.done():
                resume_task.cancel()
            try:
                await resume_task
            except asyncio.CancelledError:
                pass
        resume_llm_task = getattr(
            app.state,
            "resume_pending_llm_evaluations_task",
            None,
        )
        if isinstance(resume_llm_task, asyncio.Task):
            if not resume_llm_task.done():
                resume_llm_task.cancel()
            try:
                await resume_llm_task
            except asyncio.CancelledError:
                pass
        evaluation_service = getattr(
            app.state,
            "strategy_spec_runtime_evaluation_service",
            None,
        )
        if isinstance(evaluation_service, StrategySpecRuntimeEvaluationService):
            await evaluation_service.shutdown()
        sync_task = getattr(app.state, "market_data_subscription_sync_task", None)
        if isinstance(sync_task, asyncio.Task):
            if not sync_task.done():
                sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
        risk_sync_task = getattr(app.state, "risk_spec_runtime_sync_task", None)
        if isinstance(risk_sync_task, asyncio.Task):
            if not risk_sync_task.done():
                risk_sync_task.cancel()
            try:
                await risk_sync_task
            except asyncio.CancelledError:
                pass
        service = getattr(app.state, "strategy_spec_service", None)
        if isinstance(service, StrategySpecService):
            await service.shutdown()
        discovery_clients_task = getattr(app.state, "strategy_spec_discovery_clients_task", None)
        discovery_bootstrap = getattr(
            app.state,
            "strategy_spec_discovery_client_bootstrap",
            None,
        )
        await stop_discovered_service_clients(
            discovery_clients_task if isinstance(discovery_clients_task, asyncio.Task) else None,
            discovery_bootstrap
            if isinstance(discovery_bootstrap, DiscoveredServiceClientBootstrap)
            else None,
        )
        if registrar is not None:
            try:
                await registrar.stop()
            except Exception:
                LOGGER.exception("Failed to unregister Strategy Spec service from Redis")
        if audit_reporter is not None:
            await audit_reporter.aclose()
        optimization = getattr(app.state,"report_optimization_service",None)
        if optimization is not None:
            await optimization.loop.close()
        if deployment_changes is not None:
            await deployment_changes.close()
        if broker_capability_client is not None:
            await broker_capability_client.close()
        if redis_manager is not None:
            await redis_manager.close()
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
    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    install_audit_http_middleware(app, service="strategy_spec", reporter=audit_reporter)
    from .gateway_auth import install_gateway_authentication
    install_gateway_authentication(app, secret=env_map.get("JWT_SECRET"))
    app.include_router(router)
    app.include_router(reports_router)
    from .screener_bindings import router as screener_bindings_router
    app.include_router(screener_bindings_router)
    from .report_optimization_api import router as optimization_router
    app.include_router(optimization_router)
    app.include_router(local_llm_router)
    from .copilot_adoption import router as copilot_adoption_router
    app.include_router(copilot_adoption_router)
    # Import registers the distinct conditional routes on the same owned router.
    from .copilot_conditional import router as copilot_plans_router
    app.include_router(copilot_plans_router)
    from .copilot_automation_api import router as copilot_automation_router
    app.include_router(copilot_automation_router)
    return app


app = create_app()

