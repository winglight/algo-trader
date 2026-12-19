"""FastAPI application factory for the Orders service."""


import asyncio
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse
from typing import Callable, Mapping

from fastapi import FastAPI

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.audit_logging import install_audit_log_handler
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from ati_shared_sdk.redis_client.manager import RedisDependencyError
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.shared import ServiceConfigResolver
from .config import (
    OrdersServiceSettings,
    load_orders_example_defaults,
    load_orders_settings,
)
from .repository import OrderRepository, TradeLogRepository
from .resources import OrdersServiceResources
from .routes import include_routes
from .service import OrderExecutionService
from .options_leases import OptionWriterLeaseRepository
from .options_lease_service import OptionWriterLeaseService, RunnerOptionContextGuard
from .options_collector import OptionJournalCollector
from .options_ownership_evidence import OptionOwnershipRepository, OptionOwnershipService
from .options_lifecycle_allocation import OptionLifecycleAllocationService
from .options_groups import OptionOrderGroupRepository
from .options_group_service import OptionGroupService
from .option_copilot import OptionCopilot
from .options_risk_client import OptionRiskClient
from ati_shared_sdk.common.options.account_client import OptionAccountClient
from ati_shared_sdk.common.options.market import OptionMarketClient
from .options_emergency import OptionEmergencyService
from .options_terminal import OptionTerminalService
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth

__all__ = ["create_app"]


LOGGER = logging.getLogger(__name__)


_TRUTHY = {"1", "true", "yes", "on"}


def _should_auto_configure_broker_runner(env: Mapping[str, str]) -> bool:
    raw = env.get("ORDERS_AUTO_CONFIGURE_BROKER_RUNNER")
    if raw is None:
        return True
    return raw.strip().lower() in _TRUTHY


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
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


def _build_broker_runner_client_factory(
    env: Mapping[str, str],
    redis_manager: RedisClientManager | None,
    *, options_service_token: str | None = None,
) -> Callable[[], BrokerRunnerClient]:
    base_url = (
        env.get("ORDERS_BROKER_RUNNER_URL")
        or env.get("BROKER_RUNNER_URL")
        or "http://broker-runner-service:8115"
    )
    resolver = ServiceConfigResolver(
        "broker-runner",
        explicit_base_url=base_url,
        explicit_channel_prefix=env.get("BROKER_RUNNER_EVENT_CHANNEL_PREFIX", "broker_runner"),
        explicit_channels={
            "trade_updates": "broker_runner.trade_updates",
            "account_summaries": "broker_runner.account_summaries",
            "position_snapshots": "broker_runner.position_snapshots",
            "connection_state": "broker_runner.connection_state",
        },
    )

    def factory() -> BrokerRunnerClient:
        return BrokerRunnerClient(resolver, redis_manager=redis_manager, options_service_token=options_service_token)

    return factory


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
        normalised = key.lower()
        bool_value = _parse_bool(value)
        if normalised in {"ssl", "tls"} and bool_value is not None:
            settings.use_ssl = bool_value
            continue
        if normalised == "decode_responses" and bool_value is not None:
            settings.decode_responses = bool_value
            continue
        if normalised == "socket_timeout":
            try:
                settings.socket_timeout = float(value)
            except ValueError:
                LOGGER.warning("Invalid socket_timeout value in REDIS_URL: %s", value)
            continue
        if normalised == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
            continue
        if normalised == "health_check_interval":
            try:
                settings.health_check_interval = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid health_check_interval value in REDIS_URL: %s", value
                )
            continue
        if normalised == "db":
            try:
                settings.db = int(value)
            except ValueError:
                LOGGER.warning("Invalid db value in REDIS_URL query: %s", value)
            continue
        settings.extra_options[key] = value

    return settings


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    raw = env.get("ORDERS_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "REDIS_URL" in env or "ORDERS_REDIS_URL" in env


def _auto_configure_redis_manager(
    resources: OrdersServiceResources, env: Mapping[str, str]
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("ORDERS_REDIS_URL") or env.get("REDIS_URL")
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

    if settings.socket_timeout is None:
        settings.socket_timeout = 30.0
    if settings.socket_connect_timeout is None:
        settings.socket_connect_timeout = 30.0

    resources.redis_manager = RedisClientManager(settings)
    LOGGER.info("Configured RedisClientManager from %s", redis_url)


def _build_registration_metadata(settings: OrdersServiceSettings) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            settings.service_registry_url,
            settings.service_registry_scheme,
            settings.service_registry_host,
            settings.service_registry_port,
        )
    )
    redis_config = ServiceRedisConfig(
        channel_prefix=settings.redis_channel_prefix,
        channels={
            "status": settings.redis_status_channel,
            "fills": settings.redis_fill_channel,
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


def create_app(
    settings: OrdersServiceSettings | None = None,
    resources: OrdersServiceResources | None = None,
) -> FastAPI:
    baseline_env = load_orders_example_defaults()
    env_map: dict[str, str] = dict(baseline_env)
    env_map.update(os.environ)
    audit_reporter = build_audit_reporter_from_env(
        env_map, service="orders",
        discovery_provider=lambda: (
            RedisServiceDiscovery(
                resources.redis_manager,
                registry_key=env_map.get("SERVICE_DISCOVERY_REGISTRY_KEY") or settings.service_registry_key,
            )
            if resources.redis_manager is not None else None
        ),
    )

    if settings is None:
        settings = load_orders_settings(env_map)
    provided_resources = resources
    resources = resources or OrdersServiceResources()
    option_auth = (OptionServiceAuth(resources.options_service_tokens) if resources.options_service_tokens is not None
                   else OptionServiceAuth.from_json(env_map.get("ATI_OPTIONS_SERVICE_TOKENS")))
    option_runner_client = option_guard_client = None
    if resources.option_context_guard is None and option_auth.outbound_token("orders"):
        option_client_factory = _build_broker_runner_client_factory(env_map, None,
            options_service_token=option_auth.outbound_token("orders"))
        option_runner_client = option_client_factory()
        # Keep the execution fence out of the journal and native dispatch pool.
        option_guard_client = option_client_factory()
        resources.option_context_guard = RunnerOptionContextGuard(option_guard_client)

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="orders_service",
            app_name=settings.app_name,
            fallback_module_name="orders_service",
        )

    _auto_configure_redis_manager(resources, env_map)
    option_risk = resources.option_protection_client
    owns_option_risk = option_risk is None and bool(option_auth.outbound_token("orders"))
    if owns_option_risk:
        risk_resolver = ServiceConfigResolver(env_map.get("ORDERS_RISK_SERVICE_NAME", "risk"),
            discovery=RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None,
            explicit_base_url=env_map.get("ORDERS_RISK_URL"), metadata_keys=("risk_base_url", "rest_base_url", "api_url", "url"))
        option_risk = OptionRiskClient("", service_token=option_auth.outbound_token("orders"),
            # Claim performs the same foreground native Account refresh as
            # the Account client below. Its HTTP budget must cover that read;
            # command, quote and funds expiry are still checked independently.
            timeout=30, base_url_resolver=risk_resolver.endpoint.resolve)

    option_account = resources.option_account_client
    owns_option_account = option_account is None and bool(option_auth.outbound_token("orders"))
    if owns_option_account:
        account_resolver = ServiceConfigResolver(env_map.get("ORDERS_ACCOUNT_SERVICE_NAME", "account"),
            discovery=RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None,
            explicit_base_url=env_map.get("ORDERS_ACCOUNT_URL"), metadata_keys=("account_base_url", "rest_base_url", "api_url", "url"))
        option_account = OptionAccountClient("", service_token=option_auth.outbound_token("orders"),
            timeout=30, base_url_resolver=account_resolver.endpoint.resolve)

    option_market = resources.option_market_client
    owns_option_market = option_market is None and bool(option_auth.outbound_token("orders"))
    if owns_option_market:
        market_resolver = ServiceConfigResolver(env_map.get("ORDERS_MARKET_SERVICE_NAME", "market-data"),
            discovery=RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None,
            explicit_base_url=env_map.get("ORDERS_MARKET_URL"), metadata_keys=("market_data_base_url", "rest_base_url", "api_url", "url"))
        option_market = OptionMarketClient("", service_token=option_auth.outbound_token("orders"),
            base_url_resolver=market_resolver.endpoint.resolve)

    from .exposure_providers import configured_cash_policy_json
    cash_policies_json = configured_cash_policy_json(env_map)
    exposure_risk = None
    if cash_policies_json is not None and resources.exposure_admission is None:
        from ati_shared_sdk.common.options.exposure_client import ExposureClient
        from ati_shared_sdk.common.options.errors import require
        require(bool(option_auth.outbound_token("orders")), "SERVICE_AUTH_UNCONFIGURED",
                "Configured cash admission requires the Orders service credential.")
        exposure_resolver = ServiceConfigResolver(env_map.get("ORDERS_RISK_SERVICE_NAME", "risk"),
            discovery=RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None,
            explicit_base_url=env_map.get("ORDERS_RISK_URL"), metadata_keys=("risk_base_url", "rest_base_url", "api_url", "url"))
        exposure_risk = ExposureClient("", service_token=option_auth.outbound_token("orders"),
            base_url_resolver=exposure_resolver.endpoint.resolve)

    if resources.database_factory is None and _should_auto_configure_database(env_map):
        auto_factory = _build_database_factory_from_env(env_map)
        if auto_factory is not None:
            resources.database_factory = auto_factory
        else:
            LOGGER.warning(
                "Database factory was not provided and automatic configuration failed"
            )

    if resources.ib_client_factory is None and _should_auto_configure_broker_runner(env_map):
        resources.ib_client_factory = _build_broker_runner_client_factory(
            env_map, resources.redis_manager
        )

    if (
        resources.ib_client_supervisor is None
        and resources.ib_client_factory is not None
    ):
        resources.ib_client_supervisor = BrokerClientSupervisor(
            resources.ib_client_factory,
            name="orders-service",
        )

    repository = resources.repository
    publisher = resources.publisher

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = None
        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle
        if audit_reporter is not None:
            await audit_reporter.start()
            install_audit_log_handler(audit_reporter, service="orders")
        app.state.audit_reporter = audit_reporter

        redis_client = None
        registrar: ServiceRegistrar | None = None
        registration_config: ServiceRegistrationConfig | None = None
        background_tasks: list[asyncio.Task[None]] = []
        if resources.redis_manager is not None:
            try:
                redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            except Exception:
                LOGGER.exception(
                    "Failed to initialise Redis client; orders service will continue and retry in background"
                )
                redis_client = None
            app.state.redis_client = redis_client
            if publisher is None:
                publisher_obj = PubSubChannel(resources.redis_manager)
            else:
                publisher_obj = publisher
            if settings.service_registry_enabled:
                if hasattr(resources.redis_manager, "get_client"):
                    registration_config = ServiceRegistrationConfig(
                        name=settings.service_registry_name,
                        registry_key=settings.service_registry_key,
                        url=settings.service_registry_url,
                        scheme=settings.service_registry_scheme,
                        host=settings.service_registry_host,
                        port=settings.service_registry_port,
                        metadata=_build_registration_metadata(settings),
                        heartbeat_interval=settings.service_registry_heartbeat,
                    )
                else:  # pragma: no cover - defensive branch for stubs
                    LOGGER.warning(
                        "Redis manager does not expose get_client(); skipping service discovery registration",
                    )

            if redis_client is not None and registration_config is not None:
                registrar = ServiceRegistrar(
                    resources.redis_manager,
                    registration_config,
                    retry_attempts=settings.service_registry_registration_attempts,
                )
                try:
                    await registrar.start()
                    app.state.service_registrar = registrar
                except Exception:
                    LOGGER.exception("Failed to start orders service registrar")
                    registrar = None

            async def _bootstrap_redis() -> None:
                nonlocal registrar
                delay = 1.0
                max_delay = 30.0
                while True:
                    ok = await resources.redis_manager.ensure_connected()
                    if ok:
                        try:
                            app.state.redis_client = await resources.redis_manager.get_client()
                        except Exception:
                            await asyncio.sleep(0.5)
                            continue
                        if (
                            registration_config is not None
                            and settings.service_registry_enabled
                            and registrar is None
                        ):
                            registrar = ServiceRegistrar(
                                resources.redis_manager,
                                registration_config,
                                retry_attempts=settings.service_registry_registration_attempts,
                            )
                            try:
                                await registrar.start()
                                app.state.service_registrar = registrar
                            except Exception:
                                LOGGER.exception("Failed to start orders service registrar")
                        break
                    await asyncio.sleep(delay)
                    delay = min(max_delay, delay * 2)

            background_tasks.append(asyncio.create_task(_bootstrap_redis()))
        else:
            publisher_obj = publisher

        async def _backfill_trade_attributions(service: OrderExecutionService) -> None:
            try:
                updated = await service.backfill_missing_trade_attributions()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Failed to backfill missing trade attributions on startup")
            else:
                if updated:
                    cache = getattr(service.repository, "daily_metrics_cache", None)
                    if cache is not None:
                        cache.notify(set())
                    LOGGER.info(
                        "Backfilled missing trade attributions on startup",
                        extra={
                            "event": "orders.trade_attribution.backfilled",
                            "updated_orders": updated,
                        },
                    )

        database_engine = None
        if repository is None:
            if resources.database_factory is None:
                raise RuntimeError("Orders repository requires a database factory or explicit instance")
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            session_factory = database_engine.session_factory()
            repository_obj = OrderRepository(session_factory)
        else:
            repository_obj = repository

        option_changes = None
        if resources.redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            option_changes = ChangeSignals(resources.redis_manager)
        repository_obj.signals = option_changes
        from ati_shared_sdk.common.change_workers import notifying_sessions
        option_sessions = notifying_sessions(repository_obj.session_factory, option_changes)
        writer_repository = resources.option_writer_repository
        if writer_repository is None:
            writer_repository = OptionWriterLeaseRepository(option_sessions)
        if option_changes is not None and hasattr(writer_repository, 'signals'):
            writer_repository.signals = option_changes
        app.state.option_writer_service = OptionWriterLeaseService(writer_repository, resources.option_context_guard)
        app.state.option_journal_collector = resources.option_journal_collector or OptionJournalCollector(
            option_sessions, option_runner_client or getattr(resources.option_context_guard, "client", None),
            resources.option_context_guard)
        if resources.option_journal_collector is None and resources.redis_manager is not None:
            app.state.option_journal_collector.signals = option_changes
        if resources.option_journal_collector is None and option_account is not None:
            if repository is None:
                from .options_external_close import ensure_schema
                await ensure_schema(option_sessions)
            app.state.option_journal_collector.account = option_account
        app.state.option_ownership_service = OptionOwnershipService(
            resources.option_ownership_repository or OptionOwnershipRepository(option_sessions),
            resources.option_context_guard, option_runner_client or getattr(resources.option_context_guard, "client", None),
            collector=app.state.option_journal_collector)
        app.state.option_terminal_service = OptionTerminalService(app.state.option_ownership_service)
        app.state.option_lifecycle_service = OptionLifecycleAllocationService(app.state.option_ownership_service, option_account)
        app.state.option_group_service = OptionGroupService(
            resources.option_group_repository or OptionOrderGroupRepository(option_sessions),
            guard=resources.option_context_guard, risk=option_risk,
            runner=option_runner_client or getattr(resources.option_context_guard, "client", None), signals=option_changes)
        if resources.redis_manager is not None and option_auth.outbound_token('orders'):
            from ati_shared_sdk.common.options.intraday_paper import PaperEntryAuthorityClient
            options_resolver = ServiceConfigResolver('options', discovery=RedisServiceDiscovery(resources.redis_manager))
            app.state.option_paper_authority_client = PaperEntryAuthorityClient('', service_token=option_auth.outbound_token('orders'),
                timeout=2, base_url_resolver=options_resolver.endpoint.resolve)
            app.state.option_group_service.paper_authority = app.state.option_paper_authority_client
        app.state.option_emergency_service = OptionEmergencyService(app.state.option_group_service,
            ownership=app.state.option_ownership_service, terminal=app.state.option_terminal_service,
            collector=app.state.option_journal_collector, market=option_market, signals=option_changes,
            pubsub=PubSubChannel(resources.redis_manager) if resources.redis_manager is not None else None)
        app.state.option_group_service.emergency = app.state.option_emergency_service
        if option_changes is not None and option_account is not None and app.state.option_ownership_service.runner is not None:
            background_tasks.append(asyncio.create_task(app.state.option_lifecycle_service.run(option_changes),
                name='orders.option-broker-lifecycle'))
        if env_map.get("ORDERS_OPTIONS_DISPATCH_ENABLED", "").lower() in _TRUTHY:
            app.state.option_dispatch_tasks = [
                asyncio.create_task(app.state.option_journal_collector.run(), name="orders.option-events"),
                asyncio.create_task(app.state.option_emergency_service.run(), name="orders.option-emergency"),
                asyncio.create_task(app.state.option_group_service.run(), name="orders.option-dispatch"),
            ]
            background_tasks.extend(app.state.option_dispatch_tasks)
        from .exposure_dispatch import ExposureDispatchRepository
        app.state.exposure_dispatch_repository = (resources.exposure_admission.repository if resources.exposure_admission is not None
                                                  else ExposureDispatchRepository(option_sessions))
        app.state.exposure_dispatch_guard = resources.option_context_guard
        exposure_admission = resources.exposure_admission
        if exposure_admission is None and cash_policies_json is not None:
            from .exposure_providers import build_cash_admission
            exposure_admission = build_cash_admission(app.state.exposure_dispatch_repository,
                policies_json=cash_policies_json,
                runner=option_runner_client or getattr(resources.option_context_guard, "client", None),
                guard=resources.option_context_guard, account=option_account, risk=exposure_risk)

        trade_log_repository = resources.trade_log_repository
        if trade_log_repository is None:
            trade_log_repository = TradeLogRepository(repository_obj.session_factory)

        resources.repository = repository_obj
        resources.trade_log_repository = trade_log_repository
        resources.publisher = publisher_obj

        try:
            await repository_obj.ensure_sim_persistence_columns()
        except Exception:
            LOGGER.exception("Failed to ensure simulation persistence columns on orders table")
        try:
            await repository_obj.ensure_broker_neutral_columns()
        except Exception:
            LOGGER.exception("Failed to ensure broker-neutral columns on orders table")
        try:
            await repository_obj.ensure_trade_attribution_columns()
        except Exception:
            LOGGER.exception("Failed to ensure trade attribution columns on orders table")
        try:
            await repository_obj.ensure_option_contract_columns()
        except Exception:
            LOGGER.exception("Failed to ensure option contract columns on orders table")
        await repository_obj.validate_adapter_schema()
        if repository is None:
            try:
                await repository_obj.ensure_crypto_strategy_schema()
            except Exception:
                LOGGER.exception("Failed to ensure the crypto strategy schema")

        assessment_gate=resources.assessment_gate
        if assessment_gate is None and callable(getattr(repository_obj,'session_factory',None)):
            from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,NativeAssessmentClient,NativeAssessmentGate,native_binding_reader
            copilot_resolver=ServiceConfigResolver('copilot',discovery=RedisServiceDiscovery(resources.redis_manager) if resources.redis_manager is not None else None,
                explicit_base_url=env_map.get('ORDERS_COPILOT_URL'))
            copilot_client=NativeAssessmentClient(copilot_resolver.endpoint.resolve,option_auth.outbound_token('orders'))
            assessment_gate=NativeAssessmentGate(AssessmentRepository(repository_obj.session_factory),'orders',copilot_client.evaluate,copilot_client.validate,binding_reader=native_binding_reader())
        service = OrderExecutionService(
            repository_obj,
            settings,
            ib_client_factory=resources.ib_client_factory,
            publisher=publisher_obj,
            ib_client_supervisor=resources.ib_client_supervisor,
            redis_manager=resources.redis_manager,
            market_auto_cancel_delay=settings.market_auto_cancel_delay_seconds,
            exposure_admission=exposure_admission,
            guarded_runner_client=option_runner_client or getattr(resources.option_context_guard, "client", None),
            change_signals=option_changes,
            assessment_gate=assessment_gate,
        )

        option_copilot=OptionCopilot(option_sessions,assessment_gate,option_risk)
        app.state.option_group_service.copilot=option_copilot
        app.state.option_journal_collector.copilot=option_copilot
        app.state.order_service = service
        from src.orders.performance_service import (
            persisted_account_scope_provider, active_adapter_provider, active_manifest_provider,
        )
        repository_obj.performance_adapter_provider = active_adapter_provider(resources.redis_manager)
        repository_obj.performance_manifest_provider = active_manifest_provider(resources.ib_client_factory)
        repository_obj.performance_account_scope_provider = persisted_account_scope_provider(
            resources.ib_client_factory, internal_token=str(env_map.get("BROKER_RUNNER_ADMIN_TOKEN") or ""),
        )
        from .daily_metrics_cache import DailyMetricsCache, binding_version_provider
        repository_obj.daily_metrics_cache = DailyMetricsCache(
            repository_obj,
            binding_version_provider(repository_obj, repository_obj.performance_adapter_provider),
        )
        background_tasks.append(asyncio.create_task(
            repository_obj.daily_metrics_cache.run(
                PubSubChannel(resources.redis_manager) if resources.redis_manager is not None else None,
                binding_channel=f"{env_map.get('BROKER_RUNNER_EVENT_CHANNEL_PREFIX', 'broker_runner')}.account_binding.changed",
                publish=service._publish_cached_spec_daily_metrics,
                changes=option_changes,
                order_channels=tuple(service._channel(channel) for channel in (
                    settings.redis_status_channel, settings.redis_fill_channel,
                )),
            ), name="orders.spec-daily-snapshot"))
        app.state.order_repository = repository_obj
        app.state.trade_log_repository = trade_log_repository
        app.state.resources = resources
        app.state.settings = settings
        app.state.redis_manager = resources.redis_manager
        app.state.database_factory = resources.database_factory
        app.state.ib_client_factory = resources.ib_client_factory
        app.state.ib_client_supervisor = resources.ib_client_supervisor
        app.state.publisher = publisher_obj

        callback_inbox = None
        if database_engine is not None and option_changes is not None and option_runner_client is not None:
            from .callback_inbox import CallbackInbox
            callback_inbox = CallbackInbox(option_sessions, option_runner_client,
                service.apply_retained_trade_callback, option_changes)
            await callback_inbox.ensure_schema()
            service._retained_callback_delivery = True
        await service.startup()
        app.state.readiness_signals = option_changes
        if callback_inbox is not None:
            background_tasks.append(asyncio.create_task(callback_inbox.run(), name="orders.retained-broker-callbacks"))
        if exposure_admission is not None:
            from .cash_callback_settlement import CashCallbackSettlement
            app.state.cash_callback_settlement = CashCallbackSettlement(service)
            background_tasks.append(asyncio.create_task(app.state.cash_callback_settlement.run(), name="orders.cash-callback-settlement"))
        background_tasks.append(
            asyncio.create_task(
                _backfill_trade_attributions(service),
                name="orders_trade_attribution_backfill",
            )
        )

        try:
            yield
        except asyncio.CancelledError:
            LOGGER.info("Orders service lifespan cancelled; shutting down")
        finally:
            for task in background_tasks:
                task.cancel()
            app.state.option_dispatch_tasks = []
            if background_tasks:
                await asyncio.gather(*background_tasks, return_exceptions=True)
            await service.shutdown()
            if (paper_client := getattr(app.state, 'option_paper_authority_client', None)) is not None:
                await paper_client.aclose()
            if option_changes is not None:
                await option_changes.close()
            app.state.option_journal_collector = None
            app.state.option_ownership_service = None
            app.state.option_terminal_service = None
            app.state.option_emergency_service = None
            app.state.option_group_service = None
            app.state.cash_callback_settlement = None
            app.state.exposure_dispatch_repository = None
            app.state.exposure_dispatch_guard = None
            if option_guard_client is not None:
                await option_guard_client.close()
            if option_runner_client is not None:
                await option_runner_client.close()
            if owns_option_risk:
                await option_risk.close()
            if owns_option_account:
                await option_account.close()
            if owns_option_market:
                await option_market.close()
            if exposure_risk is not None:
                await exposure_risk.close()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister orders service from Redis")
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                await database_engine.dispose()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None
            if logger_handle is not None:
                close = getattr(logger_handle, "close", None)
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
    app.state.options_service_auth = option_auth
    app.state.option_dispatch_enabled = env_map.get("ORDERS_OPTIONS_DISPATCH_ENABLED", "").lower() in _TRUTHY
    app.state.option_dispatch_tasks = []
    app.state.cash_callback_settlement = None
    app.state.exposure_dispatch_repository = getattr(resources.exposure_admission, "repository", None)
    app.state.exposure_dispatch_guard = resources.option_context_guard
    app.state.option_journal_collector = resources.option_journal_collector
    app.state.option_group_service = (OptionGroupService(resources.option_group_repository,
        guard=resources.option_context_guard, risk=option_risk,
        runner=option_runner_client or getattr(resources.option_context_guard, "client", None)) if resources.option_group_repository is not None else None)
    app.state.option_ownership_service = (OptionOwnershipService(resources.option_ownership_repository,
        resources.option_context_guard, option_runner_client or getattr(resources.option_context_guard, "client", None))
        if resources.option_ownership_repository is not None else None)
    app.state.option_terminal_service = (OptionTerminalService(app.state.option_ownership_service)
        if app.state.option_ownership_service is not None else None)
    app.state.option_lifecycle_service = (OptionLifecycleAllocationService(app.state.option_ownership_service, option_account)
        if app.state.option_ownership_service is not None else None)
    app.state.option_emergency_service = (OptionEmergencyService(app.state.option_group_service,
        ownership=app.state.option_ownership_service, terminal=app.state.option_terminal_service,
        collector=app.state.option_journal_collector, market=option_market)
        if app.state.option_group_service is not None and app.state.option_terminal_service is not None else None)
    if app.state.option_group_service is not None:
        app.state.option_group_service.emergency = app.state.option_emergency_service
    app.state.option_writer_service = (OptionWriterLeaseService(resources.option_writer_repository, resources.option_context_guard)
                                      if resources.option_writer_repository is not None else None)
    app.add_exception_handler(OptionDomainError, option_error_response)

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    install_audit_http_middleware(app, service="orders", reporter=audit_reporter)

    include_routes(app)

    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
