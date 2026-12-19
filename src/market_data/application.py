"""FastAPI application factory for the Market Data API service."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
from typing import Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.broker import BrokerClientSupervisor, BrokerRunnerClient
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.common.docs_ui import configure_redoc_docs
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware
from ati_shared_sdk.shared import ServiceConfigResolver
from .config import (
    MarketDataApiSettings,
    MarketDataServiceSettings,
    load_market_data_api_settings,
    load_market_data_example_defaults,
    load_market_data_settings,
)
from .environment import ensure_market_data_env_loaded
from .query import MarketDataQueryService
from .resources import MarketDataApiResources
from .service import MarketDataService
from .history_cache import HistoryCacheManager
from .routes import include_routes
from .options_service import OptionMarketService
from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.http_errors import option_error_response

__all__ = ["create_app"]


LOGGER = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _float_env(
    env: Mapping[str, str],
    key: str,
    default: float,
    *,
    minimum: float | None = None,
) -> float:
    value = env.get(key)
    if value is None or not str(value).strip():
        return default
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        LOGGER.warning("Invalid float value for %s: %s", key, value)
        return default
    if minimum is not None:
        return max(minimum, parsed)
    return parsed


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
        bool_value = None
        if value:
            candidate = value.strip().lower()
            if candidate in _TRUTHY:
                bool_value = True
            elif candidate in _FALSY:
                bool_value = False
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
    flag = env.get("MARKET_DATA_AUTO_CONFIGURE_REDIS")
    if flag is None:
        return "MARKET_DATA_REDIS_URL" in env or "REDIS_URL" in env

    normalized = flag.strip().lower()
    if not normalized:
        return True
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return True


def _auto_configure_redis_manager(
    resources: MarketDataApiResources,
    env: Mapping[str, str],
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("MARKET_DATA_REDIS_URL") or env.get("REDIS_URL")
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


def _build_broker_runner_client_factory(
    env: Mapping[str, str],
    redis_manager: RedisClientManager | None,
    *, options_service_token: str | None = None,
) -> BrokerRunnerClient:
    base_url = (
        env.get("MARKET_DATA_BROKER_RUNNER_URL")
        or env.get("BROKER_RUNNER_URL")
        or "http://broker-runner-service:8115"
    )
    resolver = ServiceConfigResolver(
        "broker-runner",
        explicit_base_url=base_url,
        explicit_channel_prefix=env.get("BROKER_RUNNER_EVENT_CHANNEL_PREFIX", "broker_runner"),
        explicit_channels={
            "trade_updates": "broker_runner.trade_updates",
            "position_snapshots": "broker_runner.position_snapshots",
            "connection_state": "broker_runner.connection_state",
        },
    )
    request_timeout = _float_env(
        env,
        "MARKET_DATA_BROKER_RUNNER_REQUEST_TIMEOUT_SECONDS",
        20.0,
        minimum=1.0,
    )
    historical_timeout = _float_env(
        env,
        "MARKET_DATA_IB_HISTORICAL_TIMEOUT_SECONDS",
        300.0,
        minimum=request_timeout,
    )
    market_data_timeout = _float_env(
        env,
        "MARKET_DATA_BROKER_RUNNER_MARKET_DATA_TIMEOUT_SECONDS",
        historical_timeout + 30.0,
        minimum=historical_timeout,
    )
    return BrokerRunnerClient(
        resolver,
        redis_manager=redis_manager,
        timeout=request_timeout,
        market_data_timeout=market_data_timeout,
        options_service_token=options_service_token,
    )


def _symbol_channel_pattern(settings: MarketDataServiceSettings, base: str) -> str:
    channel = settings.channel_name(base).strip()
    if not channel:
        return "*"
    if any(token in channel for token in ("*", "?")):
        return channel
    return f"{channel}-*"


def _build_registration_metadata(
    api_settings: MarketDataApiSettings, service_settings: MarketDataServiceSettings
) -> dict[str, str]:
    rest_config = ServiceRestConfig(
        base_url=resolve_service_base_url(
            api_settings.service_registry_url,
            api_settings.service_registry_scheme,
            api_settings.service_registry_host,
            api_settings.service_registry_port,
        )
    )
    redis_config = ServiceRedisConfig(
        channel_prefix=service_settings.redis_channel_prefix,
        channels={
            "dom": service_settings.redis_dom_channel,
            "ticker": service_settings.redis_ticker_channel,
            "latest_price": service_settings.redis_latest_price_channel,
            "bar": service_settings.redis_bar_channel,
        },
        channel_patterns={
            "dom": _symbol_channel_pattern(
                service_settings, service_settings.redis_dom_channel
            ),
            "ticker": _symbol_channel_pattern(
                service_settings, service_settings.redis_ticker_channel
            ),
            "latest_price": _symbol_channel_pattern(
                service_settings, service_settings.redis_latest_price_channel
            ),
            "bar": _symbol_channel_pattern(
                service_settings, service_settings.redis_bar_channel
            ),
        },
    )
    config_metadata = ServiceConfigMetadata(rest=rest_config, redis=redis_config)
    extra_metadata: dict[str, str] = {}
    if api_settings.service_registry_restart_mode:
        extra_metadata["restart_mode"] = api_settings.service_registry_restart_mode
    if api_settings.service_registry_docker_container:
        extra_metadata["docker_container"] = (
            api_settings.service_registry_docker_container
        )
    if api_settings.service_registry_docker_host:
        extra_metadata["docker_host"] = api_settings.service_registry_docker_host

    return build_service_metadata(
        version=api_settings.version,
        docs_url=api_settings.docs_url,
        openapi_url=api_settings.openapi_url,
        config=config_metadata,
        extra_metadata=extra_metadata or None,
    )


def create_app(
        settings: MarketDataApiSettings | None = None,
        resources: MarketDataApiResources | None = None,
    ) -> FastAPI:
    """Create and configure the Market Data API FastAPI application."""

    ensure_market_data_env_loaded()

    baseline_env = load_market_data_example_defaults()
    env_map: dict[str, str] = dict(baseline_env)
    env_map.update(os.environ)
    audit_reporter = build_audit_reporter_from_env(
        env_map, service="market_data",
        discovery_provider=lambda: (
            RedisServiceDiscovery(
                resources.redis_manager,
                registry_key=env_map.get("SERVICE_DISCOVERY_REGISTRY_KEY") or settings.service_registry_key,
            )
            if resources.redis_manager is not None else None
        ),
    )

    if settings is None:
        settings = load_market_data_api_settings(env_map)
    provided_resources = resources
    resources = resources or MarketDataApiResources()
    if provided_resources is None:
        _auto_configure_redis_manager(resources, env_map)
    option_auth = (OptionServiceAuth(resources.options_service_tokens) if resources.options_service_tokens is not None
                   else OptionServiceAuth.from_json(env_map.get("ATI_OPTIONS_SERVICE_TOKENS")))
    option_runner = resources.option_runner_client
    owns_option_runner = option_runner is None and bool(option_auth.outbound_token("market"))
    if owns_option_runner:
        option_runner = _build_broker_runner_client_factory(env_map, resources.redis_manager,
            options_service_token=option_auth.outbound_token("market"))

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="market_data_service",
            app_name=settings.app_name,
            fallback_module_name="market_data_service",
        )

    if (
        resources.logging_config is not None
        and resources.logging_config.handler_logger_name is None
    ):
        resources.logging_config.handler_logger_name = "src.market_data"

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger_handle = None
        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle
        if audit_reporter is not None:
            await audit_reporter.start()
        app.state.audit_reporter = audit_reporter

        market_settings = resources.market_data_service_settings or load_market_data_settings(env_map)
        resources.market_data_service_settings = market_settings

        desired_base_path = Path(market_settings.persistence.base_path)
        if resources.base_path != desired_base_path:
            resources.base_path = desired_base_path
            resources.base_path.mkdir(parents=True, exist_ok=True)
            resources.indexer = None
            resources.provider = None

        LOGGER.info(
            "Starting Market Data service",
            extra={
                "app_name": settings.app_name,
                "base_path": str(resources.base_path),
                "redis_enabled": resources.redis_manager is not None,
                "service_registry_enabled": settings.service_registry_enabled,
            },
        )

        redis_client = None
        registrar: ServiceRegistrar | None = None
        redis_manager_for_cleanup = resources.redis_manager
        active_redis_manager = resources.redis_manager
        if active_redis_manager is not None:
            try:
                redis_client = await active_redis_manager.init_pool()
            except RedisDependencyError as exc:  # pragma: no cover - optional dependency
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            except Exception:  # pragma: no cover - network/runtime failures
                LOGGER.exception(
                    "Failed to initialise Redis client; disabling Redis-backed features"
                )
                active_redis_manager = None
                resources.redis_manager = None
            else:
                app.state.redis_client = redis_client
                if settings.service_registry_enabled:
                    if hasattr(active_redis_manager, "get_client"):
                        registration = ServiceRegistrationConfig(
                            name=settings.service_registry_name,
                            registry_key=settings.service_registry_key,
                            url=settings.service_registry_url,
                            scheme=settings.service_registry_scheme,
                            host=settings.service_registry_host,
                            port=settings.service_registry_port,
                            metadata=_build_registration_metadata(
                                settings, market_settings
                            ),
                            heartbeat_interval=settings.service_registry_heartbeat,
                        )
                        registrar = ServiceRegistrar(
                            active_redis_manager,
                            registration,
                            retry_attempts=settings.service_registry_registration_attempts,
                        )
                    else:  # pragma: no cover - defensive branch for stubs
                        LOGGER.warning(
                            "Redis manager does not expose get_client(); skipping service discovery registration",
                        )

        app.state.market_data_provider = None
        app.state.market_data_indexer = None
        app.state.resources = resources
        app.state.settings = settings

        publisher = resources.redis_pubsub
        if publisher is None and active_redis_manager is not None:
            publisher = PubSubChannel(active_redis_manager)
        resources.redis_pubsub = publisher
        ib_factory = resources.ib_client_factory or (
            lambda: _build_broker_runner_client_factory(env_map, active_redis_manager)
        )
        if resources.ib_client_supervisor is None and ib_factory is not None:
            resources.ib_client_supervisor = BrokerClientSupervisor(
                ib_factory,
                name="market-data-service",
            )
        resources.persistence_worker = None

        market_service = resources.market_data_service or MarketDataService(
            market_settings,
            ib_client_factory=ib_factory,
            publisher=publisher,
            persistence=None,
            historical_provider=None,
            ib_client_supervisor=resources.ib_client_supervisor,
            redis_manager=active_redis_manager,
        )
        resources.market_data_service = market_service
        market_changes = None
        if active_redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            market_changes = ChangeSignals(active_redis_manager)
            market_service.change_signals = market_changes
        app.state.market_data_service = market_service
        app.state.readiness_signals = market_changes
        app.state.ib_client_supervisor = resources.ib_client_supervisor
        history_cache_manager = resources.history_cache_manager
        if history_cache_manager is None:
            history_cache_manager = HistoryCacheManager(
                redis_manager=active_redis_manager,
                max_bars=getattr(
                    market_settings, "redis_bar_cache_max_records", None
                )
                or 50_000,
                ttl_seconds=getattr(
                    market_settings, "redis_cache_ttl_seconds", None
                )
                or 2_592_000,
                fetcher=market_service.fetch_direct_bars,
            )
            resources.history_cache_manager = history_cache_manager
        history_cache_manager.signals = market_changes
        setattr(market_service, "_history_cache_manager", history_cache_manager)
        app.state.history_cache_manager = history_cache_manager
        app.state.market_data_query = MarketDataQueryService(
            history_cache_manager,
            default_timeframe=settings.default_timeframe,
        )

        if resources.auto_start_market_data_service:
            try:
                await market_service.startup()
            except Exception:
                LOGGER.exception("Failed to start market data streaming service")

        if registrar is not None:
            await registrar.start()
            app.state.service_registrar = registrar

        try:
            yield
        except asyncio.CancelledError:
            LOGGER.info("Market data service lifespan cancelled; shutting down")
        finally:
            if app.state.option_market_service is not None:
                await app.state.option_market_service.aclose()
            app.state.option_market_service = None
            if resources.market_data_service is not None:
                try:
                    await resources.market_data_service.shutdown()
                except Exception:
                    LOGGER.exception('Failed to shut down market data streaming service')
            if resources.history_cache_manager is not None:
                try:
                    await resources.history_cache_manager.shutdown()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to shut down history cache manager")
            if market_changes is not None:
                await market_changes.close()
                market_service.change_signals = None
            if owns_option_runner:
                await option_runner.close()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister market data service from Redis")
            if redis_manager_for_cleanup is not None:
                try:
                    await redis_manager_for_cleanup.close()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to close Redis client manager")
            if logger_handle is not None:
                close = getattr(logger_handle, "close", None)
                if callable(close):
                    close()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None

            LOGGER.info("Market Data service shutdown complete")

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
    from .model_inputs import ModelReferenceSource, BrokerModelReferenceSource
    model_path, model_sha = env_map.get("ATI_OPTIONS_MODEL_REFERENCE_FILE"), env_map.get("ATI_OPTIONS_MODEL_REFERENCE_SHA256")
    model_source = ModelReferenceSource(model_path,model_sha) if model_path or model_sha else BrokerModelReferenceSource()
    app.state.option_market_service = OptionMarketService(option_runner,model_source=model_source)
    app.add_exception_handler(OptionDomainError, option_error_response)

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    install_audit_http_middleware(app, service="market_data", reporter=audit_reporter)

    if settings.cors_enabled:
        allow_origins = settings.cors_allow_origins or ("*",)
        allow_methods = settings.cors_allow_methods or ("*",)
        allow_headers = settings.cors_allow_headers or ("*",)
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(allow_origins),
            allow_methods=list(allow_methods),
            allow_headers=list(allow_headers),
        )

    lab_origin = os.environ.get('MARKET_DATA_STRATEGY_LAB_ORIGIN', '').strip()
    if lab_origin:
        parsed = urlparse(lab_origin)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError('MARKET_DATA_STRATEGY_LAB_ORIGIN must be an HTTPS origin')

        @app.middleware('http')
        async def strategy_lab_read_only(request: Request, call_next):
            if request.headers.get('origin') != lab_origin:
                return await call_next(request)
            if request.url.path not in {'/healthz', '/market/availability', '/market/historical'}:
                return JSONResponse({'error': 'Route unavailable to Strategy Lab'}, status_code=403)
            cors = {'Access-Control-Allow-Origin': lab_origin, 'Vary': 'Origin'}
            if request.method == 'OPTIONS' and request.headers.get('access-control-request-method') == 'GET':
                return Response(status_code=204, headers={**cors, 'Access-Control-Allow-Methods': 'GET',
                    'Access-Control-Allow-Private-Network': 'true'})
            if request.method != 'GET' or (request.url.path == '/market/historical' and
                    request.query_params.getlist('schedule_backfill') != ['false']):
                return JSONResponse({'error': 'Read-only request required'}, status_code=403, headers=cors)
            response = await call_next(request)
            response.headers.update(cors)
            return response

    include_routes(app)

    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
