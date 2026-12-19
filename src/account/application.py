"""FastAPI application factory for the Account service."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
    stop_discovered_service_clients,
)
from ati_shared_sdk.shared import ServiceConfigResolver
from ati_shared_sdk.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ati_shared_sdk.redis_client.manager import RedisDependencyError
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware

from .config import (
    AccountServiceSettings,
    load_account_example_defaults,
    load_account_settings,
)
from .environment import ensure_account_env_loaded
from .resources import AccountServiceResources
from .routes import include_routes
from .service import AccountDataService
from .options_repository import OptionAccountRepository
from .options_projection import RunnerAccountEvidence
from .options_service import OptionAccountEvidenceService
from ati_shared_sdk.common.options.http_errors import option_error_response
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from src.account.watchlist_repository import WatchlistRepository

__all__ = ["create_app"]


LOGGER = logging.getLogger(__name__)


_TRUTHY = {"1", "true", "yes", "on"}


def _auto_configure_database_factory(
    resources: AccountServiceResources, env: Mapping[str, str]
) -> None:
    if resources.database_factory is not None or not str(env.get("MARIADB_URL") or "").strip():
        return
    settings = DatabaseSettings.from_env(env=env)
    resources.database_factory = lambda: create_async_engine(settings)


def _should_auto_configure_broker_runner(env: Mapping[str, str]) -> bool:
    """Determine whether automatic broker runner client configuration is enabled."""

    raw = env.get("ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER")
    if raw is None:
        return True
    return raw.strip().lower() in _TRUTHY


def _build_broker_runner_client_factory(
    env: Mapping[str, str],
    redis_manager: RedisClientManager | None,
    *, options_service_token: str | None = None,
) -> Callable[[], BrokerRunnerClient]:
    base_url = (
        env.get("ACCOUNT_BROKER_RUNNER_URL")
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
        # A complete native account read includes retained activities followed
        # by current funds/positions/orders; the default 20s cuts it off.
        return BrokerRunnerClient(resolver, redis_manager=redis_manager,
            options_service_token=options_service_token, timeout=60.0)

    return factory


def _build_registration_metadata(settings: AccountServiceSettings) -> dict[str, str]:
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
            "account": settings.redis_account_channel,
            "positions": settings.redis_positions_channel,
            "position_pricing": settings.redis_position_prices_channel,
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
        if normalized == "socket_connect_timeout":
            try:
                settings.socket_connect_timeout = float(value)
            except ValueError:
                LOGGER.warning(
                    "Invalid socket_connect_timeout value in REDIS_URL: %s", value
                )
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
    raw = env.get("ACCOUNT_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "ACCOUNT_REDIS_URL" in env or "REDIS_URL" in env


def _auto_configure_redis_manager(
    resources: AccountServiceResources, env: Mapping[str, str]
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("ACCOUNT_REDIS_URL") or env.get("REDIS_URL")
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


def create_app(
    settings: AccountServiceSettings | None = None,
    resources: AccountServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Account FastAPI application."""

    ensure_account_env_loaded()

    baseline_env = load_account_example_defaults()
    env_map: dict[str, str] = dict(baseline_env)
    env_map.update(os.environ)
    audit_reporter = build_audit_reporter_from_env(
        env_map, service="account",
        discovery_provider=lambda: getattr(app.state, "service_discovery", None),
    )

    if settings is None:
        settings = load_account_settings(env_map)
    provided_resources = resources
    resources = resources or AccountServiceResources()
    option_auth = (OptionServiceAuth(resources.options_service_tokens) if resources.options_service_tokens is not None
                   else OptionServiceAuth.from_json(env_map.get("ATI_OPTIONS_SERVICE_TOKENS")))
    option_runner_client = None
    discover_option_ownership = resources.option_orders_ownership is None and bool(option_auth.outbound_token("account"))
    if resources.option_broker_evidence is None and option_auth.outbound_token("account"):
        option_runner_client = _build_broker_runner_client_factory(env_map, None,
            options_service_token=option_auth.outbound_token("account"))()
        resources.option_broker_evidence = RunnerAccountEvidence(option_runner_client)

    if provided_resources is None:
        _auto_configure_redis_manager(resources, env_map)
        _auto_configure_database_factory(resources, env_map)

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="account_service",
            app_name=settings.app_name,
            fallback_module_name="account_service",
        )

    subscription_queue = None
    if settings.subscription_queue_name:
        subscription_queue = resources.queues.get(settings.subscription_queue_name)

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
            name="account-service",
        )

    account_service = AccountDataService(
        settings,
        ib_client_factory=resources.ib_client_factory,
        redis_manager=resources.redis_manager,
        command_queue=subscription_queue,
        ib_client_supervisor=resources.ib_client_supervisor,
    )

    market_data_helper = resources.market_data_helper
    market_data_config_resolver: ServiceConfigResolver | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal market_data_helper, market_data_config_resolver
        logger = None
        client_bootstrap: DiscoveredServiceClientBootstrap | None = None
        client_bootstrap_task: asyncio.Task[None] | None = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger
        if audit_reporter is not None:
            await audit_reporter.start()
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
                    "Failed to initialise Redis client; account service will continue and retry in background"
                )
                redis_client = None
            app.state.redis_client = redis_client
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
                    LOGGER.exception("Failed to start account service registrar")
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
                                LOGGER.exception("Failed to start account service registrar")
                        break
                    await asyncio.sleep(delay)
                    delay = min(max_delay, delay * 2)

            background_tasks.append(asyncio.create_task(_bootstrap_redis()))

        app.state.queues = dict(resources.queues)

        database_engine = None
        if resources.database_factory is not None:
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            app.state.watchlist_repository = WatchlistRepository(
                create_session_factory(database_engine)
            )
            if resources.option_account_repository is None:
                app.state.option_account_service = OptionAccountEvidenceService(
                    OptionAccountRepository(database_engine.session_factory()),
                    broker=resources.option_broker_evidence,
                    orders=resources.option_orders_ownership,
                )

        option_signals = None
        if resources.redis_manager is not None and app.state.option_account_service is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            option_signals = ChangeSignals(resources.redis_manager)
            app.state.option_account_service.repository.signals = option_signals

        app.state.account_service = account_service

        market_data_channels = {
            key: value
            for key, value in {
                "ticker": settings.market_data_ticker_channel,
                "latest_price": settings.market_data_latest_price_channel,
            }.items()
            if value
        }

        def _market_data_helper_factory(
            resolver: ServiceConfigResolver,
        ) -> MarketDataSubscriptionBootstrapper:
            endpoint = resolver.endpoint
            return MarketDataSubscriptionBootstrapper(
                "",
                timeout=settings.market_data_rest_timeout,
                base_url_resolver=endpoint.resolve if endpoint is not None else None,
            )

        async def _bind_discovered_clients(
            discovery: object | None,
            clients: Mapping[str, object],
            resolvers: Mapping[str, ServiceConfigResolver],
        ) -> None:
            nonlocal market_data_helper, market_data_config_resolver
            ownership = clients.get("option_orders_client")
            if discover_option_ownership and ownership is not None:
                resources.option_orders_ownership = ownership
                if app.state.option_account_service is not None:
                    app.state.option_account_service.orders = ownership
            resolver = resolvers.get("market_data_helper")
            if resolver is not None:
                market_data_config_resolver = resolver
                app.state.market_data_config_resolver = resolver
                if resolver.endpoint is not None:
                    app.state.market_data_endpoint = resolver.endpoint
                try:
                    market_data_config = await resolver.resolve(force=True)
                except Exception:
                    LOGGER.exception(
                        "Failed to resolve account market-data configuration"
                    )
                    market_data_config = resolver.current
                resolved_channel_prefix = (
                    market_data_config.redis.channel_prefix
                    if market_data_config.redis.channel_prefix is not None
                    else settings.market_data_channel_prefix
                )
                resolved_latest_price_channel = (
                    market_data_config.redis.channels.get("latest_price")
                    or settings.market_data_latest_price_channel
                    or "market.price.latest"
                )
                channel_prefix_value = (resolved_channel_prefix or "").strip()
                latest_price_channel_base = resolved_latest_price_channel
                if (
                    channel_prefix_value
                    and resolved_latest_price_channel.startswith(channel_prefix_value)
                ):
                    remainder = resolved_latest_price_channel[len(channel_prefix_value) :]
                    latest_price_channel_base = remainder or resolved_latest_price_channel
            else:
                channel_prefix_value = (settings.market_data_channel_prefix or "").strip()
                latest_price_channel_base = (
                    settings.market_data_latest_price_channel or "market.price.latest"
                )
            candidate = clients.get("market_data_helper")
            if isinstance(candidate, MarketDataSubscriptionBootstrapper):
                market_data_helper = candidate
                resources.market_data_helper = candidate
                app.state.market_data_helper = candidate
            app.state.service_discovery = discovery
            account_service.configure_market_data_helper(
                market_data_helper,
                owner_id=settings.market_data_owner_id,
                channel_prefix=channel_prefix_value or None,
                latest_price_channel=latest_price_channel_base,
            )

        ownership_specs = ()
        if discover_option_ownership:
            def ownership_factory(resolver):
                return OptionOrdersClient("", service_token=option_auth.outbound_token("account"), timeout=30,
                    base_url_resolver=resolver.endpoint.resolve)
            ownership_specs = (DiscoveredServiceClientSpec(service_name="orders", state_attr="option_orders_client",
                factory=ownership_factory),)

        client_bootstrap = DiscoveredServiceClientBootstrap(
            redis_manager=resources.redis_manager,
            app_state=app.state,
            registry_key=(
                settings.service_discovery_registry_key
                or settings.service_registry_key
            ),
            enabled=settings.service_discovery_enabled,
            specs=(
                DiscoveredServiceClientSpec(
                    service_name=settings.market_data_service_name,
                    state_attr="market_data_helper",
                    factory=_market_data_helper_factory,
                    metadata_keys=(
                        "market_data_base_url",
                        "rest_base_url",
                        "api_url",
                        "url",
                    ),
                    channel_prefix=settings.market_data_channel_prefix,
                    channels=market_data_channels,
                ),
            ) + ownership_specs,
            on_update=_bind_discovered_clients,
            logger=LOGGER,
        )
        await client_bootstrap.ensure_once()
        if resources.redis_manager is not None:
            client_bootstrap_task = asyncio.create_task(
                client_bootstrap.run_forever(),
                name="account-discovery-clients",
            )
        if market_data_helper is not None and not hasattr(app.state, "market_data_helper"):
            app.state.market_data_helper = market_data_helper
            account_service.configure_market_data_helper(
                market_data_helper,
                owner_id=settings.market_data_owner_id,
                channel_prefix=(settings.market_data_channel_prefix or "").strip() or None,
                latest_price_channel=(
                    settings.market_data_latest_price_channel or "market.price.latest"
                ),
            )

        await account_service.startup()
        if resources.redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            background_tasks.append(asyncio.create_task(
                account_service.recover_failed_market_sources(ChangeSignals(resources.redis_manager)),
                name="account-market-ready",
            ))
        if option_signals is not None:
            background_tasks.append(asyncio.create_task(app.state.option_account_service.run_source_updates(option_signals),
                name='account.option-native-financial-sources'))
            option_signals.notify('options.account')

        try:
            yield
        except asyncio.CancelledError:
            LOGGER.info("Account service lifespan cancelled; shutting down")
        finally:
            for task in background_tasks:
                task.cancel()
            if background_tasks:
                await asyncio.gather(*background_tasks, return_exceptions=True)
            if app.state.option_account_service is not None:
                await app.state.option_account_service.close()
            if option_signals is not None:
                await option_signals.close()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister account service from Redis")
            await account_service.shutdown()
            if option_runner_client is not None:
                await option_runner_client.close()
            await stop_discovered_service_clients(client_bootstrap_task, client_bootstrap)
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if database_engine is not None:
                dispose = getattr(database_engine, "dispose", None)
                if callable(dispose):
                    await dispose()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None
            for queue in app.state.queues.values():
                await queue.requeue_inflight()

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
    app.state.options_service_auth = option_auth
    app.state.option_account_service = (
        OptionAccountEvidenceService(resources.option_account_repository,
            broker=resources.option_broker_evidence, orders=resources.option_orders_ownership)
        if resources.option_account_repository is not None else None
    )
    app.add_exception_handler(OptionDomainError, option_error_response)
    app.state.resources = resources
    app.state.redis_manager = resources.redis_manager
    app.state.database_factory = resources.database_factory
    app.state.ib_client_factory = resources.ib_client_factory
    app.state.ib_client_supervisor = resources.ib_client_supervisor

    app.state.account_service = account_service

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    install_audit_http_middleware(app, service="account", reporter=audit_reporter)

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
