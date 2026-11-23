"""FastAPI application factory for the Risk service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from urllib.parse import parse_qs, urlparse
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ati_shared_sdk.common.market_data.api import MarketDataServiceUnavailable
from ati_shared_sdk.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
    stop_discovered_service_clients,
)
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from ati_shared_sdk.redis_client.manager import RedisDependencyError
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.common.account_api import (
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
)
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.market import OptionMarketClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.risk.config import load_risk_settings
from ati_shared_sdk.common.risk.engine import RiskEngine
from ati_shared_sdk.common.risk.repository import RiskRuleRepository
from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient
from ati_shared_sdk.shared import ServiceConfigResolver
from .config import (
    RiskServiceSettings,
    load_risk_example_defaults,
    load_risk_service_settings,
)
from .resources import RiskServiceResources
from .exposure_repository import ExposureRepository
from .exposure_service import ExposureService
from .exposure_activation import AccountAdmissionActivation, AccountAdmissionPolicies
from .options_protection import OptionProtectionRepository
from .options_guardian import OptionGuardian
from .options_entry_policies import OptionEntryPolicies
from .options_entry_service import OptionEntryService
from .routes import include_routes
from .service import RiskService
from .session_calendar import BrokerSessionCalendar
from .spec_runtime import SpecEEStateStore, SpecRiskRuntimeRegistry
from .spec_runtime_client import SpecRuntimeClient
from .state import RiskStateStore
from .global_state import GlobalRiskRuntime
from ati_shared_sdk.common.orders_api import OrderServiceClient
from .subscribers import RiskDataMonitor

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)


_TRUTHY = {"1", "true", "yes", "on"}
_MARKET_DATA_OWNER_ID = "risk-service"


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    raw = env.get("RISK_AUTO_CONFIGURE_DATABASE")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "MARIADB_URL" in env


def _build_database_factory_from_env(env: Mapping[str, str]) -> Callable[[], AsyncEngine] | None:
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None

    def factory() -> AsyncEngine:
        return create_async_engine(settings)

    return factory


def _build_registration_metadata(settings: RiskServiceSettings) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry_url,
            settings.service_registry_scheme,
            settings.service_registry_host,
            settings.service_registry_port,
        )
    )
    redis_config = ServiceRedisConfig(
        channels={
            "alerts": settings.alerts_channel,
            "metrics": settings.metrics_channel,
        },
    )
    config_metadata = ServiceConfigMetadata(rest=rest_config, redis=redis_config)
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


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalised = value.strip().lower()
    if normalised in _TRUTHY:
        return True
    if normalised in {"0", "false", "no", "off"}:
        return False
    return None


def _redis_settings_from_url(url: str) -> RedisSettings:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"}:
        raise ValueError("Redis URL must use redis:// or rediss:// scheme")
    if not parsed.hostname:
        raise ValueError("Redis URL must include a hostname")

    settings = RedisSettings()
    settings.host = parsed.hostname
    if parsed.port:
        settings.port = parsed.port
    if parsed.password:
        settings.password = parsed.password
    if parsed.username and parsed.password:
        settings.extra_options["username"] = parsed.username
    if parsed.path and parsed.path.strip("/"):
        db_segment = parsed.path.strip("/")
        try:
            settings.db = int(db_segment)
        except ValueError as exc:
            raise ValueError("Redis URL database must be an integer") from exc

    settings.use_ssl = parsed.scheme == "rediss"

    query = parse_qs(parsed.query, keep_blank_values=True)
    for raw_key, raw_values in query.items():
        if not raw_key:
            continue
        value = raw_values[-1] if raw_values else ""
        key = raw_key.strip()
        normalized = key.lower()
        bool_value = _parse_bool(value)
        if normalized in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if normalized == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
            continue
        if normalized == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if normalized == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s", value
                )
            continue
        if normalized == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value

    return settings


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("RISK_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "RISK_REDIS_URL" in env or "REDIS_URL" in env


def _auto_configure_redis_manager(
    resources: RiskServiceResources, env: Mapping[str, str]
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("RISK_REDIS_URL") or env.get("REDIS_URL")
    if not redis_url:
        return

    redis_url = redis_url.strip()
    if not redis_url:
        return

    try:
        settings = _redis_settings_from_url(redis_url)
    except ValueError as exc:
        LOGGER.warning("Skipping Redis auto-configuration: %s", exc)
        return

    resources.redis_manager = RedisClientManager(settings)
    LOGGER.info("Configured RedisClientManager from %s", redis_url)


def _build_market_data_throttles(
    settings: RiskServiceSettings,
) -> dict[str, float | None]:
    throttles: dict[str, float | None] = {}
    if settings.market_data_dom_throttle_seconds is not None:
        throttles["dom"] = settings.market_data_dom_throttle_seconds
    if settings.market_data_ticker_throttle_seconds is not None:
        throttles["ticker"] = settings.market_data_ticker_throttle_seconds
    if settings.market_data_bar_throttle_seconds is not None:
        throttles["bar"] = settings.market_data_bar_throttle_seconds
    return throttles


def _rule_metadata_factory(
    symbol: str, timeframe: str | None, rule_ids: frozenset[str]
) -> Mapping[str, str]:
    return {
        "origin": "risk-rules",
        "rule_count": str(len(rule_ids)),
        "symbol": symbol,
        "timeframe": timeframe or "",
    }


def _resolve_market_data_redis_channel(
    config: object,
    key: str,
    default: str | None,
    *,
    prefer_pattern: bool = False,
) -> str | None:
    redis_config = getattr(config, "redis", None)
    channels = getattr(redis_config, "channels", {}) or {}
    patterns = getattr(redis_config, "channel_patterns", {}) or {}
    if prefer_pattern:
        return patterns.get(key) or channels.get(key) or default
    return channels.get(key) or patterns.get(key) or default


async def _seed_rule_subscriptions(service: RiskService) -> bool:
    try:
        return await service.refresh_market_data_subscriptions()
    except MarketDataServiceUnavailable as exc:
        service.record_subscription_failure()
        LOGGER.warning(
            "Market data service unavailable when refreshing risk rule subscriptions: %s",
            exc,
            extra={
                "event": "risk.market_data.subscription_failure",
                "stage": "seed",
                "reason": "unavailable",
            },
        )
        return False
    except Exception:  # pragma: no cover - defensive logging
        service.record_subscription_failure()
        LOGGER.exception("Failed to refresh risk rule market data subscriptions on startup")
        return False


async def _hydrate_positions_from_account(
    *,
    account_client: AccountServiceClient,
    state_store: RiskStateStore,
    risk_service: RiskService,
    refresh: bool = True,
) -> int:
    try:
        snapshot = await account_client.fetch_positions(refresh=refresh)
    except (AccountServiceUnavailable, AccountServiceResponseError) as exc:
        LOGGER.warning(
            "Unable to hydrate risk positions from account service: %s",
            exc,
            extra={
                "event": "risk.positions.bootstrap_failed",
                "reason": "account_unavailable",
            },
        )
        return 0
    except Exception:
        LOGGER.exception(
            "Failed to hydrate risk positions from account service",
            extra={
                "event": "risk.positions.bootstrap_failed",
                "reason": "unexpected_error",
            },
        )
        return 0

    payload = snapshot.model_dump(mode="python")
    await state_store.update_account_prices(payload)
    positions = await state_store.update_positions(payload)
    if positions:
        risk_service.request_market_data_refresh_for_positions(positions)
        risk_service._position_protection.refresh_positions(positions)
        LOGGER.info(
            "Hydrated risk positions from account service | positions=%s",
            len(positions),
            extra={
                "event": "risk.positions.bootstrap_succeeded",
                "position_count": len(positions),
            },
        )
    return len(positions)


def create_app(
    settings: RiskServiceSettings | None = None,
    resources: RiskServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Risk FastAPI application."""

    baseline_env = load_risk_example_defaults()
    env_map: dict[str, str] = dict(baseline_env)
    env_map.update(os.environ)
    audit_reporter = build_audit_reporter_from_env(
        env_map, service="risk",
        discovery_provider=lambda: getattr(app.state, "service_discovery", None),
    )

    if settings is None:
        settings = load_risk_service_settings(env_map)
    provided_resources = resources
    resources = resources or RiskServiceResources()
    exposure_auth = (OptionServiceAuth(resources.options_service_tokens) if resources.options_service_tokens is not None
                     else OptionServiceAuth.from_json(env_map.get("ATI_OPTIONS_SERVICE_TOKENS")))

    if provided_resources is None:
        _auto_configure_redis_manager(resources, env_map)

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="risk_service",
            app_name=settings.app_name,
            fallback_module_name="risk_service",
        )

    if resources.database_factory is None and _should_auto_configure_database(env_map):
        auto_factory = _build_database_factory_from_env(env_map)
        if auto_factory is not None:
            resources.database_factory = auto_factory
        else:
            LOGGER.warning(
                "Risk service database factory was not provided and automatic configuration failed"
    )

    orders_client = resources.orders_client
    market_data_helper = resources.market_data_helper
    rule_throttles = _build_market_data_throttles(settings)

    if resources.engine is None:
        engine_settings = load_risk_settings(env_map)
        resources.engine = RiskEngine(settings=engine_settings)

    risk_service = RiskService(
        settings,
        engine=resources.engine,
        publisher=resources.publisher,
        repository=resources.repository,
        state_store=resources.state_store,
        orders_client=orders_client,
        redis_manager=resources.redis_manager,
        audit_reporter=audit_reporter,
    )
    spec_runtime_registry = SpecRiskRuntimeRegistry()
    risk_service.set_spec_runtime_registry(spec_runtime_registry)
    spec_ee_state_store = SpecEEStateStore()
    risk_service.set_spec_ee_state_store(spec_ee_state_store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger = None
        database_engine: AsyncEngine | None = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger
        if audit_reporter is not None:
            await audit_reporter.start()
        app.state.audit_reporter = audit_reporter

        redis_client = None
        registrar: ServiceRegistrar | None = None
        monitor: RiskDataMonitor | None = resources.monitor
        pubsub_channel: PubSubChannel | None = resources.publisher
        nonlocal settings, orders_client, market_data_helper
        market_data_helper = resources.market_data_helper
        ensured_subscriptions: list[tuple[str, str | None]] = []
        background_tasks: list[asyncio.Task[None]] = []
        global_runtime: GlobalRiskRuntime | None = None
        account_client: AccountServiceClient | None = None
        exposure_account = resources.exposure_account_evidence
        exposure_service = None
        entry_policies = None
        client_bootstrap: DiscoveredServiceClientBootstrap | None = None
        client_bootstrap_task: asyncio.Task[None] | None = None
        orders_config_resolver = resources.orders_config_resolver
        market_data_config_resolver = resources.market_data_config_resolver
        account_config_resolver = resources.account_config_resolver
        if resources.redis_manager is not None:
            try:
                redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            except Exception:
                LOGGER.exception(
                    "Failed to initialise Redis client; disabling Redis-backed features"
                )
                redis_client = None
            app.state.redis_client = redis_client
            app.state.redis_manager = resources.redis_manager
            if pubsub_channel is None:
                pubsub_channel = PubSubChannel(resources.redis_manager)
                resources.publisher = pubsub_channel
            risk_service.set_publisher(pubsub_channel)
            async def _bootstrap_redis() -> None:
                nonlocal registrar
                while True:
                    ok = await resources.redis_manager.ensure_connected()
                    if ok:
                        try:
                            app.state.redis_client = await resources.redis_manager.get_client()
                            from uuid import uuid4
                            from .account_execution_settings import (
                                BASELINE_REVISION_KEY, KEYSPACE_MARKER, ExecutionValues, RiskExecutionBaseline,
                            )
                            # An installation namespace, not a policy or a secret. Both
                            # processes must prove they are reading the same Redis store.
                            try:
                                redis = app.state.redis_client
                                marker = uuid4().hex
                                policy = RiskExecutionBaseline(
                                    keyspace_marker=marker,
                                    settings=ExecutionValues.from_engine(risk_service.engine.settings),
                                )
                                async with redis.pipeline(transaction=True) as pipe:
                                    pipe.set(KEYSPACE_MARKER, marker, nx=True)
                                    pipe.set(BASELINE_REVISION_KEY, policy.revision)
                                    await pipe.execute()
                            except Exception:
                                LOGGER.warning("Account execution policy keyspace could not be initialized")
                        except Exception:
                            await asyncio.sleep(0.5)
                            continue
                        if settings.service_registry_enabled and registrar is None:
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
                                registrar = ServiceRegistrar(
                                    resources.redis_manager,
                                    registration,
                                    retry_attempts=settings.service_registry_registration_attempts,
                                )
                                try:
                                    await registrar.start()
                                    app.state.service_registrar = registrar
                                except Exception:
                                    LOGGER.exception("Failed to start risk service registrar")
                        break
                    await asyncio.sleep(1.0)
            background_tasks.append(asyncio.create_task(_bootstrap_redis()))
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
        option_signals = None
        if resources.redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            option_signals = ChangeSignals(resources.redis_manager)
        from ati_shared_sdk.common.change_workers import notifying_sessions
        exposure_repository = resources.exposure_repository
        if exposure_repository is None:
            exposure_repository = ExposureRepository(notifying_sessions(repository.session_factory, option_signals))
        elif option_signals is not None:
            exposure_repository.sessions = notifying_sessions(exposure_repository.sessions, option_signals)
        exposure_service = ExposureService(exposure_repository, account=exposure_account,
            certified_sources=resources.exposure_certified_sources)
        exposure_service.terminal_orders = resources.option_guardian_orders
        app.state.exposure_service = exposure_service
        protection_repository = OptionProtectionRepository(exposure_repository)
        entry_flag = env_map.get("ATI_OPTIONS_NEW_ENTRY_ENABLED", "true").strip().lower()
        if entry_flag not in {"true", "false"}:
            raise ValueError("ATI_OPTIONS_NEW_ENTRY_ENABLED must be true or false.")
        guardian = OptionGuardian(protection_repository, orders=resources.option_guardian_orders, account=exposure_account,
            market=resources.option_guardian_market, new_entry_enabled=entry_flag == "true", require_worker_readiness=True,
            signals=option_signals, pubsub=pubsub_channel)
        from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,NativeAssessmentClient,NativeAssessmentGate,native_binding_reader
        from ati_shared_sdk.common.discovery import RedisServiceDiscovery
        copilot_resolver=ServiceConfigResolver('copilot',discovery=resources.service_discovery or (RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None),
            explicit_base_url=env_map.get('RISK_COPILOT_URL'))
        copilot_client=NativeAssessmentClient(copilot_resolver.endpoint.resolve,exposure_auth.outbound_token('risk'))
        guardian.assessment_gate=NativeAssessmentGate(AssessmentRepository(protection_repository.sessions),'risk',copilot_client.evaluate,copilot_client.validate,binding_reader=native_binding_reader())
        guardian_enabled = resources.option_guardian_enabled or os.getenv("RISK_OPTIONS_GUARDIAN_ENABLED", "").lower() in _TRUTHY
        app.state.option_protection_repository = protection_repository
        app.state.option_guardian = guardian
        entry_policies = resources.option_entry_policy_provider
        if entry_policies is None:
            entry_policies = OptionEntryPolicies.from_json(os.getenv("RISK_OPTIONS_ENTRY_POLICIES"),
                os.getenv("RISK_OPTIONS_ENTRY_POLICY_RULES"))
            await entry_policies.initialize(protection_repository.sessions)
            from .paper_entry_policy import PaperNativeEntryPolicies
            # Uses the same independently discovered clients after startup;
            # no duplicate per-plan environment policy or caller fee estimate.
            entry_policies.fallback = PaperNativeEntryPolicies(guardian)
        app.state.option_entry_service = OptionEntryService(guardian, policies=entry_policies)
        admission_policies = AccountAdmissionPolicies(os.getenv("RISK_OPTIONS_ACCOUNT_POLICIES"))
        admission_activation = AccountAdmissionActivation(exposure_service, policies=admission_policies,
            orders=resources.option_guardian_orders, runner=resources.account_admission_runner)
        app.state.account_admission_activation = admission_activation
        guardian.admission_activation = admission_activation

        state_store = resources.state_store
        if state_store is None:
            state_store = RiskStateStore()
            resources.state_store = state_store
        risk_service.set_state_store(state_store)

        orders_channels = {
            key: value
            for key, value in {
                "status": settings.orders_status_channel,
                "fills": settings.orders_fill_channel,
            }.items()
            if value
        }
        market_data_channels = {
            key: value
            for key, value in {
                "dom": settings.market_data_dom_channel,
                "ticker": settings.market_data_ticker_channel,
                "latest_price": settings.market_data_latest_price_channel,
                "bar": settings.market_data_bar_channel,
            }.items()
            if value
        }
        account_channels = {
            key: value
            for key, value in {"positions": settings.account_positions_channel}.items()
            if value
        }

        def _orders_client_factory(resolver: ServiceConfigResolver) -> AsyncOrdersClient:
            endpoint = resolver.endpoint
            return AsyncOrdersClient(
                # Keep the configured Orders endpoint usable while service
                # discovery is reconnecting; the resolver may supersede it.
                settings.orders_rest_base_url or "",
                timeout=settings.orders_rest_timeout,
                base_url_resolver=endpoint.resolve if endpoint else None,
                max_retries=3,
                retry_backoff=0.2,
            )

        def _orders_http_client_factory(resolver: ServiceConfigResolver) -> OrderServiceClient:
            client = OrderServiceClient("", timeout=settings.orders_rest_timeout)
            endpoint = resolver.endpoint
            if endpoint is not None:
                client.set_base_url_resolver(endpoint.resolve)
            return client

        def _market_data_helper_factory(
            resolver: ServiceConfigResolver,
        ) -> MarketDataSubscriptionBootstrapper:
            endpoint = resolver.endpoint
            return MarketDataSubscriptionBootstrapper(
                settings.market_data_rest_base_url or "",
                timeout=settings.market_data_rest_timeout,
                base_url_resolver=endpoint.resolve if endpoint else None,
            )

        def _account_client_factory(resolver: ServiceConfigResolver) -> AccountServiceClient:
            endpoint = resolver.endpoint
            return AccountServiceClient(
                "",
                timeout=settings.account_rest_timeout,
                base_url_resolver=endpoint.resolve if endpoint is not None else None,
            )

        async def _bind_discovered_clients(
            discovery: object | None,
            clients: Mapping[str, object],
            resolvers: Mapping[str, ServiceConfigResolver],
        ) -> None:
            nonlocal orders_client, market_data_helper, account_client
            if exposure_account is None:
                exposure_service.account = clients.get("exposure_account_evidence")
                guardian.account = exposure_service.account
            if resources.option_guardian_orders is None:
                guardian.orders = clients.get("option_guardian_orders")
                admission_activation.orders = guardian.orders
                exposure_service.terminal_orders = guardian.orders
            if resources.account_admission_runner is None:
                admission_activation.runner = clients.get("account_admission_runner")
            if resources.option_guardian_market is None:
                guardian.market = clients.get("option_guardian_market")
            broker_candidate = clients.get("broker_calendar_client")
            if isinstance(broker_candidate, BrokerRunnerClient):
                existing_calendar = risk_service._session_calendar_loader
                if getattr(existing_calendar, "broker_client", None) is not broker_candidate:
                    risk_service.set_session_calendar_loader(BrokerSessionCalendar(broker_candidate))
            orders_candidate = clients.get("orders_client")
            if isinstance(orders_candidate, AsyncOrdersClient):
                orders_client = orders_candidate
                resources.orders_client = orders_candidate
                risk_service.set_orders_client(orders_candidate)
                app.state.orders_client = orders_candidate
            market_candidate = clients.get("market_data_helper")
            if isinstance(market_candidate, MarketDataSubscriptionBootstrapper):
                market_data_helper = market_candidate
                resources.market_data_helper = market_candidate
                risk_service.configure_market_data_helper(
                    market_data_helper,
                    owner_id=_MARKET_DATA_OWNER_ID,
                    throttles=rule_throttles,
                    metadata_factory=_rule_metadata_factory,
                )
                app.state.market_data_bootstrapper = market_candidate
            account_candidate = clients.get("account_client")
            if isinstance(account_candidate, AccountServiceClient):
                account_client = account_candidate
                risk_service.set_account_client(account_candidate)
                app.state.account_client = account_candidate
            orders_http_candidate = clients.get("orders_http_client")
            if isinstance(orders_http_candidate, OrderServiceClient):
                app.state.orders_http_client = orders_http_candidate
                if global_runtime is not None:
                    global_runtime.set_orders_client(orders_http_candidate)
            resources.service_discovery = discovery  # type: ignore[assignment]
            app.state.service_discovery = discovery
            for attr, resolver in resolvers.items():
                setattr(app.state, f"{attr}_resolver", resolver)

        exposure_specs = ()
        risk_token = exposure_auth.outbound_token("risk")
        if exposure_account is None and risk_token:
            exposure_specs = (DiscoveredServiceClientSpec(
                service_name=settings.account_service_name,
                state_attr="exposure_account_evidence",
                factory=lambda resolver: OptionAccountClient("", service_token=risk_token,
                    timeout=max(75.0, settings.account_rest_timeout), base_url_resolver=resolver.endpoint.resolve),
                metadata_keys=("account_base_url", "rest_base_url", "api_url", "url"),
            ),)
        if risk_token and resources.option_guardian_orders is None:
            exposure_specs += (DiscoveredServiceClientSpec(
                service_name=settings.orders_service_name, state_attr="option_guardian_orders",
                factory=lambda resolver: OptionOrdersClient("", service_token=risk_token,
                    timeout=max(30.0, settings.orders_rest_timeout), base_url_resolver=resolver.endpoint.resolve),
                metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url"),
            ),)
        # PAPER what-if uses this authenticated runner independently of entry
        # activation rules; an empty policy set must not disable diagnostics.
        if risk_token and resources.account_admission_runner is None:
            exposure_specs += (DiscoveredServiceClientSpec(
                service_name=os.getenv("RISK_BROKER_RUNNER_SERVICE_NAME", "broker-runner"), state_attr="account_admission_runner",
                factory=lambda resolver: BrokerRunnerClient(resolver, options_service_token=risk_token),
                metadata_keys=("broker_runner_base_url", "rest_base_url", "api_url", "url"),
            ),)
        if guardian_enabled and risk_token and resources.option_guardian_market is None:
            exposure_specs += (DiscoveredServiceClientSpec(
                service_name=settings.market_data_service_name, state_attr="option_guardian_market",
                factory=lambda resolver: OptionMarketClient("", service_token=risk_token,
                    timeout=max(30.0, settings.market_data_rest_timeout), base_url_resolver=resolver.endpoint.resolve),
                metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
            ),)
        client_bootstrap = DiscoveredServiceClientBootstrap(
            redis_manager=resources.redis_manager,
            app_state=app.state,
            registry_key=settings.service_discovery_registry_key,
            enabled=settings.service_discovery_enabled,
            discovery=resources.service_discovery,
            specs=(
                DiscoveredServiceClientSpec(
                    service_name="strategy-spec",
                    state_attr="spec_runtime_client",
                    factory=lambda resolver: SpecRuntimeClient(
                        resolver, spec_runtime_registry, isolate_invalid_deployments=True,
                    ),
                    explicit_base_url=os.getenv("STRATEGY_SPEC_SERVICE_URL"),
                    metadata_keys=("strategy_spec_base_url", "rest_base_url", "api_url", "url"),
                ),
                DiscoveredServiceClientSpec(
                    service_name="broker-runner",
                    state_attr="broker_calendar_client",
                    factory=lambda resolver: BrokerRunnerClient(resolver, timeout=5.0),
                    metadata_keys=("broker_runner_base_url", "rest_base_url", "api_url", "url"),
                ),
                DiscoveredServiceClientSpec(
                    service_name=settings.orders_service_name,
                    state_attr="orders_client",
                    factory=_orders_client_factory,
                    explicit_base_url=settings.orders_rest_base_url,
                    metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url"),
                    channel_prefix=settings.orders_channel_prefix,
                    channels=orders_channels,
                ),
                DiscoveredServiceClientSpec(
                    service_name=settings.orders_service_name,
                    state_attr="orders_http_client",
                    factory=_orders_http_client_factory,
                    explicit_base_url=settings.orders_rest_base_url,
                    metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url"),
                    channel_prefix=settings.orders_channel_prefix,
                    channels=orders_channels,
                ),
                DiscoveredServiceClientSpec(
                    service_name=settings.market_data_service_name,
                    state_attr="market_data_helper",
                    factory=_market_data_helper_factory,
                    explicit_base_url=settings.market_data_rest_base_url,
                    metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
                    channel_prefix=settings.market_data_channel_prefix,
                    channels=market_data_channels,
                ),
                DiscoveredServiceClientSpec(
                    service_name=settings.account_service_name,
                    state_attr="account_client",
                    factory=_account_client_factory,
                    metadata_keys=("account_base_url", "rest_base_url", "api_url", "url"),
                    channel_prefix=settings.account_channel_prefix,
                    channels=account_channels,
                ),
            ) + exposure_specs,
            on_update=_bind_discovered_clients,
            logger=LOGGER,
        )
        await client_bootstrap.ensure_once()
        if getattr(app.state, "spec_runtime_client", None) is None:
            app.state.spec_runtime_client = SpecRuntimeClient(
                ServiceConfigResolver(
                    "strategy-spec", discovery=resources.service_discovery,
                    explicit_base_url=os.getenv("STRATEGY_SPEC_SERVICE_URL"),
                    metadata_keys=("strategy_spec_base_url", "rest_base_url", "api_url", "url"),
                ), spec_runtime_registry, isolate_invalid_deployments=True,
            )
        if resources.redis_manager is not None or resources.service_discovery is not None:
            client_bootstrap_task = asyncio.create_task(
                client_bootstrap.run_forever(),
                name="risk-discovery-clients",
            )

        orders_config_resolver = (
            client_bootstrap.resolvers.get("orders_client")
            or ServiceConfigResolver(
                settings.orders_service_name,
                metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url"),
                explicit_channel_prefix=settings.orders_channel_prefix,
                explicit_channels=orders_channels,
            )
        )
        market_data_config_resolver = (
            client_bootstrap.resolvers.get("market_data_helper")
            or ServiceConfigResolver(
                settings.market_data_service_name,
                metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"),
                explicit_base_url=settings.market_data_rest_base_url,
                explicit_channel_prefix=settings.market_data_channel_prefix,
                explicit_channels=market_data_channels,
            )
        )
        account_config_resolver = (
            client_bootstrap.resolvers.get("account_client")
            or ServiceConfigResolver(
                settings.account_service_name,
                metadata_keys=("account_base_url", "rest_base_url", "api_url", "url"),
                explicit_channel_prefix=settings.account_channel_prefix,
                explicit_channels=account_channels,
            )
        )
        resources.orders_config_resolver = orders_config_resolver
        resources.market_data_config_resolver = market_data_config_resolver
        resources.account_config_resolver = account_config_resolver

        orders_config = await orders_config_resolver.resolve(force=True)
        market_data_config = await market_data_config_resolver.resolve(force=True)
        account_config = await account_config_resolver.resolve()

        orders_base_url = orders_config.base_url
        account_base_url = account_config.base_url
        orders_channel_prefix = orders_config.redis.channel_prefix
        if orders_channel_prefix is None:
            orders_channel_prefix = settings.orders_channel_prefix
        orders_status_channel = orders_config.redis.channels.get("status")
        if orders_status_channel is None:
            orders_status_channel = settings.orders_status_channel
        orders_fill_channel = orders_config.redis.channels.get("fills")
        if orders_fill_channel is None:
            orders_fill_channel = settings.orders_fill_channel

        market_data_base_url = market_data_config.base_url
        LOGGER.info(
            "Risk market-data endpoint resolved | resolved=%s explicit=%s discovered=%s discovery_enabled=%s",
            market_data_base_url,
            settings.market_data_rest_base_url,
            market_data_config.instance.url if market_data_config.instance is not None else None,
            settings.service_discovery_enabled,
        )
        market_data_channel_prefix = market_data_config.redis.channel_prefix
        if market_data_channel_prefix is None:
            market_data_channel_prefix = settings.market_data_channel_prefix
        market_data_dom_channel = _resolve_market_data_redis_channel(
            market_data_config,
            "dom",
            settings.market_data_dom_channel,
        )
        market_data_ticker_channel = _resolve_market_data_redis_channel(
            market_data_config,
            "ticker",
            settings.market_data_ticker_channel,
        )
        market_data_latest_price_channel = _resolve_market_data_redis_channel(
            market_data_config,
            "latest_price",
            settings.market_data_latest_price_channel,
            prefer_pattern=True,
        )
        market_data_bar_channel = _resolve_market_data_redis_channel(
            market_data_config,
            "bar",
            settings.market_data_bar_channel,
            prefer_pattern=True,
        )

        account_channel_prefix = account_config.redis.channel_prefix
        if account_channel_prefix is None:
            account_channel_prefix = settings.account_channel_prefix
        account_positions_channel = account_config.redis.channels.get("positions")
        if account_positions_channel is None:
            account_positions_channel = settings.account_positions_channel

        effective_settings = replace(
            settings,
            orders_rest_base_url=orders_base_url,
            account_rest_base_url=account_base_url,
            orders_channel_prefix=orders_channel_prefix,
            orders_status_channel=orders_status_channel,
            orders_fill_channel=orders_fill_channel,
            market_data_rest_base_url=market_data_base_url,
            market_data_channel_prefix=market_data_channel_prefix,
            market_data_dom_channel=market_data_dom_channel,
            market_data_ticker_channel=market_data_ticker_channel,
            market_data_latest_price_channel=market_data_latest_price_channel,
            market_data_bar_channel=market_data_bar_channel,
            account_channel_prefix=account_channel_prefix,
            account_positions_channel=account_positions_channel,
        )

        settings = effective_settings
        risk_service.settings = effective_settings

        if monitor is None and pubsub_channel is not None:
            monitor = RiskDataMonitor(settings, risk_service, pubsub_channel, state_store)
            resources.monitor = monitor

        orders_endpoint = orders_config_resolver.endpoint
        if orders_client is not None and orders_endpoint is not None:
            orders_client.set_base_url_resolver(orders_endpoint.resolve)


        market_data_endpoint = market_data_config_resolver.endpoint
        if market_data_helper is not None and market_data_endpoint is not None:
            market_data_helper.set_base_url_resolver(market_data_endpoint.resolve)

        # Filled-order attribution is required to select one Strategy EE SPEC
        # when multiple deployments target the same symbol.  Do not leave the
        # client absent merely because Redis service discovery is temporarily
        # unavailable; ``orders_base_url`` is the configured primary endpoint.
        if orders_client is None and orders_base_url:
            orders_client = _orders_client_factory(orders_config_resolver)
            resources.orders_client = orders_client
            app.state.orders_client = orders_client

        risk_service.configure_market_data_helper(
            market_data_helper,
            owner_id=_MARKET_DATA_OWNER_ID,
            throttles=rule_throttles,
            metadata_factory=_rule_metadata_factory,
        )

        risk_service.set_orders_client(orders_client)
        async def _load_spec_runtime_for_symbol(symbol: str, *, reuse_recent: bool = False) -> bool:
            client = app.state.spec_runtime_client
            # Partial snapshots are safe only with exact native lot ownership.
            client.isolate_invalid_deployments = callable(getattr(orders_client, "strategy_positions", None))
            previous = client.unavailable_deployments.get(symbol.upper(), ())
            loaded = await client.load(symbol, reuse_recent=reuse_recent)
            unavailable = client.unavailable_deployments.get(symbol.upper(), ())
            if unavailable and unavailable != previous:
                risk_service._append_exit_log(
                    symbol=symbol, event="risk.spec_snapshot.deployment_unavailable", level="ERROR",
                    details={"unavailableDeployments": list(unavailable)},
                )
            return loaded

        risk_service.set_spec_runtime_loader(
            _load_spec_runtime_for_symbol,
            market_loader=partial(_load_spec_runtime_for_symbol, reuse_recent=True),
            invalidate_market_snapshot=app.state.spec_runtime_client.invalidate_market_snapshot,
        )
        risk_service.set_account_client(account_client)
        risk_service.set_audit_reporter(audit_reporter)
        app.state.risk_service = risk_service
        app.state.spec_runtime_registry = spec_runtime_registry
        app.state.spec_ee_state_store = spec_ee_state_store
        app.state.risk_repository = repository
        app.state.risk_state_store = state_store

        async def _reload_spec_runtime_after_start(_subjects=None) -> None:
            """Replay once per process/dependency recovery, never on an interval."""
            await app.state.spec_runtime_client.reload()
            LOGGER.info("Reloaded running Strategy SPEC risk registrations from dependency source")

        if monitor is not None:
            app.state.risk_monitor = monitor
        if orders_client is not None:
            app.state.orders_client = orders_client
        if orders_endpoint is not None:
            app.state.orders_service_endpoint = orders_endpoint
        app.state.orders_service_config_resolver = orders_config_resolver
        if market_data_helper is not None:
            app.state.market_data_bootstrapper = market_data_helper
        if market_data_endpoint is not None:
            app.state.market_data_endpoint = market_data_endpoint
        app.state.market_data_config_resolver = market_data_config_resolver
        app.state.account_service_config_resolver = account_config_resolver
        account_endpoint = account_config_resolver.endpoint
        if account_client is not None:
            app.state.account_client = account_client
        if account_endpoint is not None:
            app.state.account_service_endpoint = account_endpoint

        async def _ensure_market_data_helper() -> bool:
            return market_data_helper is not None

        async def _ensure_configured_market_data_instruments() -> None:
            if not settings.market_data_rest_instruments:
                return
            if not await _ensure_market_data_helper() or market_data_helper is None:
                return
            throttles = {
                (
                    "latest_price"
                    if str(key).strip().lower() in {"ticker", "tick", "ticks"}
                    else str(key).strip().lower()
                ): value
                for key, value in dict(rule_throttles).items()
                if isinstance(key, str) and str(key).strip()
            }
            stream_keys = {
                (
                    "bar"
                    if name in {"bar", "bars"}
                    else "latest_price"
                    if name in {"ticker", "tick", "ticks"}
                    else name
                )
                for name in (
                    str(key).strip().lower()
                    for key in throttles.keys()
                    if isinstance(key, str)
                )
                if name
            }
            if not stream_keys:
                stream_keys = {"latest_price"}
            for symbol, timeframe in settings.market_data_rest_instruments:
                if risk_service.is_symbol_disabled(symbol):
                    LOGGER.info(
                        "Skipping configured risk market data subscription for disabled symbol %s",
                        symbol,
                        extra={
                            "event": "risk.market_data.subscription_skipped",
                            "stage": "bootstrap",
                            "reason": "symbol_disabled",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                        },
                    )
                    continue
                market_open, next_open = risk_service._market_data_subscription_open(symbol)
                if not market_open:
                    if risk_service._record_closed_subscription_window(symbol, next_open):
                        LOGGER.info(
                            "Skipping configured risk market data subscription for %s (%s); market is closed",
                            symbol,
                            timeframe or "latest_price",
                            extra={
                                "event": "risk.market_data.subscription_skipped",
                                "stage": "bootstrap",
                                "reason": "market_closed",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                                "next_open_at": next_open.isoformat() if next_open is not None else "",
                            },
                        )
                    continue
                try:
                    result = await market_data_helper.ensure_subscription(
                        _MARKET_DATA_OWNER_ID,
                        symbol,
                        timeframe,
                        source=_MARKET_DATA_OWNER_ID,
                        streams=stream_keys,
                        throttles=(throttles or None),
                        metadata={
                            "owner_id": _MARKET_DATA_OWNER_ID,
                            "origin": "risk-settings",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                        },
                    )
                except MarketDataServiceUnavailable as exc:
                    risk_service.record_subscription_failure()
                    LOGGER.warning(
                        "Market data service unavailable when ensuring subscription for %s (%s): %s",
                        symbol,
                        timeframe,
                        exc,
                        extra={
                            "event": "risk.market_data.subscription_failure",
                            "stage": "bootstrap",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "reason": "unavailable",
                        },
                    )
                    continue
                except Exception:  # pragma: no cover - defensive logging
                    risk_service.record_subscription_failure()
                    LOGGER.exception(
                        "Failed to ensure market data subscription for %s (%s)",
                        symbol,
                        timeframe,
                        extra={
                            "event": "risk.market_data.subscription_failure",
                            "stage": "bootstrap",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "reason": "unexpected_error",
                        },
                    )
                    continue
                if result.success:
                    ensured_subscriptions.append((symbol, timeframe))
                else:
                    risk_service.record_subscription_failure()
                    LOGGER.warning(
                        "Failed to ensure market data subscription for %s (%s): %s",
                        symbol,
                        timeframe,
                        result.error,
                        extra={
                            "event": "risk.market_data.subscription_failure",
                            "stage": "bootstrap",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "reason": "rejected",
                        },
                    )

        await risk_service.startup()
        if account_client is not None:
            await _hydrate_positions_from_account(
                account_client=account_client,
                state_store=state_store,
                risk_service=risk_service,
                refresh=True,
            )
        else:
            LOGGER.warning(
                "Account service endpoint is unavailable; risk positions will hydrate from Redis pushes only",
                extra={
                    "event": "risk.positions.bootstrap_skipped",
                    "reason": "account_endpoint_missing",
                },
            )

        if resources.redis_manager is not None and pubsub_channel is not None:
            orders_http_candidate = getattr(app.state, "orders_http_client", None)
            orders_http_client: OrderServiceClient | None = (
                orders_http_candidate
                if isinstance(orders_http_candidate, OrderServiceClient)
                else None
            )
            global_runtime = GlobalRiskRuntime(
                settings,
                resources.redis_manager,
                pubsub_channel,
                orders_http_client,
                event_sink=risk_service.record_external_events,
                signals=option_signals,
            )
            resources.global_runtime = global_runtime  # type: ignore[attr-defined]
            app.state.global_runtime = global_runtime
            background_tasks.append(
                asyncio.create_task(global_runtime.start(), name="risk-global-runtime")
            )

        if option_signals is not None:
            from .session_runtime import SessionRiskRuntime
            background_tasks.append(asyncio.create_task(SessionRiskRuntime(risk_service, option_signals).run(),
                name='risk-no-overnight-session-events'))
        from .market_runtime import MarketSubscriptionRuntime
        market_runtime = MarketSubscriptionRuntime(risk_service, option_signals,
            configured=_ensure_configured_market_data_instruments)
        background_tasks.append(asyncio.create_task(market_runtime.run(),
            name="risk-market-data-source-events"))
        if monitor is not None:
            await monitor.start()
        else:
            LOGGER.warning(
                "Risk data monitor is unavailable; position exits will not be evaluated from Redis price updates",
                extra={
                    "event": "risk.data_monitor.unavailable",
                    "redis_manager_configured": resources.redis_manager is not None,
                    "pubsub_configured": pubsub_channel is not None,
                },
            )

        if registrar is not None:
            await registrar.start()
            app.state.service_registrar = registrar

        try:
            if guardian_enabled:
                from .exposure_account_collector import ExposureAccountCollector
                from ati_shared_sdk.common.change_signals import ChangeSignals
                if resources.redis_manager is None:
                    raise RuntimeError('Option account budget projection requires event transport')
                background_tasks.append(asyncio.create_task(ExposureAccountCollector(exposure_service,
                    signals=ChangeSignals(resources.redis_manager)).run(),
                    name="risk.account-budget"))
                guardian.start()
            # Strategy Spec replays registrations by calling back into Risk.
            # Schedule that handshake only after all blocking initialization;
            # starting it earlier can exhaust peer readiness while this
            # lifespan still prevents the Risk API from serving requests.
            from .spec_replay import run_spec_replay
            background_tasks.append(asyncio.create_task(run_spec_replay(option_signals,
                _reload_spec_runtime_after_start), name="risk-spec-runtime-source-replay"))
            yield
        except asyncio.CancelledError:
            LOGGER.info("Risk service lifespan cancelled; shutting down")
        finally:
            await guardian.stop()
            close_entry_policies = getattr(entry_policies, 'aclose', None)
            if close_entry_policies is not None:
                await close_entry_policies()
            if global_runtime is not None:
                try:
                    await global_runtime.stop()
                except Exception:
                    LOGGER.exception('Failed to stop global risk runtime during shutdown')
            app.state.option_guardian = None
            app.state.option_entry_service = None
            app.state.option_protection_repository = None
            for task in background_tasks:
                task.cancel()
            if background_tasks:
                await asyncio.gather(*background_tasks, return_exceptions=True)
            if option_signals is not None:
                await option_signals.close()
            if monitor is not None:
                try:
                    await monitor.stop()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to stop risk data monitor during shutdown")
            await risk_service.stop_live_position_orders()
            if market_data_helper is not None:
                for symbol, timeframe in ensured_subscriptions:
                    try:
                        result = await market_data_helper.release_subscription(
                            _MARKET_DATA_OWNER_ID,
                            symbol,
                            timeframe,
                            source=_MARKET_DATA_OWNER_ID,
                        )
                        if not result.success:
                            LOGGER.warning(
                                "Failed to release market data subscription for %s (%s): %s",
                                symbol,
                                timeframe,
                                result.error,
                            )
                    except Exception:  # pragma: no cover - defensive cleanup
                        LOGGER.exception(
                            "Failed to release market data subscription for %s (%s)",
                            symbol,
                            timeframe,
                        )
            await stop_discovered_service_clients(client_bootstrap_task, client_bootstrap)
            app.state.exposure_service = None
            app.state.account_admission_activation = None
            app.state.exposure_account_evidence = None
            await risk_service.shutdown()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister risk service from Redis")
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if account_client is not None and client_bootstrap is None:
                await account_client.aclose()
            if database_engine is not None:
                await database_engine.dispose()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None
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
    app.state.options_service_auth = exposure_auth
    app.state.exposure_service = None
    app.state.account_admission_activation = None
    app.state.option_protection_repository = None
    app.state.option_guardian = None
    app.state.option_entry_service = None
    app.add_exception_handler(OptionDomainError, option_error_response)

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    install_audit_http_middleware(app, service="risk", reporter=audit_reporter)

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
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app

