"""FastAPI application factory for the Strategy service."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ati_shared_sdk.app_logging.environment import build_logging_config
from ati_shared_sdk.app_logging.setup import setup_logging
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_logging import install_audit_log_handler
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    RetryPolicy,
)
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.stage_graph_runtime import StageGraphRuntime
from ati_shared_sdk.common.service_config import (
    ServiceConfigMetadata,
    ServiceRedisConfig,
    ServiceRestConfig,
    build_service_metadata,
    resolve_service_base_url,
)
from ati_shared_sdk.common.broker import BrokerRunnerClient, require_broker_capability
from ati_shared_sdk.common.broker_switch import BrokerSwitchGateReader
from ati_shared_sdk.database.engine import AsyncEngine, create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.server.docs_ui import configure_redoc_docs
from src.server.middleware import RequestIdMiddleware
from src.strategy.registry import StrategyRegistrationError
from src.strategy.repository import (
    StrategyRepository,
    StrategyRiskSettingsRepository,
)
from src.strategy.screener_repository import ScreenerResultRepository
from src.strategy.screener_service import ScreenerService
from src.strategy.watchlist_repository import WatchlistRepository
from src.strategy.screener_ai import (
    ScreenerAiConfigRepository,
    ScreenerAiConfigStore,
    ScreenerAiGenerationService,
    ScreenerAiLogStore,
    resolve_screener_ai_config_path,
    resolve_screener_ai_log_path,
)
from src.strategy.types import normalize_strategy_identifier
from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)
from ati_shared_sdk.common.discovery import RedisServiceDiscovery
from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
)
from ati_shared_sdk.data_layer import reset_data_source_manager
from src.strategy.resources import StrategyServiceResources, ProtectiveStopHandler
from src.strategy.runner import StrategyRunner
from src.strategy.orders_client import (
    AsyncOrdersClient,
    OrderSubmissionRequest,
    OrdersEventBridge,
)
from src.server.account import AccountServiceClient
from src.strategy.routes import (
    _build_dom_guardrails_runtime_config,
    _default_dom_guardrails_config_payload,
    include_routes,
)
from ati_shared_sdk.shared.service_config import ResolvedServiceConfig, ServiceConfigResolver
from .config import StrategyServiceSettings, load_strategy_service_settings
from src.server.risk import ExitIntentPayload, OrderEvaluationRequest, RiskServiceClient
from src.risk.strategy_manager import StrategyRiskManager
from .news_trade_execution_repository import NewsTradeExecutionRepository
from .stream_supervisor import StrategyStreamSupervisor
from .strategy_command_service import StrategyCommandService

try:
    from ati_shared_sdk.llm import (
        LlmLogStore,
        LlmProviderConfigRepository,
        LlmProviderConfigStore,
        LlmPromptTemplateRepository,
        LlmPromptTemplateStore,
        LlmService,
        resolve_llm_log_path,
        resolve_llm_prompt_templates_path,
        resolve_llm_provider_config_path,
    )
except ModuleNotFoundError:
    LlmLogStore = None  # type: ignore[assignment]
    LlmProviderConfigRepository = None  # type: ignore[assignment]
    LlmProviderConfigStore = None  # type: ignore[assignment]
    LlmPromptTemplateRepository = None  # type: ignore[assignment]
    LlmPromptTemplateStore = None  # type: ignore[assignment]
    LlmService = None  # type: ignore[assignment]
    resolve_llm_log_path = None  # type: ignore[assignment]
    resolve_llm_prompt_templates_path = None  # type: ignore[assignment]
    resolve_llm_provider_config_path = None  # type: ignore[assignment]

__all__ = ["create_app"]

LOGGER = logging.getLogger(__name__)

_DOM_GUARDRAILS_CONFIG_REDIS_KEY = "strategy:guardrails:config"

_TRUTHY = {"1", "true", "yes", "on"}
_MARKET_DATA_OWNER_ID = "strategy-service"
_DEFAULT_MARKET_DATA_RETRY_INTERVAL = 5.0
_ORDER_EXECUTOR_RETRY_INTERVAL = 5.0
_ORDER_EXECUTOR_MAX_ATTEMPTS = 12
_MARKET_DATA_DOM_REFRESH_LOCK_TIMEOUT = 120.0
_MARKET_DATA_SEED_TIMEOUT = 10.0
_MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP = 5.0
_SCHEDULE_SYNC_INTERVAL_SECONDS = 30.0


def _resolve_market_data_subscription_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        timeout = _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
    if timeout <= 0:
        timeout = _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
    return min(timeout, _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP)


def _build_market_data_subscription_retry_policy() -> RetryPolicy:
    # Outer loops already perform retries; keep each bootstrap call fast.
    return RetryPolicy(
        max_attempts=1,
        initial_delay=0.0,
        backoff_multiplier=1.0,
        max_delay=0.0,
    )


def _clear_risk_evaluator(resources: StrategyServiceResources) -> None:
    resources.shared_dependencies.pop("risk_evaluator", None)
    if resources.order_executor is not None:
        resources.order_executor._risk_evaluator = None
    resources.manager.set_shared_dependencies(**resources.shared_dependencies)


async def _configure_risk_client(
    *,
    app: FastAPI,
    resources: StrategyServiceResources,
    settings: StrategyServiceSettings,
    risk_endpoint: object | None,
    risk_config_resolver: ServiceConfigResolver | None,
    resolve_endpoint_url: Callable[[object | None, str | None], Awaitable[str | None]],
) -> bool:
    async def _record_exit_intent(payload: Mapping[str, Any]) -> None:
        if resources.risk_client is None:
            raise RuntimeError("risk client unavailable")
        data = ExitIntentPayload.model_validate(payload)
        await resources.risk_client.create_exit_intent(data)

    risk_client = resources.risk_client
    risk_url = await resolve_endpoint_url(risk_endpoint, settings.risk_service_base_url)
    risk_resolver = (
        risk_endpoint.resolve
        if risk_endpoint is not None and hasattr(risk_endpoint, "resolve")
        else None
    )

    if risk_client is None:
        if not risk_url:
            app.state.risk_client = None
            _clear_risk_evaluator(resources)
            return False
        try:
            risk_client = RiskServiceClient(
                risk_url,
                base_url_resolver=risk_resolver,
            )
        except Exception:
            LOGGER.debug("Failed to initialise risk service client", exc_info=True)
            app.state.risk_client = None
            _clear_risk_evaluator(resources)
            return False
        resources.risk_client = risk_client
    elif hasattr(risk_client, "set_base_url_resolver"):
        try:
            risk_client.set_base_url_resolver(risk_resolver)
        except Exception:
            LOGGER.debug(
                "Failed to update risk service base URL resolver", exc_info=True
            )

    resources.risk_config_resolver = risk_config_resolver
    app.state.risk_client = risk_client

    if resources.order_executor is not None:
        resources.order_executor._exit_intent_recorder = _record_exit_intent

    if resources.stop_handler is not None:
        resources.stop_handler._exit_intent_recorder = _record_exit_intent

    async def _risk_evaluator(
        strategy_id: str, submission: OrderSubmissionRequest
    ) -> Any:
        raw_payload = submission.raw_payload or {}
        current_position: float | None = None
        try:
            raw_position = raw_payload.get("current_position")
            if raw_position is not None:
                current_position = float(raw_position)
        except (TypeError, ValueError):
            current_position = None
        account_equity = raw_payload.get("account_equity")
        if account_equity is not None:
            try:
                account_equity = float(account_equity)
            except (TypeError, ValueError):
                account_equity = None
        payload = OrderEvaluationRequest(
            symbol=submission.symbol,
            side=submission.side.value,
            quantity=float(submission.quantity),
            current_position=current_position,
            account_equity=account_equity,
        )
        return await risk_client.evaluate_order(payload)

    resources.shared_dependencies["risk_evaluator"] = _risk_evaluator
    if resources.order_executor is not None:
        resources.order_executor._risk_evaluator = _risk_evaluator
    resources.manager.set_shared_dependencies(**resources.shared_dependencies)
    return True


async def _retry_risk_client_binding(
    *,
    bind_risk_client: Callable[[], Awaitable[bool]],
    retry_interval: float,
) -> None:
    interval = max(1.0, float(retry_interval))
    while True:
        try:
            if await bind_risk_client():
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception(
                "Unexpected failure while retrying risk service client binding"
            )
        await asyncio.sleep(interval)


def _pubsub_kwargs(settings: StrategyServiceSettings) -> dict[str, float]:
    kwargs: dict[str, float] = {}
    heartbeat = getattr(settings, "pubsub_heartbeat_interval_seconds", None)
    if heartbeat is not None:
        try:
            kwargs["heartbeat_interval"] = float(heartbeat)
        except (TypeError, ValueError):
            pass
    idle = getattr(settings, "pubsub_idle_timeout_seconds", None)
    if idle is not None:
        try:
            kwargs["idle_timeout"] = float(idle)
        except (TypeError, ValueError):
            pass
    return kwargs


async def _refresh_dom_strategies(
    resources: StrategyServiceResources,
    telemetry_service: Any,
    *,
    now: datetime,
    loop_monotonic: float,
    stale_threshold: float,
    interval: float,
) -> None:
    for strategy in resources.manager.iter_strategies():
        if not getattr(strategy, "active", False):
            continue
        demand = resources.derive_subscription_target(strategy)
        if demand is None:
            continue
        if "dom" not in demand.streams:
            continue
        symbol = demand.symbol
        timeframe = demand.timeframe
        if not symbol:
            continue
        keys: list[Any] = []
        identifier = getattr(strategy, "identifier", None)
        if identifier is not None:
            keys.append(identifier)
        keys.append(strategy.name)
        snapshot = None
        for key in keys:
            try:
                snapshot = telemetry_service.snapshot(key)
                break
            except KeyError:
                continue
            except Exception:
                snapshot = None
                break
        if not isinstance(snapshot, dict):
            continue
        summary = snapshot.get("summary") or {}
        data_push = snapshot.get("data_push") or {}
        awaiting = bool(summary.get("awaiting_data"))
        last_data_raw = data_push.get("last_data_timestamp")
        last_dt: datetime | None = None
        if isinstance(last_data_raw, str):
            text = last_data_raw.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                last_dt = datetime.fromisoformat(text)
            except ValueError:
                last_dt = None
        elif isinstance(last_data_raw, (int, float)):
            try:
                last_dt = datetime.fromtimestamp(float(last_data_raw), tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                last_dt = None
        if last_dt is not None and last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        last_age = (
            (now - last_dt).total_seconds()
            if last_dt is not None and last_dt <= now
            else None
        )
        status_reason = data_push.get("status_reason") or summary.get("status_reason")

        should_refresh = False
        if awaiting:
            if last_age is None or last_age >= stale_threshold:
                should_refresh = True
        elif last_age is not None and last_age >= stale_threshold * 2.0:
            should_refresh = True
        if not should_refresh:
            continue
        last_attempt = resources.last_dom_refresh_attempt(strategy.name)
        if last_attempt is not None and loop_monotonic - last_attempt < interval:
            continue
        resources.record_dom_refresh_attempt(strategy.name, loop_monotonic)
        reason = status_reason or (
            f"dom_stale_{int(last_age)}s" if last_age is not None else "dom_stale"
        )
        try:
            await resources.refresh_dom_stream(
                strategy,
                reason=reason,
                lock_timeout=_MARKET_DATA_DOM_REFRESH_LOCK_TIMEOUT,
            )
        except Exception:
            LOGGER.exception(
                "DOM stream refresh task failed for strategy %s (%s/%s)",
                strategy.name,
                symbol or "unknown",
                timeframe or "unknown",
            )


def _build_registration_metadata(settings: StrategyServiceSettings) -> dict[str, str]:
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
            "status": settings.status_channel,
            "metrics": settings.metrics_channel,
        },
    )
    dependencies: dict[str, dict[str, Any]] = {}
    orders_channels = {
        key: value
        for key, value in {
            "status": settings.orders_status_channel,
            "fills": settings.orders_fill_channel,
        }.items()
        if value
    }
    orders_dependency: dict[str, Any] = {}
    if settings.orders_channel_prefix is not None:
        orders_dependency["channel_prefix"] = settings.orders_channel_prefix
    if orders_channels:
        orders_dependency["channels"] = orders_channels
    if orders_dependency:
        dependencies["orders"] = orders_dependency

    market_data_channels = {
        key: value
        for key, value in {
            "dom": settings.market_data_dom_channel,
            "ticker": settings.market_data_ticker_channel,
            "bar": settings.market_data_bar_channel,
        }.items()
        if value
    }
    market_dependency: dict[str, Any] = {}
    if settings.market_data_channel_prefix is not None:
        market_dependency["channel_prefix"] = settings.market_data_channel_prefix
    if market_data_channels:
        market_dependency["channels"] = market_data_channels
    if market_dependency:
        dependencies["market_data"] = market_dependency

    config_metadata = ServiceConfigMetadata(
        rest=rest_config,
        redis=redis_config,
        extras={"dependencies": dependencies},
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


def _describe_order_executor_gap(
    resources: StrategyServiceResources,
    settings: StrategyServiceSettings,
    orders_config: ResolvedServiceConfig | None,
    *,
    error: Exception | None = None,
) -> str:
    reasons: list[str] = []
    if error is not None:
        reasons.append(str(error))
    base_url = (
        orders_config.base_url
        if orders_config is not None
        else settings.orders_service_base_url
    )
    if not base_url:
        reasons.append("orders service base URL unresolved")
    if resources.orders_client is None:
        reasons.append("orders client not initialised")
    if resources.order_executor is None:
        reasons.append("strategy order executor not available")
    if not reasons:
        reasons.append("unknown reason")
    # remove duplicates while preserving order
    collapsed: list[str] = []
    for item in reasons:
        if item not in collapsed:
            collapsed.append(item)
    return "; ".join(collapsed)


def _should_auto_configure_database(env: Mapping[str, str]) -> bool:
    raw = env.get("STRATEGY_AUTO_CONFIGURE_DATABASE")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "MARIADB_URL" in env


def _create_database_engine(env: Mapping[str, str]) -> AsyncEngine | None:
    try:
        settings = DatabaseSettings.from_env()
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning("Failed to load database settings from environment: %s", exc)
        return None
    return create_async_engine(settings)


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
    raw = env.get("STRATEGY_AUTO_CONFIGURE_REDIS")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY
    return "REDIS_URL" in env or "STRATEGY_REDIS_URL" in env


def _auto_configure_redis_manager(
    resources: StrategyServiceResources, env: Mapping[str, str]
) -> None:
    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        return

    redis_url = env.get("STRATEGY_REDIS_URL") or env.get("REDIS_URL")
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
    settings: StrategyServiceSettings | None = None,
    resources: StrategyServiceResources | None = None,
) -> FastAPI:
    """Create and configure the Strategy FastAPI application."""

    settings = settings or load_strategy_service_settings()
    audit_reporter = build_audit_reporter_from_env(os.environ, service="strategy")
    provided_resources = resources
    resources = resources or StrategyServiceResources()
    resources.audit_reporter = audit_reporter

    helper_created = False
    pubsub_kwargs = _pubsub_kwargs(settings)

    # Always ensure logging is configured at app startup. Even when callers
    # provide a custom resources instance, default logging should be set if
    # missing to avoid downstream endpoints (e.g. risk-logs) returning 503.
    if resources.logging_config is None:
        resources.logging_config = build_logging_config(
            module_name="strategy_service",
            app_name=settings.app_name,
            fallback_module_name="strategy_service",
        )

    _auto_configure_redis_manager(resources, os.environ)

    pubsub_channel = resources.pubsub_channel
    if pubsub_channel is None and resources.redis_manager is not None:
        pubsub_channel = PubSubChannel(
            resources.redis_manager,
            restart_on_reconnect_failure=False,
            **pubsub_kwargs,
        )
        resources.pubsub_channel = pubsub_channel

    resources.initialise(settings)
    market_data_helper = resources.market_data_bootstrapper
    resources.set_market_data_dependencies(
        pubsub=pubsub_channel,
        bootstrapper=market_data_helper,
    )

    for key, value in (
        ("orders_service_name", settings.orders_service_name),
        ("risk_service_name", settings.risk_service_name),
        ("market_data_service_name", settings.market_data_service_name),
    ):
        if value and key not in resources.shared_dependencies:
            resources.shared_dependencies[key] = value

    # Ensure the metrics scheduler honours the configured refresh interval when we
    # manage the resources internally. Provided resources may already customise
    # the scheduler and should not be overridden.
    if (
        provided_resources is None
        and resources.performance_service is not None
        and resources.metrics_scheduler is not None
    ):
        resources.metrics_scheduler = resources.metrics_scheduler.__class__(
            resources.performance_service,
            interval_seconds=settings.metrics_refresh_interval,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal market_data_helper, helper_created, settings
        runner: StrategyRunner | None = None
        metrics_scheduler = resources.metrics_scheduler
        performance_service = resources.performance_service
        repository = resources.repository
        risk_repository = resources.risk_repository
        screener_repository: ScreenerResultRepository | None = getattr(
            resources, "screener_repository", None
        )
        watchlist_repository: WatchlistRepository | None = getattr(
            resources, "watchlist_repository", None
        )
        news_trade_execution_repository: NewsTradeExecutionRepository | None = getattr(
            resources, "news_trade_execution_repository", None
        )
        screener_service: ScreenerService | None = None
        screener_ai_config_store: ScreenerAiConfigStore | None = None
        screener_ai_log_store: ScreenerAiLogStore | None = None
        screener_ai_service: ScreenerAiGenerationService | None = None
        llm_config_store: LlmProviderConfigStore | None = None
        llm_template_store: LlmPromptTemplateStore | None = None
        llm_log_store: LlmLogStore | None = None
        llm_service: LlmService | None = None
        redis_client = None
        logger_handle = None
        ensured_subscriptions: list[tuple[str, str | None]] = []
        background_tasks: list[asyncio.Task[None]] = []
        predictive_listeners: list[Any] = []
        orders_event_bridge: OrdersEventBridge | None = None
        registrar: ServiceRegistrar | None = None
        registration_config: ServiceRegistrationConfig | None = None
        service_discovery: RedisServiceDiscovery | None = None
        strategy_throttles = dict(resources.market_data_throttles)
        orders_config_resolver: ServiceConfigResolver | None = None
        market_data_config_resolver: ServiceConfigResolver | None = None
        stream_supervisor: StrategyStreamSupervisor | None = None
        broker_capability_client: BrokerRunnerClient | None = None

        def _set_runner_status(ready: bool, reason: str | None) -> None:
            app.state.strategy_runner_status = {"ready": ready, "reason": reason}

        _set_runner_status(False, "initialising strategy order runner")

        if resources.logging_config is not None:
            logger_handle = setup_logging(resources.logging_config)
            app.state.logger = logger_handle
        if audit_reporter is not None:
            await audit_reporter.start()
            install_audit_log_handler(audit_reporter, service="strategy")
        app.state.audit_reporter = audit_reporter

        LOGGER.warning("DEBUG_LIFESPAN: Logging setup complete")
        LOGGER.warning(
            "Loaded DOM guardrails settings",
            extra={
                "event": "strategy.guardrail.config",
                "enabled": bool(getattr(settings, "dom_guardrails_enabled", False)),
                "entry_enabled": bool(
                    getattr(settings, "dom_guardrails_entry_enabled", False)
                ),
                "manual_enabled": bool(
                    getattr(settings, "dom_guardrails_manual_enabled", False)
                ),
                "intent_enabled": bool(
                    getattr(settings, "dom_guardrails_intent_enabled", False)
                ),
                "data_quality_enabled": bool(
                    getattr(
                        settings,
                        "dom_guardrails_data_quality_enabled",
                        False,
                    )
                ),
            },
        )

        database_engine: AsyncEngine | None = None
        if repository is None and _should_auto_configure_database(os.environ):
            database_engine = _create_database_engine(os.environ)
            if database_engine is not None:
                session_factory = database_engine.session_factory()
                repository = StrategyRepository(session_factory)
                resources.repository = repository
                if screener_repository is None:
                    screener_repository = ScreenerResultRepository(session_factory)
                if watchlist_repository is None:
                    watchlist_repository = WatchlistRepository(session_factory)
                    resources.watchlist_repository = watchlist_repository
                if risk_repository is None:
                    risk_repository = StrategyRiskSettingsRepository(session_factory)
                    resources.risk_repository = risk_repository
                if news_trade_execution_repository is None:
                    news_trade_execution_repository = NewsTradeExecutionRepository(
                        session_factory
                    )
                    resources.news_trade_execution_repository = (
                        news_trade_execution_repository
                    )
                resources.initialise(settings)
            else:
                LOGGER.warning(
                    "Strategy repository was not provided and automatic configuration failed",
                )

        if repository is not None and risk_repository is None:
            risk_repository = StrategyRiskSettingsRepository(repository.session_factory)
            resources.risk_repository = risk_repository
        if repository is not None and screener_repository is None:
            screener_repository = ScreenerResultRepository(repository.session_factory)
        if repository is not None and watchlist_repository is None:
            watchlist_repository = WatchlistRepository(repository.session_factory)
            resources.watchlist_repository = watchlist_repository
        if repository is not None and news_trade_execution_repository is None:
            news_trade_execution_repository = NewsTradeExecutionRepository(
                repository.session_factory
            )
            resources.news_trade_execution_repository = news_trade_execution_repository
            resources.shared_dependencies.setdefault(
                "news_trade_execution_repository",
                news_trade_execution_repository,
            )

        if resources.redis_manager is not None:
            try:
                redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:
                raise RuntimeError(
                    "Redis support is required but the dependency is not available."
                ) from exc
            except Exception:
                LOGGER.exception(
                    "Failed to initialise Redis client; will continue retrying"
                )
                redis_client = None
            app.state.redis_manager = resources.redis_manager
            app.state.redis_client = redis_client
            if resources.pubsub_channel is None:
                resources.pubsub_channel = PubSubChannel(
                    resources.redis_manager,
                    restart_on_reconnect_failure=True,
                    **pubsub_kwargs,
                )
            if "pubsub" not in resources.shared_dependencies:
                resources.set_market_data_dependencies(
                    pubsub=resources.pubsub_channel,
                    bootstrapper=market_data_helper,
                )

            async def _bootstrap_redis() -> None:
                nonlocal service_discovery, registrar, registration_config
                while True:
                    ok = await resources.redis_manager.ensure_connected()
                    if ok:
                        try:
                            client = await resources.redis_manager.get_client()
                        except Exception:
                            await asyncio.sleep(0.5)
                            continue
                        app.state.redis_client = client
                        try:
                            await resources.ensure_pubsub_channel()
                        except Exception:
                            LOGGER.debug(
                                "Failed to refresh pubsub channel after redis reconnect",
                                exc_info=True,
                            )
                        if (
                            settings.service_discovery_enabled
                            and service_discovery is None
                        ):
                            service_discovery = RedisServiceDiscovery(
                                resources.redis_manager,
                                registry_key=settings.service_discovery_registry_key,
                            )
                            app.state.service_discovery = service_discovery
                            resources.shared_dependencies.setdefault(
                                "service_discovery", service_discovery
                            )
                        if settings.service_registry_enabled and registrar is None:
                            if registration_config is None:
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
                                app.state.service_registration = registration_config
                            registrar = ServiceRegistrar(
                                resources.redis_manager,
                                registration_config,
                                retry_attempts=settings.service_registry_registration_attempts,
                            )
                            try:
                                await registrar.start()
                                app.state.service_registrar = registrar
                            except Exception:
                                LOGGER.exception("Failed to start service registrar")
                        break
                    await asyncio.sleep(1.0)

            background_tasks.append(asyncio.create_task(_bootstrap_redis()))

        discovery_for_resolvers = (
            service_discovery if settings.service_discovery_enabled else None
        )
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
                "bar": settings.market_data_bar_channel,
            }.items()
            if value
        }

        async def _resolve_endpoint_url(
            endpoint: object, fallback: str | None
        ) -> str | None:
            candidate_url = None
            if endpoint is not None:
                current_fn = getattr(endpoint, "current", None)
                if callable(current_fn):
                    try:
                        candidate_url = current_fn()
                    except Exception:  # pragma: no cover - defensive resolution
                        candidate_url = None
                if not candidate_url:
                    resolver = getattr(endpoint, "resolve", None)
                    if callable(resolver):
                        try:
                            candidate_url = await resolver()
                        except Exception:  # pragma: no cover - defensive resolution
                            candidate_url = None
                    else:
                        try:
                            candidate_url = await endpoint.refresh(force=True)
                        except Exception:  # pragma: no cover - defensive resolution
                            candidate_url = None
            return candidate_url

        orders_config_resolver = ServiceConfigResolver(
            settings.orders_service_name,
            discovery=discovery_for_resolvers,
            metadata_keys=("orders_base_url", "rest_base_url", "api_url", "url"),
            explicit_base_url=settings.orders_service_base_url,
            explicit_channel_prefix=settings.orders_channel_prefix,
            explicit_channels=orders_channels,
        )
        market_data_config_resolver = ServiceConfigResolver(
            settings.market_data_service_name,
            discovery=discovery_for_resolvers,
            metadata_keys=(
                "market_data_base_url",
                "rest_base_url",
                "api_url",
                "url",
            ),
            explicit_base_url=settings.market_data_rest_base_url,
            explicit_channel_prefix=settings.market_data_channel_prefix,
            explicit_channels=market_data_channels,
        )
        capability_gate_enabled = str(
            os.environ.get("BROKER_ASSET_CAPABILITY_GATE_ENABLED", "false")
        ).strip().lower() in _TRUTHY
        broker_config_resolver = ServiceConfigResolver(
            "broker-runner",
            discovery=discovery_for_resolvers,
            metadata_keys=("broker_runner_base_url", "rest_base_url", "api_url", "url"),
            explicit_base_url=os.environ.get("BROKER_RUNNER_SERVICE_URL"),
        )
        broker_capability_client = BrokerRunnerClient(
            broker_config_resolver,
            timeout=5.0,
        )
        app.state.broker_capability_client = broker_capability_client

        async def _validate_strategy_broker_capability(strategy: Any) -> None:
            client = broker_capability_client
            if client is None:
                return
            try:
                manifest = await client.get_manifest()
            except Exception as exc:
                raise StrategyRegistrationError(
                    "Broker manifest is unavailable; strategy start is blocked"
                ) from exc
            capabilities = manifest.get("capabilities")
            if not isinstance(capabilities, Mapping):
                raise StrategyRegistrationError(
                    "Broker capabilities are unavailable; strategy start is blocked"
                )
            if str(capabilities.get("environment") or "").strip().upper() == "SIMULATED":
                return
            runtime_config = getattr(strategy, "runtime_config", None)
            sec_type = getattr(strategy, "sec_type", None) or getattr(
                runtime_config, "primary_sec_type", None
            )
            if not str(sec_type or "").strip():
                symbol = str(
                    getattr(strategy, "symbol", None)
                    or getattr(runtime_config, "primary_symbol", None)
                    or ""
                ).strip()
                resolver = getattr(strategy, "_resolve_instrument", None)
                if symbol and callable(resolver):
                    try:
                        _exchange, sec_type = resolver(symbol)
                    except Exception:
                        sec_type = None
            if not str(sec_type or "").strip():
                raise StrategyRegistrationError(
                    "Strategy asset class is required for broker capability validation"
                )
            try:
                require_broker_capability(capabilities, asset_class=str(sec_type))
            except Exception as exc:
                raise StrategyRegistrationError(str(exc)) from exc

        broker_switch_gate_reader = BrokerSwitchGateReader(
            resources.redis_manager,
            enabled=str(
                os.environ.get("BROKER_ADAPTER_SWITCH_GATE_ENABLED", "false")
            ).strip().lower()
            in {"1", "true", "yes", "on"},
        )
        app.state.broker_switch_gate_reader = broker_switch_gate_reader

        async def _validate_strategy_start(strategy: Any) -> None:
            await broker_switch_gate_reader.ensure_side_effect_allowed()
            if capability_gate_enabled:
                await _validate_strategy_broker_capability(strategy)

        def _attach_broker_capability_gate(active_runner: StrategyRunner | None) -> None:
            if active_runner is not None:
                active_runner.set_start_validator(_validate_strategy_start)

        if repository is not None and screener_repository is not None:
            market_data_client = None
            candidate_market_url = await _resolve_endpoint_url(
                market_data_config_resolver.endpoint
                if market_data_config_resolver is not None
                else None,
                settings.market_data_rest_base_url,
            )
            if candidate_market_url:
                market_data_client = MarketDataServiceClient(
                    candidate_market_url,
                    timeout=settings.market_data_rest_timeout,
                )
            screener_service = ScreenerService(
                strategy_repository=repository,
                screener_repository=screener_repository,
                watchlist_repository=watchlist_repository,
                market_data_client=market_data_client,
                pubsub_channel=resources.pubsub_channel,
                metadata_cache_path=settings.screener_metadata_cache_path,
                results_channel=settings.screener_results_channel,
                market_timezone=settings.market_timezone,
                default_profile={
                    "scan_code": settings.screener_defaults.scan_code,
                    "location_code": settings.screener_defaults.location_code,
                    "instrument": settings.screener_defaults.instrument,
                    "number_of_rows": settings.screener_defaults.selection_limit,
                },
            )
            app.state.screener_service = screener_service
            app.state.screener_repository = screener_repository
            await screener_service.start()

        try:
            screener_ai_config_repository: ScreenerAiConfigRepository | None = None
            if repository is not None:
                screener_ai_config_repository = ScreenerAiConfigRepository(
                    repository.session_factory
                )
            screener_ai_config_store = ScreenerAiConfigStore(
                resolve_screener_ai_config_path(),
                repository=screener_ai_config_repository,
            )
            await screener_ai_config_store.initialize()
            screener_ai_log_store = ScreenerAiLogStore(resolve_screener_ai_log_path())
            if screener_service is not None:
                screener_ai_service = ScreenerAiGenerationService(
                    config_store=screener_ai_config_store,
                    log_store=screener_ai_log_store,
                    metadata_provider=screener_service.get_metadata,
                )
        except Exception:
            LOGGER.exception("Failed to initialize Screener AI services")

        if screener_ai_config_store is not None:
            app.state.screener_ai_config_store = screener_ai_config_store
        if screener_ai_log_store is not None:
            app.state.screener_ai_log_store = screener_ai_log_store
        if screener_ai_service is not None:
            app.state.screener_ai_service = screener_ai_service
        if watchlist_repository is not None:
            app.state.watchlist_repository = watchlist_repository

        if (
            LlmProviderConfigStore is not None
            and LlmPromptTemplateStore is not None
            and LlmLogStore is not None
            and LlmService is not None
            and resolve_llm_provider_config_path is not None
            and resolve_llm_prompt_templates_path is not None
            and resolve_llm_log_path is not None
        ):
            try:
                llm_config_repository: LlmProviderConfigRepository | None = None
                llm_template_repository: LlmPromptTemplateRepository | None = None
                if (
                    repository is not None
                    and LlmProviderConfigRepository is not None
                    and LlmPromptTemplateRepository is not None
                ):
                    llm_config_repository = LlmProviderConfigRepository(
                        repository.session_factory
                    )
                    llm_template_repository = LlmPromptTemplateRepository(
                        repository.session_factory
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
                LOGGER.exception("Failed to initialize unified LLM services")
        else:
            LOGGER.info("Local LLM dependencies are not available; unified LLM features stay disabled")

        if llm_config_store is not None:
            app.state.llm_config_store = llm_config_store
        if llm_template_store is not None:
            app.state.llm_template_store = llm_template_store
        if llm_log_store is not None:
            app.state.llm_log_store = llm_log_store
        if llm_service is not None:
            app.state.llm_service = llm_service

        # Account channels for positions and account data
        account_channels = {
            key: value
            for key, value in {
                "positions": settings.account_positions_channel,
            }.items()
            if value
        }

        account_config_resolver = ServiceConfigResolver(
            settings.account_service_name,
            discovery=discovery_for_resolvers,
            metadata_keys=("account_base_url", "rest_base_url", "api_url", "url"),
            explicit_base_url=settings.account_service_base_url,
            explicit_channel_prefix=settings.account_channel_prefix,
            explicit_channels=account_channels,
        )

        risk_config_resolver = ServiceConfigResolver(
            settings.risk_service_name,
            discovery=discovery_for_resolvers,
            metadata_keys=("risk_base_url", "rest_base_url", "api_url", "url"),
            explicit_base_url=settings.risk_service_base_url,
        )

        app.state.orders_config_resolver = orders_config_resolver
        app.state.market_data_config_resolver = market_data_config_resolver
        app.state.account_config_resolver = account_config_resolver
        app.state.risk_config_resolver = risk_config_resolver

        orders_config: ResolvedServiceConfig | None = None
        market_data_config: ResolvedServiceConfig | None = None
        account_config: ResolvedServiceConfig | None = None
        risk_config: ResolvedServiceConfig | None = None
        runner: StrategyRunner | None = None
        attempt = 1
        last_reason: str | None = None
        force_resolve = True
        orders_config = await orders_config_resolver.resolve(force=force_resolve)
        market_data_config = await market_data_config_resolver.resolve(
            force=force_resolve
        )
        account_config = await account_config_resolver.resolve(force=force_resolve)
        risk_config = await risk_config_resolver.resolve(force=force_resolve)
        LOGGER.info(
            "Resolved dependent service configuration",
            extra={
                "event": "strategy.service_config.resolved",
                "orders_base_url": orders_config.base_url,
                "market_data_base_url": market_data_config.base_url,
                "account_base_url": account_config.base_url,
                "risk_base_url": risk_config.base_url
                if risk_config is not None
                else None,
                "orders_channels": dict(orders_config.redis.channels),
                "market_data_channels": dict(market_data_config.redis.channels),
                "account_channels": dict(account_config.redis.channels),
            },
        )

        effective_settings = replace(
            settings,
            orders_service_base_url=orders_config.base_url,
            orders_channel_prefix=(
                orders_config.redis.channel_prefix
                if orders_config.redis.channel_prefix is not None
                else settings.orders_channel_prefix
            ),
            orders_status_channel=(
                orders_config.redis.channels.get("status")
                if orders_config.redis.channels.get("status") is not None
                else settings.orders_status_channel
            ),
            orders_fill_channel=(
                orders_config.redis.channels.get("fills")
                if orders_config.redis.channels.get("fills") is not None
                else settings.orders_fill_channel
            ),
            market_data_rest_base_url=(
                market_data_config.base_url or settings.market_data_rest_base_url
            ),
            market_data_channel_prefix=(
                market_data_config.redis.channel_prefix
                if market_data_config.redis.channel_prefix is not None
                else settings.market_data_channel_prefix
            ),
            market_data_dom_channel=(
                market_data_config.redis.channels.get("dom")
                if market_data_config.redis.channels.get("dom") is not None
                else settings.market_data_dom_channel
            ),
            market_data_ticker_channel=(
                market_data_config.redis.channels.get("ticker")
                if market_data_config.redis.channels.get("ticker") is not None
                else settings.market_data_ticker_channel
            ),
            market_data_bar_channel=(
                market_data_config.redis.channels.get("bar")
                if market_data_config.redis.channels.get("bar") is not None
                else settings.market_data_bar_channel
            ),
            account_channel_prefix=(
                account_config.redis.channel_prefix
                if account_config.redis.channel_prefix is not None
                else settings.account_channel_prefix
            ),
            account_positions_channel=(
                account_config.redis.channels.get("positions")
                if account_config.redis.channels.get("positions") is not None
                else settings.account_positions_channel
            ),
            account_service_base_url=account_config.base_url,
            risk_service_base_url=(
                risk_config.base_url
                if risk_config is not None
                else settings.risk_service_base_url
            ),
        )

        settings = effective_settings
        if not settings.market_data_rest_base_url:
            last_reason = "market_data_base_url_unresolved"
            _set_runner_status(False, last_reason)
            LOGGER.warning(
                "Market Data Service unavailable at startup: base URL unresolved",
            )

        resources.runner_factory = None
        init_error: Exception | None = None
        try:
            resources.initialise(settings)
        except Exception as exc:  # pragma: no cover - defensive logging
            init_error = exc
            LOGGER.exception(
                "Failed to initialise strategy resources (attempt %d)",
                attempt,
            )

        if init_error is None and resources.order_executor is not None:
            runner = resources.create_runner()
            _attach_broker_capability_gate(runner)
            _set_runner_status(True, None)
        else:
            last_reason = _describe_order_executor_gap(
                resources, settings, orders_config, error=init_error
            )
            _set_runner_status(False, last_reason)
            LOGGER.warning(
                "Strategy order executor unavailable at startup: %s",
                last_reason,
            )

        metrics_scheduler = resources.metrics_scheduler
        performance_service = resources.performance_service
        strategy_throttles = dict(resources.market_data_throttles)
        if registration_config is not None:
            registration_config.metadata = _build_registration_metadata(settings)
        app.state.settings = settings

        orders_endpoint = (
            orders_config_resolver.endpoint
            if orders_config_resolver is not None
            else None
        )
        market_data_endpoint = (
            market_data_config_resolver.endpoint
            if market_data_config_resolver is not None
            else None
        )
        account_endpoint = (
            account_config_resolver.endpoint
            if account_config_resolver is not None
            else None
        )
        risk_endpoint = (
            risk_config_resolver.endpoint if risk_config_resolver is not None else None
        )

        if orders_endpoint is not None:
            LOGGER.warning("DEBUG_LIFESPAN: Refreshing orders endpoint")
            await orders_endpoint.refresh(force=True)
            LOGGER.warning("DEBUG_LIFESPAN: Orders endpoint refreshed")
        orders_url = await _resolve_endpoint_url(
            orders_endpoint, settings.orders_service_base_url
        )
        orders_client = resources.orders_client
        if orders_client is None and orders_url:
            orders_client = AsyncOrdersClient(
                orders_url,
                timeout=settings.orders_service_timeout,
                base_url_resolver=orders_endpoint.resolve if orders_endpoint else None,
            )
            resources.orders_client = orders_client
        elif orders_client is not None:
            orders_client.set_base_url_resolver(
                orders_endpoint.resolve if orders_endpoint else None
            )
        if orders_client is not None:
            app.state.orders_client = orders_client
            if resources.order_executor is not None:
                resources.order_executor._client = orders_client
            if runner is None:
                try:
                    resources.initialise(settings)
                    if resources.order_executor is not None:
                        runner = resources.create_runner()
                        _attach_broker_capability_gate(runner)
                        _set_runner_status(True, None)
                except Exception as exc:  # pragma: no cover - defensive logging
                    last_reason = _describe_order_executor_gap(
                        resources, settings, orders_config, error=exc
                    )
                    _set_runner_status(False, last_reason)
                    LOGGER.exception(
                        "Failed to initialise strategy runner after orders client binding",
                    )
        rm = resources.risk_manager
        if (
            rm is not None
            and getattr(rm, "_stop_handler", None) is None
            and resources.stop_handler is None
            and resources.orders_client is not None
        ):
            try:
                stop_exit_intent_recorder = None
                if resources.risk_client is not None:

                    async def _record_protective_stop_exit_intent(
                        payload: Mapping[str, Any]
                    ) -> None:
                        data = ExitIntentPayload.model_validate(payload)
                        await resources.risk_client.create_exit_intent(data)

                    stop_exit_intent_recorder = _record_protective_stop_exit_intent
                resources.stop_handler = ProtectiveStopHandler(
                    rm,
                    resources.orders_client,
                    metadata_provider=resources._strategy_metadata_payload,
                    redis_manager=resources.redis_manager,
                    exit_intent_recorder=stop_exit_intent_recorder,
                )
                rm.set_stop_handler(resources.stop_handler)
            except Exception:
                LOGGER.debug(
                    "Failed to initialise protective stop handler", exc_info=True
                )

        if market_data_endpoint is not None:
            await market_data_endpoint.refresh(force=True)
        if account_endpoint is not None:
            await account_endpoint.refresh(force=True)
        if risk_endpoint is not None:
            await risk_endpoint.refresh(force=True)
        risk_client_bound = await _configure_risk_client(
            app=app,
            resources=resources,
            settings=settings,
            risk_endpoint=risk_endpoint,
            risk_config_resolver=risk_config_resolver,
            resolve_endpoint_url=_resolve_endpoint_url,
        )
        if not risk_client_bound:
            LOGGER.warning(
                "Risk service client unavailable at startup; evaluator will retry in background",
                extra={
                    "event": "strategy.risk.client_binding_deferred",
                    "risk_service_name": settings.risk_service_name,
                },
            )

        async def _seed_market_data_subscriptions() -> bool:
            try:
                seeded = await resources.seed_market_data_subscriptions()

                async def _sync_history_cache_targets() -> None:
                    try:
                        await resources.sync_history_cache_targets()
                    except Exception:
                        LOGGER.exception(
                            "Failed to sync strategy history cache targets"
                        )

                asyncio.create_task(
                    _sync_history_cache_targets(),
                    name="strategy-history-cache-sync",
                )
                return seeded
            except Exception:
                LOGGER.exception(
                    "Failed to seed strategy market data subscriptions after helper initialised"
                )
                return False

        async def _ensure_market_data_helper() -> bool:
            nonlocal market_data_helper, helper_created
            if market_data_helper is not None:
                return True
            candidate_url = await _resolve_endpoint_url(
                market_data_endpoint, settings.market_data_rest_base_url
            )
            if not candidate_url:
                return False
            market_data_helper = MarketDataSubscriptionBootstrapper(
                candidate_url,
                timeout=_resolve_market_data_subscription_timeout(
                    settings.market_data_rest_timeout
                ),
                base_url_resolver=(
                    market_data_endpoint.resolve if market_data_endpoint else None
                ),
                retry_policy=_build_market_data_subscription_retry_policy(),
            )
            resources.market_data_bootstrapper = market_data_helper
            helper_created = True
            resources.set_market_data_dependencies(bootstrapper=market_data_helper)
            app.state.market_data_bootstrapper = market_data_helper
            await _seed_market_data_subscriptions()
            return True

        async def _apply_synchronization_actions(
            actions: Mapping[str, str],
            *,
            stage: str,
        ) -> None:
            if runner is None or not actions:
                return
            for strategy_name, action in actions.items():
                try:
                    if action == "started":
                        await runner.start_strategy(strategy_name, ignore_schedule=True)
                    elif action == "stopped":
                        await runner.stop_strategy(strategy_name)
                except Exception:
                    LOGGER.exception(
                        "Failed to %s strategy '%s' after synchronization",
                        action,
                        strategy_name,
                        extra={
                            "event": "strategy.synchronization.action_failed",
                            "stage": stage,
                            "strategy": strategy_name,
                            "action": action,
                        },
                    )

        async def _bootstrap_strategies() -> bool:
            if repository is None:
                return True
            try:
                if getattr(settings, "auto_seed_public_templates", False):
                    if broker_capability_client is None:
                        raise RuntimeError("broker capability client is unavailable")
                    broker_manifest = await broker_capability_client.get_manifest()
                    await resources.seed_public_strategy_templates(
                        broker_manifest=broker_manifest,
                    )
                loaded = await resources.load_persisted_strategies()
            except Exception as exc:
                LOGGER.exception("Failed to load persisted strategies: %s", exc)
                return False
            for strategy_id in loaded:
                if repository is None:
                    continue
                record = await repository.get_record(strategy_id)
                if record is None:
                    continue
                config = record.to_config()
                if runner is not None:
                    runner.register_config(strategy_id, config.model_dump())
                if screener_service is not None:
                    screener_service.register_strategy(
                        record.id, config.screener_schedule
                    )
            if loaded:
                try:
                    actions = resources.manager.synchronize()
                except StrategyRegistrationError:
                    LOGGER.exception("Failed to synchronize strategies on startup")
                    return False
                await _apply_synchronization_actions(actions, stage="startup")
            return True

        async def _bootstrap_strategies_with_retry() -> None:
            retry_interval_cfg = settings.market_data_retry_interval_seconds
            try:
                retry_interval = (
                    float(retry_interval_cfg)
                    if retry_interval_cfg is not None
                    else _DEFAULT_MARKET_DATA_RETRY_INTERVAL
                )
            except (TypeError, ValueError):
                retry_interval = _DEFAULT_MARKET_DATA_RETRY_INTERVAL
            retry_interval = max(1.0, retry_interval)
            while True:
                bootstrapped = await _bootstrap_strategies()
                if bootstrapped:
                    return
                await asyncio.sleep(retry_interval)

        async def _bind_risk_client() -> bool:
            bound = await _configure_risk_client(
                app=app,
                resources=resources,
                settings=settings,
                risk_endpoint=risk_endpoint,
                risk_config_resolver=risk_config_resolver,
                resolve_endpoint_url=_resolve_endpoint_url,
            )
            if bound:
                LOGGER.info(
                    "Risk service client binding recovered",
                    extra={
                        "event": "strategy.risk.client_binding_recovered",
                        "risk_service_name": settings.risk_service_name,
                    },
                )
            return bound

        if market_data_helper is not None:
            market_data_helper.set_base_url_resolver(
                market_data_endpoint.resolve if market_data_endpoint else None
            )
        data_layer_manager = resources.data_layer_manager
        if data_layer_manager is not None:
            resolver = market_data_endpoint.resolve if market_data_endpoint else None
            setter = getattr(data_layer_manager, "set_base_url_resolver", None)
            if callable(setter):
                try:
                    setter(resolver)
                except Exception:  # pragma: no cover - defensive logging
                    LOGGER.debug(
                        "Failed to update data layer manager resolver", exc_info=True
                    )
        await _ensure_market_data_helper()

        account_url = await _resolve_endpoint_url(
            account_endpoint, settings.account_service_base_url
        )
        account_client = resources.account_client
        if account_client is None:
            candidate_url = account_url
            if candidate_url:
                account_client = AccountServiceClient(
                    candidate_url,
                    timeout=getattr(settings, "account_service_timeout", 30.0),
                    base_url_resolver=(
                        account_endpoint.resolve if account_endpoint else None
                    ),
                )
                resources.account_client = account_client
        elif account_client is not None:
            account_client.set_base_url_resolver(
                account_endpoint.resolve if account_endpoint else None
            )
        if account_client is not None:
            app.state.account_client = account_client
            try:
                resources._ensure_account_observers()
            except Exception:
                LOGGER.debug("Failed to initialise account observers", exc_info=True)
            try:
                position_provider = resources._create_position_provider()
            except Exception:
                position_provider = None
            if position_provider is not None:
                resources.shared_dependencies["position_provider"] = position_provider
                if resources.order_executor is not None:
                    try:
                        resources.order_executor._position_provider = position_provider
                    except Exception:
                        LOGGER.debug(
                            "Failed to update order executor position provider",
                            exc_info=True,
                        )
        else:
            try:
                resources._ensure_account_observers()
            except Exception:
                LOGGER.debug("Failed to initialise account observers", exc_info=True)

        if (
            market_data_helper is not None
            and "market_data_bootstrapper" not in resources.shared_dependencies
        ):
            resources.set_market_data_dependencies(bootstrapper=market_data_helper)
            app.state.market_data_bootstrapper = market_data_helper
        resources.ensure_data_layer_manager(settings)
        if resources.shared_dependencies:
            resources.manager.set_shared_dependencies(**resources.shared_dependencies)

        if repository is not None:
            task = asyncio.create_task(
                _bootstrap_strategies_with_retry(), name="strategy-bootstrap"
            )
            background_tasks.append(task)

        if not risk_client_bound:
            risk_retry_interval = (
                settings.market_data_retry_interval_seconds
                if settings.market_data_retry_interval_seconds is not None
                else _DEFAULT_MARKET_DATA_RETRY_INTERVAL
            )
            task = asyncio.create_task(
                _retry_risk_client_binding(
                    bind_risk_client=_bind_risk_client,
                    retry_interval=risk_retry_interval,
                ),
                name="strategy-risk-client-retry",
            )
            background_tasks.append(task)

        app.state.strategy_manager = resources.manager
        app.state.strategy_registry = resources.registry
        app.state.strategy_runner = runner
        app.state.strategy_performance = performance_service
        app.state.strategy_metrics_scheduler = metrics_scheduler
        app.state.strategy_repository = repository
        app.state.strategy_risk_repository = risk_repository
        app.state.strategy_feedback_repository = resources.feedback_repository
        app.state.strategy_runtime_simulation_repository = (
            resources.runtime_simulation_repository
        )
        app.state.strategy_resources = resources
        app.state.strategy_settings = settings
        app.state.strategy_runtime_telemetry = resources.runtime_telemetry
        app.state.strategy_command_service = None
        if resources.runtime_simulation_repository is not None:
            try:
                await resources.runtime_simulation_repository.ensure_schema()
            except Exception:
                LOGGER.exception("Failed to ensure strategy runtime simulation schema")
        if market_data_helper is not None:
            app.state.market_data_bootstrapper = market_data_helper

        if risk_repository is not None:
            if resources.risk_manager is None:
                resources.risk_manager = StrategyRiskManager()
            await resources.refresh_risk_settings()
            try:
                await resources._maybe_retry_position_subscriber()
            except Exception:
                LOGGER.debug(
                    "Position subscriber retry skipped after risk refresh",
                    exc_info=True,
                )

        if resources.position_subscriber is not None:
            try:
                await resources.start_position_subscriber()
                LOGGER.info(
                    "Position subscriber started successfully after strategy load"
                )
            except Exception:
                LOGGER.exception("Failed to start position subscriber")

        if resources.account_snapshot_listener is not None:
            try:
                await resources.start_account_snapshot_listener()
                LOGGER.info("Account snapshot listener started successfully")
            except Exception:
                LOGGER.exception("Failed to start account snapshot listener")

        if runner is not None:
            resources.attach_market_data_handlers(runner)
            resources.attach_risk_manager_handlers(runner)
            app.state.strategy_command_service = StrategyCommandService(
                manager=resources.manager,
                runner=runner,
                order_executor=resources.order_executor,
                publisher=resources.pubsub_channel,
                intent_channel=getattr(settings, "intent_channel", "strategy.intent"),
                audit_channel=getattr(settings, "audit_channel", "strategy.audit"),
                enabled=bool(getattr(settings, "dom_guardrails_intent_enabled", True)),
            )
            if resources.redis_manager is not None:
                try:
                    redis_client = await resources.redis_manager.get_client()
                    raw = await redis_client.get(_DOM_GUARDRAILS_CONFIG_REDIS_KEY)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            config_payload = parsed.get("config")
                            if isinstance(config_payload, dict):
                                merged = _default_dom_guardrails_config_payload(
                                    settings
                                )
                                merged.update(config_payload)
                                if resources.guardrails is not None:
                                    resources.guardrails.set_config(
                                        _build_dom_guardrails_runtime_config(merged)
                                    )
                                app.state.strategy_command_service.set_enabled(
                                    bool(
                                        merged.get(
                                            "dom_guardrails_intent_enabled", True
                                        )
                                    )
                                )
                except Exception:
                    LOGGER.exception("Failed to load persisted DOM guardrails config")
        if performance_service is not None:
            performance_service.set_runtime_observer(None)
        if orders_endpoint is not None:
            resources.shared_dependencies["orders_service_endpoint"] = orders_endpoint
        else:
            resources.shared_dependencies.pop("orders_service_endpoint", None)
        if market_data_endpoint is not None:
            resources.shared_dependencies[
                "market_data_service_endpoint"
            ] = market_data_endpoint
        else:
            resources.shared_dependencies.pop("market_data_service_endpoint", None)
        resources.manager.set_shared_dependencies(**resources.shared_dependencies)
        app.state.orders_service_endpoint = orders_endpoint
        app.state.market_data_endpoint = market_data_endpoint
        app.state.strategy_subscription_metrics = resources.subscription_metrics
        app.state.strategy_monitor = resources.monitor

        predictive_runner = resources.predictive_runner
        app.state.predictive_runner = predictive_runner

        predictive_settings = getattr(settings, "predictive", None)
        pubsub_channel = resources.pubsub_channel

        def _resolve_redis_channel(channel: str | None) -> str | None:
            if not channel:
                return None
            base = str(channel).strip()
            if not base:
                return None
            prefix_value = resources.shared_dependencies.get("redis_channel_prefix", "")
            prefix = str(prefix_value or "")
            return f"{prefix}{base}" if prefix else base

        async def _start_predictive_listener(
            channel: str, label: str, handler: Callable[[Mapping[str, object]], None]
        ) -> None:
            try:
                listener = await pubsub_channel.listen(channel)
            except Exception:  # pragma: no cover - defensive bridge
                LOGGER.exception(
                    "Failed to subscribe to predictive %s channel %s", label, channel
                )
                return
            predictive_listeners.append(listener)

            async def _consume() -> None:
                try:
                    async for message in listener:
                        if not isinstance(message, Mapping):
                            continue
                        try:
                            handler(message)
                        except Exception:  # pragma: no cover - defensive bridge
                            LOGGER.exception(
                                "Predictive %s handler raised for channel %s",
                                label,
                                channel,
                            )
                except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                    raise
                except Exception:  # pragma: no cover - defensive bridge
                    LOGGER.exception(
                        "Predictive %s listener for channel %s failed", label, channel
                    )
                finally:
                    close = getattr(listener, "aclose", None)
                    if callable(close):
                        try:
                            await close()
                        except Exception:  # pragma: no cover - defensive cleanup
                            LOGGER.exception(
                                "Failed to close predictive %s listener for %s",
                                label,
                                channel,
                            )

            task = asyncio.create_task(
                _consume(),
                name=f"predictive-{label}-listener",
            )
            background_tasks.append(task)

        if (
            predictive_runner is not None
            and predictive_settings is not None
            and pubsub_channel is not None
        ):
            result_channel = _resolve_redis_channel(
                getattr(predictive_settings, "result_channel", None)
            )
            activation_channel = _resolve_redis_channel(
                getattr(predictive_settings, "activation_channel", None)
            )
            if result_channel:
                await _start_predictive_listener(
                    result_channel,
                    "result",
                    predictive_runner.handle_training_result,
                )
            if activation_channel:
                await _start_predictive_listener(
                    activation_channel,
                    "activation",
                    predictive_runner.handle_activation_event,
                )

        async def _dispatch_trade_signal(
            message: Mapping[str, object],
            *,
            strategy_type: str,
            signal_source: str,
        ) -> None:
            payload = dict(message)
            payload.setdefault("type", "news_signal")
            payload.setdefault("stream", "news_signal")
            payload.setdefault("signal_source", signal_source)
            action = payload.get("action")
            normalized_action = (
                action.strip().lower()
                if isinstance(action, str) and action.strip()
                else None
            )
            if normalized_action == "hold":
                signal_id_value = payload.get("signal_id") or payload.get("signalId")
                signal_id = (
                    str(signal_id_value).strip() if signal_id_value is not None else ""
                )
                if signal_id and news_trade_execution_repository is not None:
                    try:
                        await news_trade_execution_repository.record_execution(
                            signal_id=signal_id,
                            status="skipped",
                            order_id=None,
                            reason="hold_action_no_order",
                            filled_qty=None,
                            filled_price=None,
                        )
                    except Exception:
                        LOGGER.debug(
                            "Failed to record hold execution for signal %s",
                            signal_id,
                            exc_info=True,
                        )
                return

            targets: list[str] = []
            explicit_names = [
                payload.get("strategy"),
                payload.get("strategy_name"),
                payload.get("runtime_name"),
            ]
            for candidate in explicit_names:
                if isinstance(candidate, str) and candidate.strip():
                    targets.append(candidate.strip())

            strategy_id = payload.get("strategy_id") or payload.get("strategyId")
            normalized_identifier = normalize_strategy_identifier(strategy_id)
            if normalized_identifier is not None:
                for strategy in resources.manager.iter_strategies():
                    if (
                        normalize_strategy_identifier(strategy.identifier)
                        == normalized_identifier
                    ):
                        targets.append(strategy.name)

            if not targets:
                for strategy in resources.manager.iter_strategies():
                    if getattr(strategy, "strategy_type", None) == strategy_type:
                        targets.append(strategy.name)

            if not targets:
                LOGGER.warning(
                    "Received trade signal without target strategy: %s",
                    payload,
                )
                return

            await asyncio.gather(
                *(
                    runner.dispatch_market_event(target, payload)
                    for target in dict.fromkeys(targets)
                ),
                return_exceptions=True,
            )

        async def _start_trade_signal_listener(
            channel: str,
            *,
            strategy_type: str,
            signal_source: str,
            task_name: str,
        ) -> None:
            try:
                listener = await pubsub_channel.listen(channel)
            except Exception:  # pragma: no cover - defensive bridge
                LOGGER.exception(
                    "Failed to subscribe to trade signal channel %s", channel
                )
                return
            predictive_listeners.append(listener)

            async def _consume() -> None:
                try:
                    async for message in listener:
                        if not isinstance(message, Mapping):
                            continue
                        await _dispatch_trade_signal(
                            message,
                            strategy_type=strategy_type,
                            signal_source=signal_source,
                        )
                except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                    raise
                except Exception:  # pragma: no cover - defensive bridge
                    LOGGER.exception(
                        "Trade signal listener for channel %s failed", channel
                    )
                finally:
                    close = getattr(listener, "aclose", None)
                    if callable(close):
                        try:
                            await close()
                        except Exception:  # pragma: no cover - defensive cleanup
                            LOGGER.exception(
                                "Failed to close news trade signal listener for %s",
                                channel,
                            )

            task = asyncio.create_task(
                _consume(),
                name=task_name,
            )
            background_tasks.append(task)

        if pubsub_channel is not None:
            trade_signal_channel = _resolve_redis_channel(
                getattr(settings, "news_trade_signal_channel", None)
            )
            if trade_signal_channel:
                await _start_trade_signal_listener(
                    trade_signal_channel,
                    strategy_type="news_llm_trade",
                    signal_source="news_service",
                    task_name="news-trade-signal-listener",
                )
        async def _synchronize_strategies_with_schedule() -> None:
            interval_cfg = getattr(
                settings,
                "strategy_schedule_sync_interval_seconds",
                _SCHEDULE_SYNC_INTERVAL_SECONDS,
            )
            try:
                interval = (
                    float(interval_cfg)
                    if interval_cfg is not None
                    else _SCHEDULE_SYNC_INTERVAL_SECONDS
                )
            except (TypeError, ValueError):
                interval = _SCHEDULE_SYNC_INTERVAL_SECONDS
            interval = max(5.0, interval)
            while True:
                try:
                    await asyncio.sleep(interval)
                    actions = resources.manager.synchronize()
                    await _apply_synchronization_actions(actions, stage="scheduled")
                except asyncio.CancelledError:
                    raise
                except StrategyRegistrationError:
                    LOGGER.exception(
                        "Failed to synchronize strategies in schedule loop"
                    )
                except Exception:
                    LOGGER.exception(
                        "Unexpected failure in schedule synchronization loop"
                    )

        schedule_sync_task = asyncio.create_task(
            _synchronize_strategies_with_schedule(),
            name="strategy-schedule-sync",
        )
        background_tasks.append(schedule_sync_task)

        async def _retry_strategy_subscriptions() -> None:
            retry_interval = (
                settings.market_data_retry_interval_seconds
                if settings.market_data_retry_interval_seconds is not None
                else _DEFAULT_MARKET_DATA_RETRY_INTERVAL
            )
            attempt = 0
            coordinator = resources.subscription_coordinator
            try:
                while True:
                    await _ensure_market_data_helper()
                    try:
                        synced = await resources.seed_market_data_subscriptions()
                    except MarketDataServiceUnavailable as exc:
                        resources.subscription_metrics.record_failure()
                        LOGGER.warning(
                            "Market data service unavailable when synchronising strategy subscriptions: %s",
                            exc,
                            extra={
                                "event": "strategy.market_data.subscription_failure",
                                "stage": "retry",
                                "reason": "unavailable",
                                "retry_attempt": attempt + 1,
                            },
                        )
                        synced = False
                    except Exception:  # pragma: no cover - defensive logging
                        resources.subscription_metrics.record_failure()
                        LOGGER.exception(
                            "Failed to synchronize strategy market data subscriptions in background",
                            extra={
                                "event": "strategy.market_data.subscription_failure",
                                "stage": "retry",
                                "reason": "unexpected_error",
                                "retry_attempt": attempt + 1,
                            },
                        )
                        synced = False
                    if synced:
                        break
                    attempt += 1
                    if coordinator is not None:
                        coordinator.record_retry_attempt()
                    else:
                        resources.subscription_metrics.record_retry()
                    await asyncio.sleep(retry_interval)
            except (
                asyncio.CancelledError
            ):  # pragma: no cover - cooperative cancellation
                raise

        async def _monitor_dom_streams() -> None:
            interval_cfg = settings.market_data_dom_refresh_seconds
            try:
                interval = float(interval_cfg) if interval_cfg is not None else 15.0
            except (TypeError, ValueError):
                interval = 15.0
            interval = max(interval, 10.0)
            stale_threshold = max(interval * 4.0, 60.0)
            while True:
                try:
                    await asyncio.sleep(interval)
                    telemetry_service = resources.runtime_telemetry
                    dom_service = resources.dom_service
                    if telemetry_service is None or dom_service is None:
                        continue
                    now = datetime.now(timezone.utc)
                    loop_monotonic = time.monotonic()
                    await _refresh_dom_strategies(
                        resources,
                        telemetry_service,
                        now=now,
                        loop_monotonic=loop_monotonic,
                        stale_threshold=stale_threshold,
                        interval=interval,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception(
                        "DOM stream monitor encountered an unexpected error"
                    )

        try:
            seeded = await asyncio.wait_for(
                _seed_market_data_subscriptions(),
                timeout=_MARKET_DATA_SEED_TIMEOUT,
            )
        except asyncio.TimeoutError:
            resources.subscription_metrics.record_failure()
            LOGGER.warning(
                "Timed out seeding strategy market data subscriptions after %.1fs; continuing in background",
                _MARKET_DATA_SEED_TIMEOUT,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "stage": "seed",
                    "reason": "timeout",
                },
            )
            seeded = False
        except MarketDataServiceUnavailable as exc:
            resources.subscription_metrics.record_failure()
            LOGGER.warning(
                "Market data service unavailable when synchronising strategy subscriptions: %s",
                exc,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "stage": "seed",
                    "reason": "unavailable",
                },
            )
            seeded = False
        if not seeded and resources.subscription_coordinator is not None:
            task = asyncio.create_task(
                _retry_strategy_subscriptions(),
                name="strategy-market-data-refresh",
            )
            background_tasks.append(task)

        dom_monitor_task = asyncio.create_task(
            _monitor_dom_streams(),
            name="strategy-dom-monitor",
        )
        background_tasks.append(dom_monitor_task)

        if runner is not None:
            stream_supervisor = StrategyStreamSupervisor(
                resources,
                runner,
                interval_seconds=getattr(
                    settings,
                    "market_data_stream_supervisor_interval_seconds",
                    30.0,
                ),
                inactivity_threshold_seconds=getattr(
                    settings,
                    "market_data_inactivity_threshold_seconds",
                    180.0,
                ),
                recovery_max_attempts=getattr(
                    settings,
                    "market_data_recovery_max_attempts",
                    3,
                ),
                auto_restart_enabled=getattr(
                    settings,
                    "market_data_service_auto_restart_enabled",
                    False,
                ),
            )
            app.state.strategy_stream_supervisor = stream_supervisor
            supervisor_task = asyncio.create_task(
                stream_supervisor.run(),
                name="strategy-stream-supervisor",
            )
            background_tasks.append(supervisor_task)

        if (
            performance_service is not None
            and resources.redis_manager is not None
            and settings.orders_fill_channel
            and settings.orders_status_channel
        ):

            async def _on_manual_intervention(payload: Mapping[str, Any]) -> None:
                if runner is None:
                    return
                try:
                    runner.handle_manual_intervention(payload)
                except Exception:
                    LOGGER.debug(
                        "Failed to handle manual intervention payload",
                        exc_info=True,
                    )

            pubsub = resources.pubsub_channel
            if pubsub is None:
                pubsub = PubSubChannel(
                    resources.redis_manager,
                    restart_on_reconnect_failure=True,
                    **pubsub_kwargs,
                )
                resources.pubsub_channel = pubsub
            orders_event_bridge = OrdersEventBridge(
                pubsub,
                performance_service,
                status_channel=settings.orders_status_channel,
                fill_channel=settings.orders_fill_channel,
                channel_prefix=settings.orders_channel_prefix or "",
                risk_manager=resources.risk_manager,
                strategy_repository=repository,
                feedback_repository=resources.feedback_repository,
                news_trade_execution_repository=news_trade_execution_repository,
                manual_intervention_callback=_on_manual_intervention,
                manual_detection_enabled=bool(
                    getattr(settings, "dom_guardrails_manual_enabled", True)
                ),
            )
            await orders_event_bridge.start()
            app.state.orders_event_bridge = orders_event_bridge

        if resources.account_snapshot_listener is not None:
            try:
                await resources.start_account_snapshot_listener()
                LOGGER.info("Account snapshot listener started successfully")
            except Exception:
                LOGGER.exception("Failed to start account snapshot listener")

        if market_data_helper is not None and settings.market_data_rest_instruments:
            throttles = strategy_throttles or {}
            if not throttles:
                throttles = {}
                if settings.market_data_dom_throttle_seconds is not None:
                    throttles["dom"] = settings.market_data_dom_throttle_seconds
                if settings.market_data_ticker_throttle_seconds is not None:
                    throttles["ticker"] = settings.market_data_ticker_throttle_seconds
                if settings.market_data_bar_throttle_seconds is not None:
                    throttles["bar"] = settings.market_data_bar_throttle_seconds

            if throttles:
                throttles = {
                    (
                        "latest_price"
                        if str(key).strip().lower() in {"ticker", "tick", "ticks"}
                        else str(key).strip().lower()
                    ): value
                    for key, value in throttles.items()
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
                    stream_keys = {"bar"}
                for symbol, timeframe in settings.market_data_rest_instruments:
                    now = datetime.now(timezone.utc)
                    if stream_keys - {"bar"} and not is_market_open(now, symbol=symbol):
                        next_open = next_market_open(now, symbol=symbol)
                        LOGGER.info(
                            "Skipping configured strategy market data subscription for %s (%s); market is closed",
                            symbol,
                            timeframe or "",
                            extra={
                                "event": "strategy.market_data.subscription_skipped",
                                "stage": "bootstrap",
                                "reason": "market_closed",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                                "next_open_at": next_open.isoformat(),
                            },
                        )
                        continue
                    try:
                        result = await market_data_helper.ensure_subscription(
                            _MARKET_DATA_OWNER_ID,
                            symbol,
                            timeframe,
                            source="strategy-bootstrap",
                            streams=stream_keys,
                            throttles=throttles,
                            metadata={
                                "owner_id": _MARKET_DATA_OWNER_ID,
                                "origin": "strategy-settings",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                            },
                        )
                    except MarketDataServiceUnavailable as exc:
                        resources.subscription_metrics.record_failure()
                        LOGGER.warning(
                            "Market data service unavailable when ensuring strategy market data for %s (%s): %s",
                            symbol,
                            timeframe,
                            exc,
                            extra={
                                "event": "strategy.market_data.subscription_failure",
                                "stage": "bootstrap",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                                "reason": "unavailable",
                            },
                        )
                        continue
                    except Exception:  # pragma: no cover - defensive logging
                        resources.subscription_metrics.record_failure()
                        LOGGER.exception(
                            "Failed to ensure strategy market data for %s (%s)",
                            symbol,
                            timeframe,
                            extra={
                                "event": "strategy.market_data.subscription_failure",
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
                        resources.subscription_metrics.record_failure()
                        LOGGER.warning(
                            "Failed to ensure strategy market data for %s (%s): %s",
                            symbol,
                            timeframe,
                            result.error,
                            extra={
                                "event": "strategy.market_data.subscription_failure",
                                "stage": "bootstrap",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                                "reason": "rejected",
                            },
                        )
            else:  # pragma: no cover - configuration without enabled streams
                LOGGER.warning(
                    "Strategy market data helper configured without enabled streams",
                )

        if registrar is not None:
            await registrar.start()
            app.state.service_registrar = registrar

        try:
            yield
        except asyncio.CancelledError:
            LOGGER.info("Strategy service lifespan cancelled; shutting down")
        finally:
            if stream_supervisor is not None:
                stream_supervisor.stop()
            for task in background_tasks:
                task.cancel()
            if background_tasks:
                await asyncio.gather(*background_tasks, return_exceptions=True)
            for listener in predictive_listeners:
                close = getattr(listener, "aclose", None)
                if callable(close):
                    try:
                        await close()
                    except Exception:  # pragma: no cover - defensive cleanup
                        LOGGER.exception("Failed to close predictive listener")
            if runner is not None:
                await runner.shutdown()
            if metrics_scheduler is not None:
                await metrics_scheduler.shutdown()
            if screener_service is not None:
                await screener_service.shutdown()
            if orders_event_bridge is not None:
                await orders_event_bridge.stop()
            # Stop position subscriber if available
            if resources.position_subscriber is not None:
                try:
                    await resources.stop_position_subscriber()
                    LOGGER.info("Position subscriber stopped successfully")
                except asyncio.CancelledError:
                    LOGGER.info(
                        "Position subscriber shutdown cancelled; continuing teardown"
                    )
                except Exception:
                    LOGGER.exception("Failed to stop position subscriber")
            if resources.account_snapshot_listener is not None:
                try:
                    await resources.stop_account_snapshot_listener()
                    LOGGER.info("Account snapshot listener stopped successfully")
                except asyncio.CancelledError:
                    LOGGER.info(
                        "Account snapshot listener shutdown cancelled; continuing teardown"
                    )
                except Exception:
                    LOGGER.exception("Failed to stop account snapshot listener")
            if resources.subscription_coordinator is not None:
                try:
                    await resources.subscription_coordinator.release_all()
                except asyncio.CancelledError:
                    LOGGER.info(
                        "Subscription coordinator release cancelled; continuing teardown"
                    )
            if market_data_helper is not None:
                for symbol, timeframe in ensured_subscriptions:
                    try:
                        result = await market_data_helper.release_subscription(
                            _MARKET_DATA_OWNER_ID,
                            symbol,
                            timeframe,
                            source="strategy-bootstrap",
                        )
                        if not result.success:
                            LOGGER.warning(
                                "Failed to release strategy market data for %s (%s): %s",
                                symbol,
                                timeframe,
                                result.error,
                            )
                    except Exception:  # pragma: no cover - defensive cleanup
                        LOGGER.exception(
                            "Failed to release strategy market data for %s (%s)",
                            symbol,
                            timeframe,
                        )
                if helper_created:
                    await market_data_helper.aclose()
            if database_engine is not None:
                await database_engine.dispose()
            if registrar is not None:
                try:
                    await registrar.stop()
                except ServiceRegistrationError:
                    LOGGER.exception("Failed to unregister strategy service from Redis")
                app.state.service_registrar = None
            if service_discovery is not None:
                app.state.service_discovery = None
            if registration_config is not None:
                app.state.service_registration = None
            _set_runner_status(False, "strategy runner shut down")
            data_layer_manager = resources.data_layer_manager
            if data_layer_manager is not None:
                close_coro = getattr(data_layer_manager, "aclose", None)
                close_fn = getattr(data_layer_manager, "close", None)
                try:
                    if callable(close_coro):
                        await close_coro()
                    elif callable(close_fn):
                        close_fn()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.debug(
                        "Failed to close data layer manager during shutdown",
                        exc_info=True,
                    )
                resources.data_layer_manager = None
            reset_data_source_manager()
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            if resources.risk_client is not None:
                await resources.risk_client.aclose()
            if resources.orders_client is not None:
                await resources.orders_client.aclose()
            if broker_capability_client is not None:
                await broker_capability_client.close()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None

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
    app.state.stage_graph_runtime_class = StageGraphRuntime

    app.add_middleware(RequestIdMiddleware, header_name=settings.request_id_header)
    install_audit_http_middleware(app, service="strategy", reporter=audit_reporter)

    # Configure CORS: when '*' is used together with credentials, browsers may reject
    # responses that include 'Access-Control-Allow-Origin: *' and 'Allow-Credentials: true'.
    # To ensure the response echoes the actual Origin, switch to a permissive regex
    # when the configuration contains '*'.
    _allowed_origins = list(settings.cors_allow_origins)
    _origin_regex: str | None = None
    if "*" in _allowed_origins:
        # Use regex to match any origin and have Starlette echo the request origin
        _origin_regex = ".*"
        _allowed_origins = []

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_origin_regex=_origin_regex,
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
