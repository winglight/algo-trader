"""FastAPI application factory integrating shared backend resources."""

from __future__ import annotations

import asyncio
import httpx
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
import copy
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from collections.abc import Iterable
from importlib.util import find_spec
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import parse_qs, quote, urlparse
from uuid import uuid4

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

if find_spec("app_logging") is not None:
    from ati_shared_sdk.app_logging.environment import build_logging_config
    from ati_shared_sdk.app_logging.setup import setup_logging
else:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.app_logging.environment import build_logging_config
    from ati_shared_sdk.app_logging.setup import setup_logging

if find_spec("redis_client") is not None:
    from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
    from ati_shared_sdk.redis_client.settings import RedisSettings
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
else:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.redis_client.manager import RedisClientManager, RedisDependencyError
    from ati_shared_sdk.redis_client.settings import RedisSettings
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel

if find_spec("queue_manager") is not None:
    from ati_shared_sdk.queue_manager.queue import TaskQueue
    from ati_shared_sdk.queue_manager.settings import QueueSettings, RetryPolicy
else:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.queue_manager.queue import TaskQueue
    from ati_shared_sdk.queue_manager.settings import QueueSettings, RetryPolicy

if find_spec("ati_shared_sdk.shared.metrics") is not None:
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics, get_metrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover - installed package path
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics, get_metrics
else:  # pragma: no cover - fallback when executed as part of the src package
    from ati_shared_sdk.shared.metrics import ObservabilityMetrics, get_metrics

from .account import AccountServiceClient
from .orders import OrderServiceClient
from .risk import RiskServiceClient
from .simulation import SimulationServiceClient
from .strategy import StrategyServiceClient
from .predictive_inference import PredictiveInferenceClient
from .ai_model_ops import ModelOpsServiceClient
from .ai_model_ops_store import JobEventStore
from .news import NewsServiceClient
from .discovery import build_service_url, normalize_service_url
from .config import (
    AppSettings,
    ServiceDocConfig,
    load_app_settings,
    _merge_managed_services_with_discovery,
)
from .environment import ensure_server_env_loaded
from .anyio_compat import register_asyncio_loop
from .middleware import (
    AuthMiddleware,
    CredentialedWildcardCORSMiddleware,
    DemoModeMiddleware,
    LocalFeatureEntitlementMiddleware,
    MembershipAccessMiddleware,
    RequestIdMiddleware,
)
try:  # pragma: no cover - optional database dependency
    if find_spec("database") is not None:
        from ati_shared_sdk.database import (
            DatabaseSettings,
            create_async_engine,
            create_session_factory,
        )
    else:  # pragma: no cover - fallback when executed as part of the src package
        from ati_shared_sdk.database import (
            DatabaseSettings,
            create_async_engine,
            create_session_factory,
        )
except Exception:  # pragma: no cover - database optional
    DatabaseSettings = None  # type: ignore[assignment]
    create_async_engine = None  # type: ignore[assignment]
    create_session_factory = None  # type: ignore[assignment]

from .notifications import NotificationManager, NotificationRepository
from .notification_localization import attach_localized_content, build_service_restart_content
from .notification_settings import (
    NotificationDispatcher,
    NotificationSettingsManager,
    NotificationSettingsRepository,
)
from .cloud_runtime_config import CloudRuntimeConfigRepository
from src.indicator_library.service import IndicatorLibraryService
from .screener_notifications import ScreenerNotificationBridge
from .market_data import MarketDataCatalog, MarketDataServiceClient
from .market_stream import MarketSubscriptionStreamManager
from .market_subscriptions import (
    MarketSubscriptionCoordinator,
    MARKET_SYMBOL_TOPICS,
    parse_market_topic,
)
from ati_shared_sdk.common.audit import build_audit_reporter_from_env
from ati_shared_sdk.common.audit_logging import install_audit_log_handler
from ati_shared_sdk.common.broker_switch import BrokerSwitchStore
from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
from ati_shared_sdk.common.license_state import (
    LocalLicenseManager,
    _parse_dt,
    cloud_license_sync_enabled,
)
from ati_shared_sdk.common.predictive_runtime import (
    FusionConfig,
    FusionStrategy,
    PredictiveModelRepository,
    PredictiveModelState,
)
from ati_shared_sdk.common.service_clients import (
    DiscoveredServiceClientBootstrap,
    DiscoveredServiceClientSpec,
    stop_discovered_service_clients,
)
from ati_shared_sdk.shared.service_config import ServiceConfigResolver
from .resources import AppResources
from .docs_ui import configure_docs_ui, configure_redoc_docs
from .services import (
    ManagedServiceConfig,
    RestartError,
    ServiceController,
    ServiceHealthChecker,
    ServiceRegistry,
)
from .discovery import (
    RedisServiceDiscovery,
    ServiceDiscovery,
    ServiceDiscoveryError,
    ServiceInstance,
)
from .websocket import (
    WebSocketHub,
    forward_redis_events,
    RedisForwarderStatus,
    MARKET_DATA_BACKFILL_TOPIC_PREFIX,
)
from .audit_signal_monitor import AuditSignalMonitor
from .broker_switch import BrokerAdapterSwitchOrchestrator, HttpBrokerSwitchControl
from .orders_stream import OrdersSnapshotBroadcaster
from .telemetry import track_server_start
from .routes import include_routes
__all__ = ["create_app"]


LOGGER = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

_DYNAMIC_TOPIC_BASE_PREFIXES = frozenset({MARKET_DATA_BACKFILL_TOPIC_PREFIX})

_DEFAULT_OPTIONAL_DISCOVERY_SERVICES = frozenset(
    {
        "agents",
        "ai-model-ops",
        "broker-runner",
        "news-service",
        "screeners",
        "strategy-spec",
        "strategy-studio",
        "strategy-studio-service",
        "strategy_studio",
    }
)


def _is_localhost_service_url(value: str | None) -> bool:
    if not value:
        return False
    lowered = value.strip().lower()
    return (
        lowered.startswith("http://localhost")
        or lowered.startswith("https://localhost")
        or lowered.startswith("http://127.0.0.1")
        or lowered.startswith("https://127.0.0.1")
    )


def _parse_optional_discovery_service_names(raw: str | None) -> set[str]:
    if not raw:
        return set()
    tokens = raw.replace(";", ",").split(",")
    return {token.strip() for token in tokens if token.strip()}


def _resolve_optional_discovery_service_names(settings: AppSettings) -> set[str]:
    optional_map = {
        "account": settings.account_service_url,
        "orders": settings.orders_service_url,
        "market-data": settings.market_data_service_url,
        "risk": settings.risk_service_url,
        "simulation": settings.simulation_service_url,
        "strategy": settings.strategy_service_url,
        "strategy-studio": settings.strategy_studio_service_url,
        "ai-model-ops": settings.ai_model_ops_service_url,
        "news-service": settings.news_service_url,
        "audit": settings.audit_service_url,
        "agents": settings.agents_service_url,
    }
    optional_names = {
        name
        for name, value in optional_map.items()
        if not (isinstance(value, str) and value.strip())
    }
    optional_names |= _parse_optional_discovery_service_names(
        os.environ.get("OPTIONAL_DISCOVERY_SERVICES")
    )
    optional_names |= set(_DEFAULT_OPTIONAL_DISCOVERY_SERVICES)
    if _is_localhost_service_url(settings.audit_service_url):
        optional_names.add("audit")
    if _is_localhost_service_url(settings.simulation_service_url):
        optional_names.add("simulation")
    return optional_names


async def _wait_for_redis_manager_ready(
    redis_manager: RedisClientManager | None,
    *,
    retry_delay: float = 1.0,
    client_retry_delay: float = 0.5,
) -> None:
    if redis_manager is None:
        return
    while True:
        try:
            connected = await redis_manager.ensure_connected()
        except Exception:
            connected = False
        if connected:
            try:
                await redis_manager.get_client()
            except Exception:
                await asyncio.sleep(client_retry_delay)
                continue
            return
        await asyncio.sleep(retry_delay)


def _predictive_extract_stage(
    result: Mapping[str, object], stage: str
) -> Mapping[str, object]:
    payload = result.get(stage)
    if isinstance(payload, Mapping):
        return payload
    return {}


def _predictive_extract_metrics(stage: Mapping[str, object]) -> Mapping[str, float]:
    metrics: dict[str, float] = {}
    for key, value in stage.items():
        if isinstance(value, (int, float)):
            metrics[key] = float(value)
    return metrics


def _predictive_build_state(
    payload: Mapping[str, object],
    defaults: FusionConfig,
) -> PredictiveModelState | None:
    status = payload.get("status")
    if status != "succeeded":
        return None
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return None

    data_stage = _predictive_extract_stage(result, "data")
    bnn_stage = _predictive_extract_stage(result, "bnn")
    rl_stage = _predictive_extract_stage(result, "rl")
    evaluation_stage = _predictive_extract_stage(result, "evaluation")

    version = evaluation_stage.get("model_version")
    if not isinstance(version, str) or not version:
        return None

    enabled = bool(data_stage.get("news_features_enabled", defaults.enable_news_features))
    strategy_value = data_stage.get("fusion_strategy") or evaluation_stage.get("fusion_strategy")
    try:
        fusion_strategy = FusionStrategy(str(strategy_value)) if strategy_value else defaults.strategy
    except ValueError:
        fusion_strategy = defaults.strategy

    fusion_config = FusionConfig(
        enable_news_features=enabled,
        strategy=fusion_strategy,
        news_weight=float(data_stage.get("news_weight", defaults.news_weight)),
        confidence_threshold=float(
            data_stage.get("news_confidence_threshold", defaults.confidence_threshold)
        ),
        news_model_version=(
            data_stage.get("news_model_version") or defaults.news_model_version
        ),
    )
    if not enabled:
        fusion_config = FusionConfig()

    return PredictiveModelState(
        version=version,
        posterior_mean=float(bnn_stage.get("posterior_mean", 0.0)),
        posterior_std=max(float(bnn_stage.get("posterior_std", 1.0)), 1e-6),
        policy_score=float(rl_stage.get("policy_score", 0.0)),
        fusion_config=fusion_config,
        metrics=_predictive_extract_metrics(evaluation_stage),
    )


def _should_auto_configure_redis(env: Mapping[str, str]) -> bool:
    """Return ``True`` when Redis auto-configuration should run."""

    flag = env.get("SERVER_AUTO_CONFIGURE_REDIS")
    if flag is None:
        return True
    normalized = flag.strip().lower()
    if not normalized:
        return True
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return True


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    return None


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_dynamic_topic_prefix(candidate: str) -> bool:
    if not candidate:
        return False
    for base in _DYNAMIC_TOPIC_BASE_PREFIXES:
        if candidate == base or candidate.endswith(f".{base}"):
            return True
    return False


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
        if normalized == "socket_keepalive" and bool_value is not None:
            settings.extra_options["socket_keepalive"] = bool_value
            continue
        if normalized == "retry_on_timeout" and bool_value is not None:
            settings.extra_options["retry_on_timeout"] = bool_value
            continue
        settings.extra_options[key] = value

    return settings


def _queue_settings_from_env(name: str, env: Mapping[str, str]) -> QueueSettings:
    """Build :class:`QueueSettings` for ``name`` using environment overrides."""

    defaults = QueueSettings(name=name)
    retry_defaults = defaults.retry_policy

    normalized = name.upper().replace(" ", "_").replace("-", "_")
    prefix = f"{normalized}_QUEUE_"

    def _env_value(*keys: str) -> str | None:
        for key in keys:
            value = env.get(key)
            if value is not None and value != "":
                return value
        return None

    max_size = _parse_int(_env_value(f"{prefix}MAX_SIZE", "QUEUE_MAX_SIZE"))
    visibility_seconds = _parse_float(
        _env_value(f"{prefix}VISIBILITY_TIMEOUT", "QUEUE_VISIBILITY_TIMEOUT")
    )
    retry_max_attempts = _parse_int(
        _env_value(f"{prefix}MAX_ATTEMPTS", "QUEUE_MAX_ATTEMPTS")
    )
    retry_base_delay = _parse_float(
        _env_value(f"{prefix}BASE_DELAY", "QUEUE_BASE_DELAY")
    )
    retry_multiplier = _parse_float(
        _env_value(f"{prefix}BACKOFF_MULTIPLIER", "QUEUE_BACKOFF_MULTIPLIER")
    )
    retry_max_delay = _parse_float(
        _env_value(f"{prefix}MAX_DELAY", "QUEUE_MAX_DELAY")
    )

    visibility_timeout = defaults.visibility_timeout
    if visibility_seconds is not None:
        visibility_timeout = timedelta(seconds=max(visibility_seconds, 0.1))

    retry_policy = RetryPolicy(
        max_attempts=max(0, retry_max_attempts)
        if retry_max_attempts is not None
        else retry_defaults.max_attempts,
        base_delay=max(0.0, retry_base_delay)
        if retry_base_delay is not None
        else retry_defaults.base_delay,
        multiplier=max(1.0, retry_multiplier)
        if retry_multiplier is not None
        else retry_defaults.multiplier,
        max_delay=max(0.0, retry_max_delay)
        if retry_max_delay is not None
        else retry_defaults.max_delay,
    )

    return QueueSettings(
        name=name,
        max_size=max_size if max_size is not None else defaults.max_size,
        visibility_timeout=visibility_timeout,
        retry_policy=retry_policy,
    )


def _auto_configure_redis_manager(resources: AppResources, env: Mapping[str, str]) -> None:
    """Populate ``resources.redis_manager`` from ``REDIS_URL`` when possible."""

    if resources.redis_manager is not None:
        return
    if not _should_auto_configure_redis(env):
        LOGGER.debug("Server Redis auto-configuration disabled via environment variable")
        return

    redis_url = env.get("REDIS_URL")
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
    LOGGER.info(
        "Configured RedisClientManager from REDIS_URL for server application",
    )


def _auto_configure_database_factory(
    resources: AppResources, env: Mapping[str, str]
) -> None:
    """Populate ``resources.database_factory`` from ``MARIADB_URL`` when possible."""

    if resources.database_factory is not None:
        return
    dsn = str(env.get("MARIADB_URL") or "").strip()
    if not dsn:
        return
    if DatabaseSettings is None or create_async_engine is None:
        LOGGER.warning(
            "Skipping database auto-configuration because database dependencies are unavailable"
        )
        return
    try:
        database_settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:  # pragma: no cover - configuration failure
        LOGGER.warning(
            "Failed to load server database settings from environment: %s", exc
        )
        return

    def factory():
        return create_async_engine(database_settings)

    resources.database_factory = factory
    LOGGER.info("Configured database factory from MARIADB_URL for server application")


def _collect_discovery_names(
    snapshot: Mapping[str, object], registry: ServiceRegistry | None
) -> set[str]:
    names: set[str] = set()
    queried = snapshot.get("queried")
    if isinstance(queried, str):
        if queried:
            names.add(queried)
    elif isinstance(queried, Iterable):
        for entry in queried:
            if isinstance(entry, str) and entry:
                names.add(entry)
    if registry is not None:
        for service in registry.list():
            names.add(service.name)
    return names


async def _resolve_discovered_managed_services(
    *,
    settings: AppSettings,
    service_discovery: ServiceDiscovery | None,
    discovery_snapshot: Mapping[str, object],
    registry: ServiceRegistry | None = None,
) -> tuple[tuple[ManagedServiceConfig, ...], dict[str, ServiceInstance | None]]:
    if service_discovery is None or not settings.service_discovery_enabled:
        return settings.managed_services, {}

    names = _collect_discovery_names(discovery_snapshot, registry)
    discovered: dict[str, ServiceInstance | None] = {}
    try:
        discovered.update(await service_discovery.list_services())
    except ServiceDiscoveryError as exc:
        LOGGER.warning("Service discovery error while listing registrations: %s", exc)
    except Exception as exc:  # pragma: no cover - defensive logging
        LOGGER.exception("Unexpected error while listing service registrations: %s", exc)

    for name in sorted(names):
        if name in discovered:
            continue
        try:
            instance = await service_discovery.get_service(name)
        except ServiceDiscoveryError as exc:
            LOGGER.warning("Service discovery error while refreshing '%s': %s", name, exc)
            discovered[name] = None
            continue
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.exception("Unexpected discovery error for '%s': %s", name, exc)
            discovered[name] = None
            continue
        discovered[name] = instance

    merged = _merge_managed_services_with_discovery(
        settings.managed_services,
        discovered,
    )
    return merged, discovered


def _sync_discovered_managed_services(
    *,
    settings: AppSettings,
    service_discovery: ServiceDiscovery | None,
    discovery_snapshot: Mapping[str, object],
    registry: ServiceRegistry | None = None,
) -> tuple[tuple[ManagedServiceConfig, ...], dict[str, ServiceInstance | None]]:
    if service_discovery is None or not settings.service_discovery_enabled:
        return settings.managed_services, {}

    async def _runner() -> tuple[
        tuple[ManagedServiceConfig, ...],
        dict[str, ServiceInstance | None],
    ]:
        return await _resolve_discovered_managed_services(
            settings=settings,
            service_discovery=service_discovery,
            discovery_snapshot=discovery_snapshot,
            registry=registry,
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_runner())

    LOGGER.warning(
        "Skipping synchronous discovery refresh because an event loop is already running"
    )
    return settings.managed_services, {}


def _merge_settings_with_discovery(
    settings: AppSettings,
    discovered_services: Mapping[str, ServiceInstance | None],
) -> AppSettings:
    """Merge discovered service metadata into the provided settings."""

    discovered_settings = load_app_settings(discovered_services=discovered_services)

    def _pick(preferred, discovered):
        return discovered or preferred

    merged_service_docs: dict[str, ServiceDocConfig] = {
        doc.name: doc for doc in discovered_settings.service_docs
    }
    for doc in settings.service_docs:
        merged_service_docs.setdefault(doc.name, doc)

    return replace(
        settings,
        account_service_url=_pick(
            settings.account_service_url, discovered_settings.account_service_url
        ),
        orders_service_url=_pick(
            settings.orders_service_url, discovered_settings.orders_service_url
        ),
        market_data_service_url=_pick(
            settings.market_data_service_url,
            discovered_settings.market_data_service_url,
        ),
        risk_service_url=_pick(
            settings.risk_service_url, discovered_settings.risk_service_url
        ),
        simulation_service_url=_pick(
            settings.simulation_service_url, discovered_settings.simulation_service_url
        ),
        strategy_service_url=_pick(
            settings.strategy_service_url,
            discovered_settings.strategy_service_url,
        ),
        strategy_studio_service_url=_pick(
            settings.strategy_studio_service_url,
            discovered_settings.strategy_studio_service_url,
        ),
        ai_model_ops_service_url=_pick(
            settings.ai_model_ops_service_url,
            discovered_settings.ai_model_ops_service_url,
        ),
        news_service_url=_pick(
            settings.news_service_url, discovered_settings.news_service_url
        ),
        audit_service_url=_pick(
            settings.audit_service_url, discovered_settings.audit_service_url
        ),
        agents_service_url=_pick(
            settings.agents_service_url, discovered_settings.agents_service_url
        ),
        service_docs=tuple(merged_service_docs.values()),
        websocket_channels=_pick(
            settings.websocket_channels, discovered_settings.websocket_channels
        ),
        websocket_channel_mappings=_pick(
            settings.websocket_channel_mappings,
            discovered_settings.websocket_channel_mappings,
        ),
        managed_services=_pick(
            settings.managed_services, discovered_settings.managed_services
        ),
    )


async def _persist_forwarded_notification(app: FastAPI, topic: str, payload: Any) -> None:
    if topic != "notifications" or not isinstance(payload, Mapping):
        return
    manager = getattr(app.state, "notifications", None)
    if manager is None:
        return
    message = str(payload.get("message") or "").strip()
    title = payload.get("title")
    if not message:
        message = str(title or payload.get("id") or "Notification").strip()
    if not message:
        return
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    try:
        await manager.push(
            message,
            level=str(payload.get("level") or "info"),
            category=str(payload.get("category") or "general"),
            title=str(title).strip() if title not in (None, "") else None,
            metadata=dict(metadata),
        )
    except Exception:
        LOGGER.warning("Failed to persist forwarded notification", exc_info=True)


def create_app(
    settings: AppSettings | None = None,
    resources: AppResources | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""

    ensure_server_env_loaded()
    audit_reporter = build_audit_reporter_from_env(os.environ, service="api")
    provided_resources = resources
    resources = resources or AppResources()
    if resources.ai_model_ops_event_store is None:
        resources.ai_model_ops_event_store = JobEventStore()
    if resources.predictive_model_repository is None:
        resources.predictive_model_repository = PredictiveModelRepository()
    if resources.predictive_inference_engine is None:
        if os.environ.get("ENABLE_LOCAL_INFERENCE") == "true":
            from .predictive_inference_engine import LocalPredictiveInferenceEngine

            resources.predictive_inference_engine = LocalPredictiveInferenceEngine()
    queue_map: dict[str, TaskQueue] = dict(resources.queues)
    metrics: ObservabilityMetrics = resources.metrics or get_metrics()
    resources.metrics = metrics
    _auto_configure_redis_manager(resources, os.environ)
    _auto_configure_database_factory(resources, os.environ)

    base_settings = settings if settings is not None else load_app_settings()
    discovery_enabled = base_settings.service_discovery_enabled
    registry_key = base_settings.service_discovery_registry_key

    service_discovery: ServiceDiscovery | None = resources.service_discovery
    if (
        service_discovery is None
        and resources.redis_manager is not None
        and discovery_enabled
    ):
        service_discovery = RedisServiceDiscovery(
            resources.redis_manager,
            registry_key=registry_key,
        )
        resources.service_discovery = service_discovery

    discovery_snapshot: dict[str, object] = {
        "enabled": bool(discovery_enabled and service_discovery is not None),
        "registry_key": registry_key,
        "resolved": {},
        "missing": [],
        "errors": {},
        "queried": (
            "broker-runner",
            "account",
            "orders",
            "market-data",
            "risk",
            "simulation",
            "strategy",
            "strategy-studio",
            "ai-model-ops",
            "news-service",
            "audit",
            "strategy-spec",
            "screeners",
            "agents",
        ),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    def _snapshot_instance(instance: ServiceInstance, name: str, settings: AppSettings) -> dict[str, object]:
        metadata: dict[str, object] = {}
        for key, value in instance.metadata.items():
            if not isinstance(key, str):
                continue
            if isinstance(value, (str, int, float, bool)):
                metadata[key] = value
            else:
                metadata[key] = str(value)
        fallback_map = {
            "account": settings.account_service_url,
            "orders": settings.orders_service_url,
            "market-data": settings.market_data_service_url,
            "risk": settings.risk_service_url,
            "simulation": settings.simulation_service_url,
            "strategy": settings.strategy_service_url,
            "strategy-studio": settings.strategy_studio_service_url,
            "ai-model-ops": settings.ai_model_ops_service_url,
            "news-service": settings.news_service_url,
            "audit": settings.audit_service_url,
            "agents": settings.agents_service_url,
        }
        fallback = fallback_map.get(name)
        resolved_url = build_service_url(instance)
        primary = normalize_service_url(resolved_url) or resolved_url or instance.url
        secondary = normalize_service_url(fallback) or fallback
        use_secondary = False
        if isinstance(primary, str):
            text = primary.strip().lower()
            if text.startswith("http://127.0.0.1") or text.startswith("https://127.0.0.1"):
                if isinstance(secondary, str):
                    sec = secondary.strip().lower()
                    use_secondary = not (
                        sec.startswith("http://127.0.0.1")
                        or sec.startswith("https://127.0.0.1")
                        or sec.startswith("http://localhost")
                        or sec.startswith("https://localhost")
                    )
            elif text.startswith("http://localhost") or text.startswith("https://localhost"):
                if isinstance(secondary, str):
                    sec = secondary.strip().lower()
                    use_secondary = not (
                        sec.startswith("http://127.0.0.1")
                        or sec.startswith("https://127.0.0.1")
                        or sec.startswith("http://localhost")
                        or sec.startswith("https://localhost")
                    )
        effective = secondary if use_secondary and isinstance(secondary, str) else primary
        payload: dict[str, object] = {"url": effective}
        if instance.status:
            payload["status"] = instance.status
        if instance.updated_at:
            payload["updated_at"] = instance.updated_at
        if metadata:
            payload["metadata"] = metadata
        return payload

    discovered_services: dict[str, ServiceInstance | None] = {}
    resolve_required_fn: Callable[[], Awaitable[dict[str, ServiceInstance | None]]] | None = None
    pending_discovery_task: asyncio.Task[
        dict[str, ServiceInstance | None]
    ] | None = None
    deferred_managed_refresh = False
    if service_discovery is not None and discovery_enabled:
        async def _resolve_required() -> dict[str, ServiceInstance | None]:
            names = discovery_snapshot["queried"]
            optional_names = _resolve_optional_discovery_service_names(base_settings)

            def _env_float(name: str, default: float) -> float:
                raw = os.environ.get(name)
                if raw is None:
                    return default
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    return default
                if value <= 0:
                    return default
                return value

            def _env_int(name: str, default: int) -> int:
                raw = os.environ.get(name)
                if raw is None:
                    return default
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return default

            retry_initial_delay = _env_float(
                "SERVICE_DISCOVERY_RETRY_INITIAL_DELAY", 0.5
            )
            retry_max_delay = _env_float("SERVICE_DISCOVERY_RETRY_MAX_DELAY", 30.0)
            retry_multiplier = _env_float("SERVICE_DISCOVERY_RETRY_MULTIPLIER", 2.0)
            retry_multiplier = retry_multiplier if retry_multiplier >= 1.0 else 1.0
            max_attempts = _env_int("SERVICE_DISCOVERY_REQUIRED_MAX_ATTEMPTS", 0)

            if isinstance(service_discovery, RedisServiceDiscovery):
                await _wait_for_redis_manager_ready(resources.redis_manager)

            attempt = 0
            delay = retry_initial_delay

            while True:
                attempt += 1
                results: dict[str, ServiceInstance | None] = {}
                resolved: dict[str, object] = {}
                missing: list[str] = []
                errors: dict[str, str] = {}

                for name in names:
                    try:
                        instance = await service_discovery.get_service(name)
                    except ServiceDiscoveryError as exc:
                        LOGGER.error("Service discovery error for '%s': %s", name, exc)
                        errors[name] = str(exc)
                        results[name] = None
                        continue
                    if instance is None:
                        if name in optional_names:
                            LOGGER.info(
                                "Optional service '%s' not found in discovery registry", name
                            )
                        else:
                            LOGGER.warning(
                                "Required service '%s' not found in discovery registry", name
                            )
                            missing.append(name)
                        results[name] = None
                        continue
                    resolved[name] = _snapshot_instance(instance, name, base_settings)
                    results[name] = instance

                discovery_snapshot["resolved"] = resolved
                discovery_snapshot["missing"] = missing
                discovery_snapshot["errors"] = errors
                discovery_snapshot["attempt"] = attempt

                required_errors = [
                    name for name in errors.keys() if name not in optional_names
                ]
                if not missing and not required_errors:
                    return results

                if max_attempts > 0 and attempt >= max_attempts:
                    LOGGER.error(
                        "Service discovery missing required registrations after %d attempts "
                        "(missing=%s, errors=%s); proceeding with partial snapshot",
                        attempt,
                        missing,
                        required_errors,
                    )
                    return results

                wait_time = min(delay, retry_max_delay)
                LOGGER.warning(
                    "Service discovery missing required registrations (attempt %d, missing=%s, "
                    "errors=%s); retrying in %.2fs",
                    attempt,
                    missing,
                    required_errors,
                    wait_time,
                )
                await asyncio.sleep(wait_time)
                delay = min(wait_time * retry_multiplier, retry_max_delay)

        resolve_required_fn = _resolve_required
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            discovery_snapshot["pending"] = {
                "required_services": True,
                "managed_services": True,
            }
            deferred_managed_refresh = True
        else:
            pending_discovery_task = loop.create_task(_resolve_required())
            deferred_managed_refresh = True
            discovery_snapshot["pending"] = {
                "required_services": True,
                "managed_services": True,
            }
    else:
        if not discovery_enabled:
            discovery_snapshot["reason"] = "service discovery disabled"
        elif service_discovery is None:
            discovery_snapshot["reason"] = "service discovery backend unavailable"

    resources.discovered_services = dict(discovered_services)

    if settings is None:
        settings = load_app_settings(discovered_services=discovered_services)
    else:
        settings = _merge_settings_with_discovery(settings, discovered_services)

    # Uvicorn builds the application from an active event loop.  In that case
    # the deferred lifecycle refresh below is the bootstrap path; attempting a
    # second synchronous refresh would require nesting asyncio.run().
    if deferred_managed_refresh:
        merged_bootstrap, bootstrap_discovered = settings.managed_services, {}
    else:
        merged_bootstrap, bootstrap_discovered = _sync_discovered_managed_services(
            settings=settings,
            service_discovery=service_discovery,
            discovery_snapshot=discovery_snapshot,
            registry=resources.service_registry,
        )
    if bootstrap_discovered:
        discovered_services.update(bootstrap_discovered)
        resources.discovered_services = dict(discovered_services)
    if merged_bootstrap != settings.managed_services:
        settings = replace(settings, managed_services=merged_bootstrap)

    discovery_snapshot["enabled"] = bool(
        settings.service_discovery_enabled and resources.service_discovery is not None
    )
    resources.service_discovery_snapshot = discovery_snapshot

    if provided_resources is None and resources.logging_config is None:
        resources.logging_config = build_logging_config(
            app_name=settings.app_name,
            fallback_module_name="server",
        )

    notification_settings_manager = (
        resources.notification_settings_manager or NotificationSettingsManager()
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal settings, discovered_services, pending_discovery_task, deferred_managed_refresh
        nonlocal service_status_cache_task, orders_registry_monitor_task
        register_asyncio_loop(asyncio.get_running_loop())
        logger = None
        queue_metrics_task: asyncio.Task | None = None
        redis_ready_task: asyncio.Task | None = None
        license_monitor_task: asyncio.Task | None = None
        license_monitor_stop = asyncio.Event()
        queue_metrics_stop = asyncio.Event()
        screener_notification_bridge: ScreenerNotificationBridge | None = None
        if resources.logging_config is not None:
            logger = setup_logging(resources.logging_config)
            app.state.logger = logger
        if audit_reporter is not None:
            await audit_reporter.start()
            install_audit_log_handler(audit_reporter, service="api")
        app.state.audit_reporter = audit_reporter

        subscription_coordinator = getattr(
            app.state,
            "market_subscription_coordinator",
            resources.market_subscription_coordinator,
        )
        if subscription_coordinator is not None:
            try:
                await subscription_coordinator.ensure_templates_loaded()
            except Exception:
                LOGGER.warning(
                    "Failed to preload market data subscription templates",
                    exc_info=True,
                )

        if resources.redis_manager is not None:
            try:
                app.state.redis_client = await resources.redis_manager.init_pool()
            except RedisDependencyError as exc:
                raise RuntimeError("Redis support is required but not installed") from exc
            except Exception:
                LOGGER.exception(
                    "Failed to initialise Redis client; will continue retrying"
                )
                app.state.redis_client = None
            if str(
                os.environ.get("BROKER_ADAPTER_SWITCH_ENABLED", "false")
            ).strip().lower() in _TRUTHY:
                orchestrator = getattr(app.state, "broker_switch_orchestrator", None)
                if orchestrator is not None:
                    try:
                        await orchestrator.recover_incomplete_on_startup()
                    except Exception:
                        LOGGER.exception(
                            "Failed to recover incomplete broker adapter switch on startup"
                        )
            async def _await_redis_ready() -> None:
                await _wait_for_redis_manager_ready(resources.redis_manager)
                app.state.redis_client = await resources.redis_manager.get_client()
            redis_ready_task = asyncio.create_task(_await_redis_ready())

        async def _bootstrap_local_install_anchor() -> None:
            license_manager = getattr(app.state, "license_manager", None)
            if not isinstance(license_manager, LocalLicenseManager):
                return
            if not cloud_license_sync_enabled():
                license_manager.clear_boot_install_anchor()
                return
            state = license_manager.load_state()
            if isinstance(state.get("runtime_lease"), Mapping):
                license_manager.clear_boot_install_anchor()
                return
            try:
                license_manager.sync_install_anchor_with_cloud()
            except Exception:
                LOGGER.exception("Failed to synchronize local installation anchor from cloud")
                license_manager.clear_boot_install_anchor()
                return

            redis_client = getattr(app.state, "redis_client", None)
            if redis_client is None and redis_ready_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(redis_ready_task), timeout=15)
                except Exception:
                    LOGGER.warning("Redis did not become ready while caching local installation anchor")
                redis_client = getattr(app.state, "redis_client", None)
            if redis_client is None:
                return
            try:
                await license_manager.cache_boot_install_anchor(
                    redis_client,
                    boot_id=str(getattr(app.state, "license_boot_id", "")),
                    boot_started_at=getattr(app.state, "started_at", None),
                )
            except Exception:
                LOGGER.warning("Failed to cache local installation anchor in Redis", exc_info=True)

        await _bootstrap_local_install_anchor()

        app.state.queues = dict(queue_map)

        async def _collect_queue_metrics() -> None:
            interval = max(float(getattr(settings, "metrics_queue_poll_interval", 5.0)), 0.5)
            try:
                while True:
                    for name, queue in app.state.queues.items():
                        try:
                            metrics.update_queue_depth(
                                name,
                                depth=queue.size(),
                                inflight=queue.inflight(),
                            )
                        except Exception:  # pragma: no cover - defensive metrics collection
                            continue
                    try:
                        await asyncio.wait_for(queue_metrics_stop.wait(), timeout=interval)
                    except asyncio.TimeoutError:
                        continue
                    break
            except asyncio.CancelledError:  # pragma: no cover - cleanup path
                raise

        if app.state.queues:
            queue_metrics_task = asyncio.create_task(_collect_queue_metrics())

        async def _broadcast_license_snapshot() -> None:
            license_manager = getattr(app.state, "license_manager", None)
            if not isinstance(license_manager, LocalLicenseManager):
                return
            redis_client = getattr(app.state, "redis_client", None)
            if redis_client is not None:
                try:
                    await license_manager.cache_runtime_state(redis_client)
                except Exception:
                    LOGGER.warning("Failed to refresh the Redis license lease cache", exc_info=True)
            # Keep this background snapshot projection identical to the HTTP
            # license projection.  Omitting feature flags here causes clients
            # to replace a complete snapshot with a partial one and hide
            # licensed UI while the cloud monitor is running.
            from .license import screeners_admin_preview_allowed

            screeners_enabled = screeners_admin_preview_allowed(app)
            payload = {
                **license_manager.snapshot(),
                "features": {
                    "screeners": {
                        "enabled": screeners_enabled,
                        "visible": screeners_enabled,
                    }
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            hub = getattr(app.state, "websocket_hub", None)
            if hub is not None:
                await hub.broadcast("license.snapshot", payload)

        async def _cloud_license_monitor() -> None:
            try:
                interval = max(
                    60.0,
                    float(os.getenv("LICENSE_CLOUD_MONITOR_INTERVAL_SECONDS", "3600")),
                )
            except (TypeError, ValueError):
                interval = 3600.0

            def _next_license_check_delay(state: Mapping[str, Any]) -> float:
                """Never sleep past the runtime lease renewal window."""

                lease = state.get("runtime_lease")
                if not isinstance(lease, Mapping):
                    return interval
                expires_at = _parse_dt(lease.get("expires_at"))
                if expires_at is None:
                    return interval
                # Leave a five-minute window for transient gateway failures and
                # retry at least once a minute when the window has already begun.
                renew_in = (expires_at - datetime.now(timezone.utc)).total_seconds() - 300.0
                return max(60.0, min(interval, renew_in))

            try:
                while not license_monitor_stop.is_set():
                    license_manager = getattr(app.state, "license_manager", None)
                    state: Mapping[str, Any] = {}
                    if (
                        isinstance(license_manager, LocalLicenseManager)
                        and cloud_license_sync_enabled()
                    ):
                        try:
                            state = license_manager.revalidate_cloud_binding()
                            if (
                                not state.get("activation_required")
                                and isinstance(state.get("runtime_lease"), Mapping)
                            ):
                                state = license_manager.renew_runtime_lease()
                            await _broadcast_license_snapshot()
                        except ConnectionError:
                            LOGGER.warning("Cloud license monitor could not reach cloud gateway", exc_info=True)
                        except Exception:
                            LOGGER.warning("Cloud license monitor failed", exc_info=True)
                    try:
                        await asyncio.wait_for(
                            license_monitor_stop.wait(),
                            timeout=_next_license_check_delay(state),
                        )
                    except asyncio.TimeoutError:
                        continue
            except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
                raise

        license_monitor_task = asyncio.create_task(
            _cloud_license_monitor(),
            name="cloud-license-monitor",
        )

        database_engine = None
        session_factory = None
        notification_repository = None
        notification_settings_repository = None
        cloud_runtime_config_repository = None
        redis_forward_task = None
        redis_forward_stop: asyncio.Event | None = None
        redis_forward_status: RedisForwarderStatus | None = None
        strategy_push_task: asyncio.Task | None = None
        strategy_push_stop: asyncio.Event | None = None
        strategy_spec_subscription_status_task: asyncio.Task | None = None
        strategy_spec_subscription_status_stop: asyncio.Event | None = None
        strategy_spec_subscription_status_listener: Callable[[str], Awaitable[None] | None] | None = None
        strategy_list_warm_task: asyncio.Task | None = None
        strategy_spec_proxy_warm_task: asyncio.Task | None = None
        orders_snapshot_broadcaster = None
        predictive_listeners: list[Any] = []
        predictive_listener_tasks: list[asyncio.Task] = []
        strategy_spec_subscription_status_topic = "strategy_spec.subscription_status"
        strategy_spec_subscription_status_signatures: dict[int, str] = {}

        def _strategy_spec_timeframe_seconds(value: Any) -> float | None:
            text = str(value or "").strip().lower()
            if not text:
                return None
            aliases = {
                "1min": "1m",
                "minute": "1m",
                "hour": "1h",
                "daily": "1d",
                "day": "1d",
            }
            text = aliases.get(text, text)
            unit = text[-1:]
            amount_text = text[:-1] if unit in {"s", "m", "h", "d"} else text
            try:
                amount = float(amount_text)
            except (TypeError, ValueError):
                return None
            if amount <= 0:
                return None
            if unit == "s":
                return amount
            if unit == "m":
                return amount * 60.0
            if unit == "h":
                return amount * 3600.0
            if unit == "d":
                return amount * 86400.0
            return None

        def _strategy_spec_subscription_status_signature(payload: Mapping[str, Any]) -> str:
            try:
                return json.dumps(
                    payload,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                )
            except Exception:
                return repr(payload)

        def _strategy_spec_subscription_status_interval(
            payloads: Iterable[Mapping[str, Any]],
        ) -> float:
            intervals: list[float] = []
            for payload in payloads:
                deployment = payload.get("deployment")
                if isinstance(deployment, Mapping):
                    bindings = deployment.get("subscriptionBindings") or deployment.get("subscription_bindings")
                    if isinstance(bindings, list):
                        for binding in bindings:
                            if not isinstance(binding, Mapping):
                                continue
                            seconds = _strategy_spec_timeframe_seconds(
                                binding.get("timeframe") or binding.get("interval")
                            )
                            if seconds is not None:
                                intervals.append(seconds)
                groups = payload.get("runtimeLogGroups")
                if not isinstance(groups, Mapping):
                    continue
                rows = groups.get("subscription")
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, Mapping):
                        continue
                    row_payload = row.get("payload")
                    if not isinstance(row_payload, Mapping):
                        continue
                    seconds = _strategy_spec_timeframe_seconds(
                        row_payload.get("timeframe") or row_payload.get("interval")
                    )
                    if seconds is not None:
                        intervals.append(seconds)
            if not intervals:
                return 60.0
            return max(5.0, min(intervals))

        async def _strategy_spec_service_client() -> tuple[httpx.AsyncClient | None, str | None]:
            try:
                from src.server.routes.strategy_spec import _resolve_service_url

                base_url, timeout, warning = await _resolve_service_url(SimpleNamespace(app=app))  # type: ignore[arg-type]
            except Exception as exc:
                return None, str(exc)
            if not base_url:
                return None, warning or "Strategy Spec service is unavailable"
            return httpx.AsyncClient(base_url=base_url, timeout=timeout), None

        async def _load_strategy_spec_subscription_status_payloads() -> list[dict[str, Any]]:
            client, warning = await _strategy_spec_service_client()
            if client is None:
                if warning:
                    LOGGER.debug("Skipping Strategy Spec subscription status push: %s", warning)
                return []
            async with client:
                response = await client.get("/spec/deployments")
                response.raise_for_status()
                listing = response.json()
                raw_items = listing.get("items") if isinstance(listing, Mapping) else None
                items = raw_items if isinstance(raw_items, list) else []
                payloads: list[dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    if str(item.get("status") or "").strip().lower() != "running":
                        continue
                    deployment_id = item.get("deploymentId") or item.get("deployment_id")
                    try:
                        deployment_id_int = int(deployment_id)
                    except (TypeError, ValueError):
                        continue
                    groups_response = await client.get(
                        f"/spec/deployments/{deployment_id_int}/runtime-log-groups",
                        params={
                            "limit": "4",
                            "recover_market_data": "true",
                            "compact": "true",
                        },
                    )
                    groups_response.raise_for_status()
                    payloads.append(
                        {
                            "deploymentId": deployment_id_int,
                            "runtimeLogGroups": groups_response.json(),
                            "deployment": dict(item),
                            "publishedAt": datetime.now(timezone.utc).isoformat(),
                            "source": "api.subscription_status_snapshot",
                        }
                    )
                return payloads

        async def _broadcast_strategy_spec_subscription_status(
            payload: Mapping[str, Any],
            *,
            force: bool = False,
        ) -> None:
            hub = getattr(app.state, "websocket_hub", None)
            if hub is None or not hub.has_subscribers(strategy_spec_subscription_status_topic):
                return
            try:
                deployment_id = int(payload.get("deploymentId") or payload.get("deployment_id") or 0)
            except (TypeError, ValueError):
                deployment_id = 0
            signature = _strategy_spec_subscription_status_signature(payload)
            if not force and deployment_id > 0 and strategy_spec_subscription_status_signatures.get(deployment_id) == signature:
                return
            await hub.broadcast(strategy_spec_subscription_status_topic, dict(payload))
            if deployment_id > 0:
                strategy_spec_subscription_status_signatures[deployment_id] = signature

        async def _push_strategy_spec_subscription_status_snapshot(*, force: bool = False) -> float:
            payloads = await _load_strategy_spec_subscription_status_payloads()
            for payload in payloads:
                await _broadcast_strategy_spec_subscription_status(payload, force=force)
            return _strategy_spec_subscription_status_interval(payloads)

        async def _run_strategy_spec_subscription_status_worker() -> None:
            hub = getattr(app.state, "websocket_hub", None)
            if hub is None:
                return
            stop = strategy_spec_subscription_status_stop
            if stop is None:
                return
            try:
                next_interval = await _push_strategy_spec_subscription_status_snapshot(force=True)
                while hub.has_subscribers(strategy_spec_subscription_status_topic):
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=next_interval)
                        break
                    except asyncio.TimeoutError:
                        pass
                    if not hub.has_subscribers(strategy_spec_subscription_status_topic):
                        break
                    try:
                        next_interval = await _push_strategy_spec_subscription_status_snapshot()
                    except Exception:
                        LOGGER.exception("Failed to push Strategy Spec subscription status snapshot")
                        next_interval = max(30.0, next_interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Strategy Spec subscription status worker failed")

        async def _ensure_strategy_spec_subscription_status_worker() -> None:
            nonlocal strategy_spec_subscription_status_task
            nonlocal strategy_spec_subscription_status_stop
            hub = getattr(app.state, "websocket_hub", None)
            if hub is None:
                return
            if not hub.has_subscribers(strategy_spec_subscription_status_topic):
                if strategy_spec_subscription_status_task is not None:
                    strategy_spec_subscription_status_task.cancel()
                return
            if (
                strategy_spec_subscription_status_task is not None
                and not strategy_spec_subscription_status_task.done()
            ):
                return
            strategy_spec_subscription_status_stop = asyncio.Event()
            strategy_spec_subscription_status_task = asyncio.create_task(
                _run_strategy_spec_subscription_status_worker(),
                name="strategy-spec-subscription-status-push",
            )

        async def _stop_strategy_spec_subscription_status_worker() -> None:
            nonlocal strategy_spec_subscription_status_task
            nonlocal strategy_spec_subscription_status_stop
            if strategy_spec_subscription_status_stop is not None:
                strategy_spec_subscription_status_stop.set()
            if strategy_spec_subscription_status_task is not None:
                strategy_spec_subscription_status_task.cancel()
                with suppress(asyncio.CancelledError):
                    await strategy_spec_subscription_status_task
            strategy_spec_subscription_status_task = None
            strategy_spec_subscription_status_stop = None

        async def _on_strategy_spec_subscription_status_topic_change(topic: str) -> None:
            if topic != strategy_spec_subscription_status_topic:
                return
            hub = getattr(app.state, "websocket_hub", None)
            if hub is not None and hub.has_subscribers(strategy_spec_subscription_status_topic):
                await _ensure_strategy_spec_subscription_status_worker()
            else:
                await _stop_strategy_spec_subscription_status_worker()

        strategy_spec_subscription_status_listener = _on_strategy_spec_subscription_status_topic_change
        hub.add_subscription_listener(strategy_spec_subscription_status_listener)

        if resources.database_factory is not None:
            database_engine = resources.database_factory()
            app.state.database_engine = database_engine
            if create_session_factory is not None:
                try:
                    session_factory = create_session_factory(database_engine)
                except AttributeError:
                    session_factory = None
            else:
                session_factory = getattr(database_engine, "session_factory", None)
                if callable(session_factory):
                    session_factory = session_factory()
                else:
                    session_factory = None
            if session_factory is not None:
                notification_repository = NotificationRepository(session_factory)
                app.state.notification_repository = notification_repository
                notification_settings_repository = NotificationSettingsRepository(session_factory)
                app.state.notification_settings_repository = notification_settings_repository
                await notification_settings_manager.configure_repository(notification_settings_repository)
                cloud_runtime_config_repository = CloudRuntimeConfigRepository(session_factory)
                app.state.cloud_runtime_config_repository = cloud_runtime_config_repository
                app.state.indicator_library_service = IndicatorLibraryService(
                    session_factory,
                    encryption_secret=settings.jwt_secret,
                )
                if resources.notification_manager is None:
                    current_manager = getattr(app.state, "notifications", None)
                    max_size = getattr(current_manager, "_max_size", 200) if current_manager else 200
                    app.state.notifications = NotificationManager(
                        max_size=max_size,
                        repository=notification_repository,
                        dispatcher=getattr(app.state, "notification_dispatcher", None),
                        redis_manager=resources.redis_manager,
                    )

        if resources.redis_manager is not None:
            screener_notification_bridge = ScreenerNotificationBridge(
                redis_manager=resources.redis_manager,
                settings=notification_settings_manager,
                dispatcher=app.state.notification_dispatcher,
                notifications=app.state.notifications,
                websocket_hub=getattr(app.state, "websocket_hub", None),
            )
            screener_notification_bridge.start()
            app.state.screener_notification_bridge = screener_notification_bridge

        if resources.redis_manager is not None and settings.websocket_channels:
            redis_forward_stop = asyncio.Event()
            redis_forward_status = RedisForwarderStatus()
            channel_mappings = {
                mapping.source: mapping.target
                for mapping in settings.websocket_channel_mappings
                if mapping.source and mapping.target
            }
            prefix = settings.websocket_channel_prefix or ""
            channel_patterns: set[str] = set()
            for channel in settings.websocket_channels:
                if not channel:
                    continue
                if "*" in channel:
                    channel_patterns.add(channel)
                    continue
                trimmed = (
                    channel[len(prefix) :]
                    if prefix and channel.startswith(prefix)
                    else channel
                )
                if _is_dynamic_topic_prefix(trimmed):
                    channel_patterns.add(channel)
                    channel_patterns.add(f"{channel}.*")
                    continue
                parsed = parse_market_topic(trimmed)
                base_topic = parsed.base if parsed is not None else trimmed
                if base_topic in MARKET_SYMBOL_TOPICS:
                    channel_patterns.add(channel)
                    channel_patterns.add(f"{channel}-*")
                else:
                    channel_patterns.add(channel)
            patterns = tuple(sorted(channel_patterns))
            app.state.strategy_market_data_snapshot = None
            app.state.redis_forwarder_status = redis_forward_status

            async def _handle_forwarded_event(
                topic: str, payload: Any
            ) -> bool | None:
                if not isinstance(topic, str):
                    return
                if topic in {
                    "screener.runtime.summary",
                    "screener.runtime.event",
                    "screener.preview.event",
                }:
                    from src.server.license import screeners_admin_preview_allowed

                    if not screeners_admin_preview_allowed(app):
                        return False
                parsed = parse_market_topic(topic)
                if parsed is not None and parsed.base == "strategy.market_data":
                    app.state.strategy_market_data_snapshot = copy.deepcopy(payload)
                if (
                    topic == "strategy_spec.runtime"
                    and isinstance(payload, Mapping)
                    and isinstance(payload.get("runtimeLogGroups"), Mapping)
                    and app.state.websocket_hub.has_subscribers(
                        strategy_spec_subscription_status_topic
                    )
                ):
                    deployment_id = (
                        payload.get("deploymentId")
                        or payload.get("deployment_id")
                    )
                    await _broadcast_strategy_spec_subscription_status(
                        {
                            "deploymentId": deployment_id,
                            "runtimeLogGroups": payload.get("runtimeLogGroups"),
                            "deployment": payload.get("deployment"),
                            "publishedAt": datetime.now(timezone.utc).isoformat(),
                            "source": "strategy_spec.runtime",
                        },
                        force=False,
                    )
                if topic == "strategy_spec.runtime" and isinstance(payload, Mapping):
                    deployment_id = payload.get("deploymentId") or payload.get("deployment_id")
                    try:
                        normalized_deployment_id = int(deployment_id)
                    except (TypeError, ValueError):
                        normalized_deployment_id = 0
                    if normalized_deployment_id > 0:
                        await app.state.websocket_hub.broadcast(
                            f"strategy_spec.runtime.deployment.{normalized_deployment_id}",
                            payload,
                        )
                await _persist_forwarded_notification(app, topic, payload)

            redis_forward_task = asyncio.create_task(
                forward_redis_events(
                    resources.redis_manager,
                    app.state.websocket_hub,
                    patterns,
                    stop_event=redis_forward_stop,
                    channel_prefix=settings.websocket_channel_prefix,
                    channel_mappings=channel_mappings or None,
                    event_store=resources.ai_model_ops_event_store,
                    event_hook=_handle_forwarded_event,
                    status=redis_forward_status,
                )
            )

            async def _strategy_push_worker() -> None:
                interval = max(float(getattr(settings, "service_status_refresh_interval", 30.0)), 5.0)
                hub = getattr(app.state, "websocket_hub", None)
                client = getattr(app.state, "strategy_client", None)
                if hub is None or client is None:
                    return
                last_strategy_status_signatures: dict[str, str] = {}

                def _strip_strategy_status_volatility(value: Any) -> Any:
                    if isinstance(value, Mapping):
                        volatile_keys = {
                            "updated_at",
                            "updatedAt",
                            "refreshed_at",
                            "refreshedAt",
                            "last_heartbeat_at",
                            "lastHeartbeatAt",
                            "timestamp",
                        }
                        return {
                            key: _strip_strategy_status_volatility(item)
                            for key, item in value.items()
                            if key not in volatile_keys
                        }
                    if isinstance(value, list):
                        return [_strip_strategy_status_volatility(item) for item in value]
                    if isinstance(value, tuple):
                        return [_strip_strategy_status_volatility(item) for item in value]
                    return value

                def _strategy_status_signature(payload: Mapping[str, Any]) -> str:
                    try:
                        return json.dumps(
                            _strip_strategy_status_volatility(payload),
                            sort_keys=True,
                            separators=(",", ":"),
                            default=str,
                        )
                    except Exception:
                        return repr(_strip_strategy_status_volatility(payload))

                def _strategy_status_key(payload: Mapping[str, Any]) -> str:
                    candidate = (
                        payload.get("id")
                        or payload.get("strategy_id")
                        or payload.get("strategyId")
                        or payload.get("name")
                    )
                    return str(candidate) if candidate is not None else repr(payload)

                try:
                    try:
                        await asyncio.wait_for(strategy_push_stop.wait(), timeout=60.0)
                        return
                    except asyncio.TimeoutError:
                        pass
                    while True:
                        try:
                            listing = await client.list_strategies()
                        except Exception:
                            pass
                        else:
                            records = []
                            if hasattr(listing, "strategies"):
                                records = getattr(listing, "strategies", []) or []
                            elif isinstance(listing, dict):
                                records = listing.get("strategies") or []
                            payloads: list[dict[str, object]] = []
                            for rec in records:
                                if hasattr(rec, "model_dump"):
                                    d = rec.model_dump()
                                elif hasattr(rec, "dict"):
                                    d = rec.dict()
                                elif isinstance(rec, dict):
                                    d = rec
                                else:
                                    d = {}
                                payloads.append(d)
                            try:
                                snapshot = getattr(app.state, "strategy_market_data_snapshot", None)
                                items: list[Mapping[str, Any]] = []
                                if isinstance(snapshot, Mapping):
                                    raw_items = snapshot.get("subscriptions") or snapshot.get("items") or []
                                    if isinstance(raw_items, list):
                                        items = [it for it in raw_items if isinstance(it, Mapping)]
                                if items:
                                    for p in payloads:
                                        symbol = p.get("symbol")
                                        if not symbol:
                                            continue
                                        sym = str(symbol)
                                        for si in items:
                                            s = si.get("symbol") or si.get("id")
                                            if s and str(s) == sym:
                                                refreshed = si.get("updatedAt") or si.get("updated_at")
                                                timeframe = si.get("timeframe") or si.get("interval")
                                                p["subscription_status"] = [{
                                                    "symbol": sym,
                                                    "interval": timeframe if isinstance(timeframe, str) else None,
                                                    "subscribed_at": si.get("startedAt") or si.get("subscribed_at") or si.get("subscribedAt"),
                                                    "refreshed_at": refreshed,
                                                }]
                                                break
                            except Exception:
                                pass
                            for p in payloads:
                                try:
                                    key = _strategy_status_key(p)
                                    signature = _strategy_status_signature(p)
                                    if last_strategy_status_signatures.get(key) == signature:
                                        continue
                                    await hub.broadcast("strategy.status", p)
                                    last_strategy_status_signatures[key] = signature
                                except Exception:
                                    continue
                        try:
                            await asyncio.wait_for(strategy_push_stop.wait(), timeout=interval)
                        except asyncio.TimeoutError:
                            continue
                        break
                except asyncio.CancelledError:
                    raise

            strategy_push_stop = asyncio.Event()
            strategy_push_task = asyncio.create_task(_strategy_push_worker())

        if (
            resources.redis_manager is not None
            and getattr(app.state, "orders_client", None) is not None
            and getattr(app.state, "websocket_hub", None) is not None
        ):
            orders_snapshot_broadcaster = OrdersSnapshotBroadcaster(
                resources.redis_manager,
                app.state.websocket_hub,
                app.state.orders_client,
            )
            await orders_snapshot_broadcaster.start()
            app.state.orders_snapshot_broadcaster = orders_snapshot_broadcaster

        if pending_discovery_task is None and resolve_required_fn is not None:
            pending_discovery_task = asyncio.create_task(resolve_required_fn())

        if pending_discovery_task is not None:
            async def _consume_pending_discovery(
                task: asyncio.Task[dict[str, ServiceInstance | None]],
            ) -> None:
                nonlocal pending_discovery_task, discovered_services, settings
                try:
                    pending_results = await task
                except Exception as exc:  # pragma: no cover - defensive logging
                    LOGGER.exception(
                        "Deferred service discovery bootstrap failed: %s", exc
                    )
                    discovery_snapshot.setdefault("errors", {})["__bootstrap__"] = str(exc)
                else:
                    if pending_results:
                        discovered_services.update(pending_results)
                        resources.discovered_services = dict(discovered_services)
                    discovery_snapshot["timestamp"] = datetime.now(timezone.utc).isoformat()
                finally:
                    pending_discovery_task = None
                    discovery_snapshot.pop("pending", None)
                if discovered_services:
                    settings = _merge_settings_with_discovery(settings, discovered_services)
                    app.state.settings = settings
                    _configure_websocket_topics()
                    _configure_auth_state()

            if pending_discovery_task.done():
                await _consume_pending_discovery(pending_discovery_task)
            else:
                asyncio.create_task(_consume_pending_discovery(pending_discovery_task))

        if discovered_services:
            settings = _merge_settings_with_discovery(settings, discovered_services)
            app.state.settings = settings
            _configure_websocket_topics()
            _configure_auth_state()

        if deferred_managed_refresh:
            try:
                merged_bootstrap_async, bootstrap_discovered = await _resolve_discovered_managed_services(
                    settings=settings,
                    service_discovery=service_discovery,
                    discovery_snapshot=discovery_snapshot,
                    registry=service_registry,
                )
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.exception("Deferred managed-service refresh failed: %s", exc)
            else:
                if bootstrap_discovered:
                    discovered_services.update(bootstrap_discovered)
                    resources.discovered_services = dict(discovered_services)
                if merged_bootstrap_async != settings.managed_services:
                    settings = replace(settings, managed_services=merged_bootstrap_async)
                    app.state.settings = settings
                    _configure_websocket_topics()
                    _configure_auth_state()
                if merged_bootstrap_async:
                    service_registry.register_from_config(merged_bootstrap_async)
            finally:
                deferred_managed_refresh = False

        resources.service_discovery_snapshot = discovery_snapshot
        app.state.service_discovery_snapshot = discovery_snapshot
        await _start_service_client_bootstrap()
        _ensure_runtime_dependencies()

        async def _warm_strategy_spec_proxy_cache() -> None:
            try:
                await asyncio.sleep(2.0)
                from src.server.routes.strategy_spec import warm_strategy_spec_package_proxy_cache

                await warm_strategy_spec_package_proxy_cache(app)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.debug("Failed to warm Strategy Spec proxy cache", exc_info=True)

        strategy_spec_proxy_warm_task = asyncio.create_task(
            _warm_strategy_spec_proxy_cache(),
            name="strategy-spec-proxy-cache-warm",
        )

        async def _warm_strategy_list_cache() -> None:
            try:
                await asyncio.sleep(2.0)
                from src.server.routes.strategy import warm_strategy_list_cache

                await warm_strategy_list_cache(app)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.debug("Failed to warm strategy list cache", exc_info=True)

        strategy_list_warm_task = asyncio.create_task(
            _warm_strategy_list_cache(),
            name="strategy-list-cache-warm",
        )

        if resources.redis_manager is not None:
            predictive_repo = resources.predictive_model_repository
            if predictive_repo is None:
                predictive_repo = PredictiveModelRepository()
                resources.predictive_model_repository = predictive_repo
            predictive_defaults = FusionConfig()
            predictive_pubsub = PubSubChannel(resources.redis_manager)
            prefix = settings.websocket_channel_prefix or ""

            def _resolve_predictive_channel(channel: str) -> str:
                base = channel.strip()
                if not prefix:
                    return base
                if base.startswith(prefix):
                    return base
                return f"{prefix}{base}"

            async def _start_predictive_listener(
                channel: str,
                label: str,
                handler: Callable[[Mapping[str, object]], None],
            ) -> None:
                try:
                    listener = await predictive_pubsub.listen(channel)
                except Exception:  # pragma: no cover - defensive guard
                    LOGGER.exception(
                        "Failed to subscribe to predictive %s channel %s", label, channel
                    )
                    return
                predictive_listeners.append(listener)

                async def _consume() -> None:
                    try:
                        async for message in listener:
                            if isinstance(message, Mapping):
                                handler(message)
                    except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                        raise
                    except Exception:  # pragma: no cover - defensive guard
                        LOGGER.exception(
                            "Predictive %s listener for channel %s failed", label, channel
                        )
                    finally:
                        close = getattr(listener, "aclose", None)
                        if callable(close):
                            with suppress(Exception):
                                await close()

                predictive_listener_tasks.append(
                    asyncio.create_task(
                        _consume(),
                        name=f"predictive-{label}-listener",
                    )
                )

            def _handle_predictive_result(payload: Mapping[str, object]) -> None:
                state = _predictive_build_state(payload, predictive_defaults)
                if state is None:
                    return
                predictive_repo.upsert(state)

            def _handle_predictive_activation(payload: Mapping[str, object]) -> None:
                version = payload.get("model_version") or payload.get("version")
                if not isinstance(version, str) or not version:
                    return
                existing = predictive_repo.get(version)
                if existing is None:
                    predictive_repo.upsert(
                        PredictiveModelState(
                            version=version,
                            posterior_mean=0.0,
                            posterior_std=1.0,
                            policy_score=0.0,
                            fusion_config=FusionConfig(),
                            metrics={},
                        )
                    )
                try:
                    predictive_repo.activate(version)
                except KeyError:
                    return

            await _start_predictive_listener(
                _resolve_predictive_channel("ai_model_ops.result"),
                "result",
                _handle_predictive_result,
            )
            for activation_channel in ("ai_model_ops.model.activated", "model.activated"):
                await _start_predictive_listener(
                    _resolve_predictive_channel(activation_channel),
                    "activation",
                    _handle_predictive_activation,
                )

        # Start analytics telemetry
        asyncio.create_task(track_server_start())
        service_status_cache_stop.clear()
        orders_registry_monitor_stop.clear()
        service_status_cache_task = asyncio.create_task(
            _service_status_cache_worker(),
            name="service-status-cache-refresh",
        )
        orders_registry_monitor_task = asyncio.create_task(
            _orders_registry_monitor(),
            name="orders-registry-monitor",
        )

        try:
            yield
        except asyncio.CancelledError:
            LOGGER.info("API service lifespan cancelled; shutting down")
        finally:
            service_status_cache_stop.set()
            if service_status_cache_task is not None:
                service_status_cache_task.cancel()
                with suppress(asyncio.CancelledError):
                    await service_status_cache_task
                service_status_cache_task = None
            orders_registry_monitor_stop.set()
            if orders_registry_monitor_task is not None:
                orders_registry_monitor_task.cancel()
                with suppress(asyncio.CancelledError):
                    await orders_registry_monitor_task
                orders_registry_monitor_task = None
            if redis_ready_task is not None:
                redis_ready_task.cancel()
                with suppress(asyncio.CancelledError):
                    await redis_ready_task
            if queue_metrics_task is not None:
                queue_metrics_stop.set()
                queue_metrics_task.cancel()
                with suppress(asyncio.CancelledError):
                    await queue_metrics_task
            license_monitor_stop.set()
            if license_monitor_task is not None:
                license_monitor_task.cancel()
                with suppress(asyncio.CancelledError):
                    await license_monitor_task
            if strategy_spec_proxy_warm_task is not None:
                strategy_spec_proxy_warm_task.cancel()
                with suppress(asyncio.CancelledError):
                    await strategy_spec_proxy_warm_task
            if strategy_list_warm_task is not None:
                strategy_list_warm_task.cancel()
                with suppress(asyncio.CancelledError):
                    await strategy_list_warm_task
            if strategy_spec_subscription_status_listener is not None:
                hub.remove_subscription_listener(strategy_spec_subscription_status_listener)
            await _stop_strategy_spec_subscription_status_worker()
            if database_engine is not None:
                dispose = getattr(database_engine, "dispose", None)
                if callable(dispose):
                    await dispose()
            await stop_discovered_service_clients(
                getattr(app.state, "service_client_bootstrap_task", None),
                getattr(app.state, "service_client_bootstrap", None),
            )
            current_account_client = getattr(app.state, "account_client", None)
            if current_account_client is not None:
                await current_account_client.aclose()
            current_orders_client = getattr(app.state, "orders_client", None)
            if current_orders_client is not None:
                await current_orders_client.aclose()
            current_market_client = getattr(app.state, "market_data_client", None)
            if current_market_client is not None:
                await current_market_client.aclose()
            current_risk_client = getattr(app.state, "risk_client", None)
            if current_risk_client is not None:
                await current_risk_client.aclose()
            current_simulation_client = getattr(app.state, "simulation_client", None)
            if current_simulation_client is not None:
                await current_simulation_client.aclose()
            current_strategy_client = getattr(app.state, "strategy_client", None)
            if current_strategy_client is not None:
                await current_strategy_client.aclose()
            current_ai_model_ops_client = getattr(
                app.state, "ai_model_ops_client", None
            )
            if current_ai_model_ops_client is not None:
                await current_ai_model_ops_client.aclose()
            current_news_service_client = getattr(
                app.state, "news_service_client", None
            )
            if current_news_service_client is not None:
                await current_news_service_client.aclose()
            for queue in app.state.queues.values():
                await queue.requeue_inflight()
            snapshot_broadcaster = getattr(
                app.state, "orders_snapshot_broadcaster", orders_snapshot_broadcaster
            )
            if snapshot_broadcaster is not None:
                with suppress(Exception):
                    await snapshot_broadcaster.stop()
                app.state.orders_snapshot_broadcaster = None
            if redis_forward_stop is not None:
                redis_forward_stop.set()
            if redis_forward_task is not None:
                redis_forward_task.cancel()
                with suppress(asyncio.CancelledError):
                    await redis_forward_task
            if predictive_listener_tasks:
                for task in predictive_listener_tasks:
                    task.cancel()
                for task in predictive_listener_tasks:
                    with suppress(asyncio.CancelledError):
                        await task
            if predictive_listeners:
                for listener in predictive_listeners:
                    close = getattr(listener, "aclose", None)
                    if callable(close):
                        with suppress(Exception):
                            await close()
            if strategy_push_stop is not None:
                strategy_push_stop.set()
            if strategy_push_task is not None:
                strategy_push_task.cancel()
                with suppress(asyncio.CancelledError):
                    await strategy_push_task
            if screener_notification_bridge is not None:
                await screener_notification_bridge.close()
                app.state.screener_notification_bridge = None
            if notification_settings_repository is not None:
                await notification_settings_manager.configure_repository(None)
                app.state.notification_settings_repository = None
                notification_settings_repository = None
            if cloud_runtime_config_repository is not None:
                app.state.cloud_runtime_config_repository = None
                cloud_runtime_config_repository = None
            app.state.indicator_library_service = None
            if resources.redis_manager is not None:
                await resources.redis_manager.close()
            dispatcher = getattr(app.state, "notification_dispatcher", None)
            if dispatcher is not None:
                await dispatcher.aclose()
            if audit_reporter is not None:
                await audit_reporter.aclose()
            app.state.audit_reporter = None
            audit_signal_monitor = getattr(app.state, "audit_signal_monitor", None)
            if audit_signal_monitor is not None:
                with suppress(Exception):
                    await audit_signal_monitor.close()
            app.state.audit_signal_monitor = None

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
    app.state.license_manager = LocalLicenseManager.default()
    app.state.started_at = datetime.now(timezone.utc)
    app.state.license_boot_id = f"boot_{uuid4().hex[:12]}"
    app.state.resources = resources
    app.state.service_discovery_snapshot = discovery_snapshot
    app.state.metrics = metrics
    app.state.predictive_model_repository = resources.predictive_model_repository
    app.state.predictive_inference_engine = resources.predictive_inference_engine

    hub = resources.websocket_hub or WebSocketHub()

    def _configure_websocket_topics() -> None:
        allowed_topics: set[str] = set()
        prefix = settings.websocket_channel_prefix or ""
        for channel in settings.websocket_channels:
            if not channel:
                continue
            allowed_topics.add(channel)
            if prefix and channel.startswith(prefix):
                candidate = channel[len(prefix) :]
                if candidate:
                    allowed_topics.add(candidate)
        for mapping in settings.websocket_channel_mappings:
            if mapping.target:
                allowed_topics.add(mapping.target)
        allowed_topics.add("notifications")
        allowed_topics.add("auth.current")
        allowed_topics.add("license.snapshot")
        allowed_topics.add("license.recovery")
        allowed_topics.add("system.info")
        allowed_topics.update(
            {
                "broker.adapter.switch.started",
                "broker.adapter.switch.validating",
                "broker.adapter.switch.blocked",
                "broker.adapter.switch.restarting",
                "broker.adapter.switch.verifying",
                "broker.adapter.switch.rolling_back",
                "broker.adapter.switch.completed",
                "broker.adapter.switch.failed",
                "broker.adapter.changed",
                "broker.profile.operation",
            }
        )
        hub.set_allowed_topics(allowed_topics or None)

    def _configure_auth_state() -> None:
        app.state.auth_optional = bool(settings.allow_anonymous_access)
        app.state.anonymous_username = settings.anonymous_username
        app.state.anonymous_roles = tuple(settings.anonymous_roles)

    _configure_websocket_topics()
    _configure_auth_state()
    app.state.websocket_hub = hub
    resources.websocket_hub = hub
    app.state.audit_signal_monitor = AuditSignalMonitor(app, hub)
    app.state.broker_switch_orchestrator = None
    if resources.redis_manager is not None:
        async def _publish_broker_switch(event: str, payload: Mapping[str, Any]) -> None:
            await hub.broadcast(event, dict(payload))
            if audit_reporter is not None:
                audit_reporter.emit_nowait(
                    event_id=(
                        f"{payload.get('operation_id')}:{payload.get('transition_sequence')}"
                    ),
                    event_name=event,
                    stage=str(payload.get("status") or "broker-switch"),
                    level=(
                        "error"
                        if payload.get("status") == "failed_manual_intervention"
                        else "warning"
                        if payload.get("status") in {"blocked", "failed_rolled_back"}
                        else "info"
                    ),
                    correlation_id=str(payload.get("correlation_id") or "") or None,
                    params={
                        "operation_id": payload.get("operation_id"),
                        "previous_adapter_id": payload.get("previous_adapter_id"),
                        "target_adapter_id": payload.get("target_adapter_id"),
                        "status": payload.get("status"),
                        "transition_sequence": payload.get("transition_sequence"),
                        "blocker_codes": [
                            item.get("code")
                            for item in payload.get("blockers") or []
                            if isinstance(item, Mapping)
                        ],
                    },
                )

        broker_runner_url = str(
            os.environ.get("BROKER_RUNNER_SERVICE_URL")
            or "http://broker-runner-service:8115"
        )
        service_urls = {
            "account": settings.account_service_url or "http://account-service:8100",
            "orders": settings.orders_service_url or "http://orders-service:8101",
            "market-data": settings.market_data_service_url or "http://market-data-service:8102",
            "risk": settings.risk_service_url or "http://risk-service:8103",
            "strategy": settings.strategy_service_url or "http://strategy-service:8104",
            "strategy-spec": settings.strategy_spec_service_url or "http://strategy-spec-service:8114",
        }
        app.state.broker_switch_orchestrator = BrokerAdapterSwitchOrchestrator(
            store=BrokerSwitchStore(resources.redis_manager),
            control=HttpBrokerSwitchControl(
                broker_runner_url=broker_runner_url,
                watchdog_url=settings.service_watchdog_url
                or "http://service-watchdog:8110",
                service_urls=service_urls,
                timeout=max(
                    settings.orders_request_timeout,
                    settings.account_request_timeout,
                    settings.strategy_spec_request_timeout,
                ),
            ),
            publish=_publish_broker_switch,
            metrics=metrics,
        )

    app.state.notification_settings = notification_settings_manager
    notification_dispatcher = resources.notification_dispatcher or NotificationDispatcher(
        notification_settings_manager,
    )
    app.state.notification_dispatcher = notification_dispatcher

    notifications = resources.notification_manager or NotificationManager(
        dispatcher=notification_dispatcher,
        redis_manager=resources.redis_manager,
    )
    app.state.notifications = notifications
    app.state.ai_model_ops_event_store = resources.ai_model_ops_event_store
    app.state.notification_repository = None
    app.state.notification_settings_repository = None
    app.state.cloud_runtime_config_repository = None
    app.state.indicator_library_service = None

    service_registry = resources.service_registry or ServiceRegistry()
    if settings.managed_services:
        service_registry.register_from_config(settings.managed_services)
    app.state.service_registry = service_registry
    resources.service_registry = service_registry

    service_health_checker = resources.service_health_checker or ServiceHealthChecker(
        service_registry,
        timeout=settings.service_health_timeout,
    )
    app.state.service_health_checker = service_health_checker

    service_status_refresh_interval = max(1.0, settings.service_status_refresh_interval)
    app.state.service_status_refresh_interval = service_status_refresh_interval

    service_status_cache: dict[str, object] = {
        "services": [],
        "updated_at": None,
        "next_refresh_at": None,
        "status": "cold",
        "error": None,
        "refresh_interval": service_status_refresh_interval,
    }
    service_status_cache_lock = asyncio.Lock()
    service_status_cache_stop = asyncio.Event()
    service_status_cache_task: asyncio.Task | None = None
    orders_registry_monitor_stop = asyncio.Event()
    orders_registry_monitor_task: asyncio.Task | None = None

    app.state.service_status_cache = service_status_cache
    app.state.service_status_cache_lock = service_status_cache_lock

    async def _resolve_orders_registry_url() -> str | None:
        discovery = resources.service_discovery
        if discovery is not None and settings.service_discovery_enabled:
            try:
                instance = await discovery.get_service("orders")
            except Exception:
                return None
            if instance is not None:
                resolved = build_service_url(instance)
                normalized = normalize_service_url(resolved) or resolved
                if isinstance(normalized, str) and normalized.strip():
                    return normalized.strip().rstrip("/")
        return None

    async def _refresh_orders_client(
        *,
        resolved_url: str | None,
        current_client: OrderServiceClient | None,
    ) -> bool:
        if not resolved_url:
            return False

        if current_client is None:
            current_client = OrderServiceClient(
                "",
                timeout=settings.orders_request_timeout,
            )
        current_client.set_base_url_resolver(_resolve_orders_registry_url)
        resources.orders_client = current_client
        app.state.orders_client = current_client
        app.state.orders_client_timeout = getattr(
            current_client,
            "_timeout",
            settings.orders_request_timeout,
        )
        return True

    async def _refresh_service_status_cache() -> bool:
        nonlocal settings, discovered_services, resolve_required_fn

        async with service_status_cache_lock:
            if service_status_cache.get("status") == "refreshing":
                return False
            service_status_cache["status"] = "refreshing"
            service_status_cache["error"] = None

        if resolve_required_fn is not None:
            try:
                required_discovered = await resolve_required_fn()
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to resolve required services during refresh: %s", exc
                )
            else:
                discovered_services.update(required_discovered)
                resources.discovered_services = dict(discovered_services)
                discovery_snapshot["timestamp"] = datetime.now(timezone.utc).isoformat()

        try:
            merged_dynamic, dynamic_discovered = await _resolve_discovered_managed_services(
                settings=settings,
                service_discovery=service_discovery,
                discovery_snapshot=discovery_snapshot,
                registry=service_registry,
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to resolve managed services during refresh: %s", exc)
            now = datetime.now(timezone.utc)
            next_refresh_at = now + timedelta(seconds=service_status_refresh_interval)
            async with service_status_cache_lock:
                service_status_cache["updated_at"] = now
                service_status_cache["next_refresh_at"] = next_refresh_at
                service_status_cache["status"] = "error"
                service_status_cache["error"] = str(exc)
                service_status_cache["refresh_interval"] = service_status_refresh_interval
            return False
        settings_changed = False
        if dynamic_discovered:
            discovered_services.update(dynamic_discovered)
            resources.discovered_services = dict(discovered_services)
            resolved_snapshot: dict[str, object] = {}
            missing_snapshot: list[str] = []
            for name, instance in dynamic_discovered.items():
                if instance is None:
                    missing_snapshot.append(name)
                else:
                    resolved_snapshot[name] = _snapshot_instance(instance, name, settings)
            discovery_snapshot["resolved"] = resolved_snapshot
            discovery_snapshot["missing"] = missing_snapshot
            discovery_snapshot["errors"] = {}
            discovery_snapshot["timestamp"] = datetime.now(timezone.utc).isoformat()
        if merged_dynamic != settings.managed_services:
            settings = replace(settings, managed_services=merged_dynamic)
            settings_changed = True
        if merged_dynamic:
            service_registry.register_from_config(merged_dynamic)

        if discovered_services:
            merged_settings = _merge_settings_with_discovery(settings, discovered_services)
            if merged_settings != settings:
                settings = merged_settings
                settings_changed = True

        if settings_changed:
            app.state.settings = settings
            _configure_websocket_topics()
            _configure_auth_state()
            ensure_runtime = getattr(app.state, "ensure_runtime_dependencies", None)
            if callable(ensure_runtime):
                ensure_runtime()

        success = False
        error_message: str | None = None
        services_payload: list[dict[str, object]] = []

        try:
            results = await service_health_checker.check_all()
        except Exception as exc:  # pragma: no cover - network errors best-effort
            LOGGER.exception("Failed to refresh managed service cache: %s", exc)
            error_message = str(exc)
        else:
            services_payload = [status.to_dict() for status in results]
            success = True

        now = datetime.now(timezone.utc)
        next_refresh_at = now + timedelta(seconds=service_status_refresh_interval)
        cache_status = "ready" if success else "error"

        async with service_status_cache_lock:
            service_status_cache["services"] = services_payload
            service_status_cache["updated_at"] = now
            service_status_cache["next_refresh_at"] = next_refresh_at
            service_status_cache["status"] = cache_status
            service_status_cache["error"] = error_message
            service_status_cache["refresh_interval"] = service_status_refresh_interval

        cache_payload = {
            "status": cache_status,
            "last_updated": now.isoformat(),
            "next_refresh_in": max(
                0.0, (next_refresh_at - now).total_seconds()
            ),
            "refresh_interval": float(service_status_refresh_interval),
            "error": error_message,
        }
        event_payload = {
            "services": services_payload,
            "cache": cache_payload,
        }

        if hub is not None:
            await hub.broadcast("services.status", event_payload)

        return success

    app.state.refresh_service_status_cache = _refresh_service_status_cache

    async def _service_status_cache_worker() -> None:
        try:
            try:
                await asyncio.wait_for(service_status_cache_stop.wait(), timeout=5.0)
                return
            except asyncio.TimeoutError:
                pass
            while not service_status_cache_stop.is_set():
                await _refresh_service_status_cache()
                try:
                    await asyncio.wait_for(
                        service_status_cache_stop.wait(),
                        timeout=service_status_refresh_interval,
                    )
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
            raise

    async def _orders_registry_monitor() -> None:
        retry_delay = 3.0
        normal_delay = max(
            5.0, float(getattr(settings, "service_status_refresh_interval", 30.0))
        )
        while not orders_registry_monitor_stop.is_set():
            current_client = resources.orders_client or getattr(
                app.state, "orders_client", None
            )
            current_url = (
                current_client._base_url
                if isinstance(current_client, OrderServiceClient)
                else None
            )
            needs_refresh = not current_url
            resolved_url = None
            if needs_refresh or current_url is None:
                resolved_url = await _resolve_orders_registry_url()
            elif current_url:
                resolved_url = await _resolve_orders_registry_url()
                if resolved_url and resolved_url.rstrip("/") != current_url:
                    needs_refresh = True
            if needs_refresh:
                updated = await _refresh_orders_client(
                    resolved_url=resolved_url, current_client=current_client
                )
                delay = normal_delay if updated else retry_delay
            else:
                delay = normal_delay
            try:
                await asyncio.wait_for(
                    orders_registry_monitor_stop.wait(), timeout=delay
                )
            except asyncio.TimeoutError:
                continue

    service_controller = resources.service_controller or ServiceController(
        service_registry,
        restart_timeout=settings.service_restart_timeout,
    )
    app.state.service_controller = service_controller
    
    async def _publish_restart_notification(
        *,
        service_name: str,
        succeeded: bool,
        reason: str,
        error: str | None = None,
        source: str = "auto",
    ) -> None:
        manager = getattr(app.state, "notifications", None)
        if manager is None:
            return
        occurred_at = datetime.now(timezone.utc)
        localized_content = build_service_restart_content(
            service_name=service_name, succeeded=succeeded, occurred_at=occurred_at, reason=reason, error=error
        )
        try:
            notification = await manager.push(
                localized_content["zh"]["message"],
                level="warning" if not succeeded else "info",
                category="system",
                title="服务重启通知",
                metadata=attach_localized_content({
                    "service": service_name,
                    "status": "succeeded" if succeeded else "failed",
                    "reason": reason,
                    "error": error if not succeeded else None,
                    "source": source,
                    "timestamp": occurred_at.isoformat(),
                }, localized_content),
            )
            hub = getattr(app.state, "websocket_hub", None)
            if hub is not None:
                await hub.broadcast("notifications", notification.to_dict())
        except Exception:
            LOGGER.warning(
                "Failed to publish restart notification for service=%s",
                service_name,
                exc_info=True,
            )

    auto_restart_enabled_raw = os.getenv("STRATEGY_CLIENT_AUTO_RESTART_ENABLED", "0")
    strategy_client_auto_restart_enabled = auto_restart_enabled_raw.strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    try:
        strategy_client_auto_restart_min_failures = max(
            1, int(os.getenv("STRATEGY_CLIENT_AUTO_RESTART_MIN_FAILURES", "6"))
        )
    except (TypeError, ValueError):
        strategy_client_auto_restart_min_failures = 6
    try:
        strategy_client_auto_restart_min_unavailable_seconds = max(
            0.0,
            float(
                os.getenv(
                    "STRATEGY_CLIENT_AUTO_RESTART_MIN_UNAVAILABLE_SECONDS",
                    "180",
                )
            ),
        )
    except (TypeError, ValueError):
        strategy_client_auto_restart_min_unavailable_seconds = 180.0
    try:
        strategy_client_auto_restart_success_cooldown = max(
            5.0,
            float(
                os.getenv(
                    "STRATEGY_CLIENT_AUTO_RESTART_SUCCESS_COOLDOWN_SECONDS",
                    "300",
                )
            ),
        )
    except (TypeError, ValueError):
        strategy_client_auto_restart_success_cooldown = 300.0

    strategy_restart_state = getattr(app.state, "strategy_restart_state", None)
    if not isinstance(strategy_restart_state, dict):
        strategy_restart_state = {
            "next_attempt_after": 0.0,
            "failure_count": 0,
            "first_failure_at": 0.0,
            "in_flight": False,
        }
        app.state.strategy_restart_state = strategy_restart_state

    async def _handle_strategy_unavailable(
        method: str, path: str, exc: Exception
    ) -> None:
        if not strategy_client_auto_restart_enabled:
            return
        state = getattr(app.state, "strategy_restart_state", None)
        if not isinstance(state, dict):
            return
        now = time.monotonic()
        next_attempt_after = float(state.get("next_attempt_after", 0.0) or 0.0)
        if state.get("in_flight") or now < next_attempt_after:
            return
        failure_count = int(state.get("failure_count", 0) or 0) + 1
        state["failure_count"] = failure_count
        first_failure_at = float(state.get("first_failure_at", 0.0) or 0.0)
        if first_failure_at <= 0.0:
            first_failure_at = now
            state["first_failure_at"] = first_failure_at
        unavailable_seconds = max(0.0, now - first_failure_at)
        if (
            failure_count < strategy_client_auto_restart_min_failures
            or unavailable_seconds < strategy_client_auto_restart_min_unavailable_seconds
        ):
            gate_delay = min(
                30.0,
                max(
                    5.0,
                    strategy_client_auto_restart_min_unavailable_seconds
                    / max(1, strategy_client_auto_restart_min_failures),
                ),
            )
            state["next_attempt_after"] = now + gate_delay
            LOGGER.warning(
                "strategy.client.restart_deferred method=%s path=%s error=%s "
                "failures=%d/%d unavailable_for=%.1fs/%.1fs retry_in=%.1fs",
                method,
                path,
                type(exc).__name__,
                failure_count,
                strategy_client_auto_restart_min_failures,
                unavailable_seconds,
                strategy_client_auto_restart_min_unavailable_seconds,
                gate_delay,
            )
            return
        state["in_flight"] = True
        try:
            watchdog_url = str(getattr(settings, "service_watchdog_url", "") or "").strip()
            if not watchdog_url:
                raise RestartError("Service watchdog URL is not configured")
            if "://" not in watchdog_url:
                watchdog_url = f"http://{watchdog_url}"
            restart_reason = (
                f"strategy client unavailable: {type(exc).__name__}"
            )
            async with httpx.AsyncClient(
                timeout=max(1.0, float(settings.service_restart_timeout))
            ) as client:
                response = await client.post(
                    f"{watchdog_url.rstrip('/')}/watchdog/actions/services/{quote('strategy', safe='')}/restart",
                    json={
                        "reason": restart_reason,
                        "source": "api:auto-recovery",
                    },
                )
            if response.status_code >= 400:
                detail = response.text.strip() or f"status={response.status_code}"
                raise RestartError(f"Service watchdog restart failed: {detail}")
            state["failure_count"] = 0
            state["first_failure_at"] = 0.0
            state["next_attempt_after"] = (
                now + strategy_client_auto_restart_success_cooldown
            )
            await _publish_restart_notification(
                service_name="strategy",
                succeeded=True,
                reason=restart_reason,
                source="api:auto-recovery",
            )
            LOGGER.warning(
                "strategy.client.restart_triggered method=%s path=%s error=%s",
                method,
                path,
                type(exc).__name__,
            )
        except RestartError as restart_exc:
            backoff_delay = min(300.0, 5.0 * (2 ** max(0, failure_count - 1)))
            state["next_attempt_after"] = now + backoff_delay
            restart_reason = (
                f"strategy client unavailable: {type(exc).__name__}"
            )
            await _publish_restart_notification(
                service_name="strategy",
                succeeded=False,
                reason=restart_reason,
                error=str(restart_exc),
                source="api:auto-recovery",
            )
            try:
                LOGGER.warning(
                    "strategy.client.restart_failed method=%s path=%s error=%s "
                    "retry_in=%.1fs attempts=%d reason=%s",
                    method,
                    path,
                    type(exc).__name__,
                    backoff_delay,
                    failure_count,
                    str(restart_exc),
                )
            except Exception:
                pass
        except Exception:
            backoff_delay = min(300.0, 5.0 * (2 ** max(0, failure_count - 1)))
            state["next_attempt_after"] = now + backoff_delay
            restart_reason = (
                f"strategy client unavailable: {type(exc).__name__}"
            )
            await _publish_restart_notification(
                service_name="strategy",
                succeeded=False,
                reason=restart_reason,
                error=str(exc),
                source="api:auto-recovery",
            )
            LOGGER.warning(
                "strategy.client.restart_failed method=%s path=%s error=%s "
                "retry_in=%.1fs attempts=%d",
                method,
                path,
                type(exc).__name__,
                backoff_delay,
                failure_count,
                exc_info=True,
            )
        finally:
            state["in_flight"] = False

    app.state.strategy_client_unavailable_handler = _handle_strategy_unavailable

    service_discovery: ServiceDiscovery | None = resources.service_discovery
    if (
        service_discovery is None
        and resources.redis_manager is not None
        and settings.service_discovery_enabled
    ):
        service_discovery = RedisServiceDiscovery(
            resources.redis_manager,
            registry_key=settings.service_discovery_registry_key,
        )
        resources.service_discovery = service_discovery
    app.state.service_discovery = service_discovery
    if service_discovery is not None and settings.service_discovery_enabled:
        discovery_snapshot["enabled"] = True
        resources.service_discovery_snapshot = discovery_snapshot
        app.state.service_discovery_snapshot = discovery_snapshot

    catalog = resources.market_data_catalog or MarketDataCatalog(
        settings.market_data_path
    )
    app.state.market_data_catalog = catalog
    app.state.market_data_preferred_symbol = settings.market_data_preferred_symbol
    resources.market_data_catalog = catalog

    async def _warm_market_catalog() -> None:
        try:
            await catalog.refresh_catalog()
        except Exception:
            LOGGER.warning("Failed to preload market data catalog", exc_info=True)

    app.add_event_handler("startup", _warm_market_catalog)

    # Product backfill execution is intentionally disabled.  The maintenance
    # script remains in the source repository but is not exposed by the API or
    # started as a runtime worker.
    app.state.backfill_manager = None
    resources.backfill_manager = None
    resources.backfill_worker = None
    app.state.backfill_publisher = None

    from .routes import account as account_routes

    def _base_url_resolver(
        resolver: ServiceConfigResolver,
    ) -> Callable[[], Awaitable[str | None]]:
        async def _resolve() -> str | None:
            config = await resolver.resolve()
            return config.base_url

        return _resolve

    async def _bind_discovered_server_clients(
        discovery: ServiceDiscovery | None,
        clients: Mapping[str, Any],
        resolvers: Mapping[str, ServiceConfigResolver],
    ) -> None:
        if discovery is not None:
            resources.service_discovery = discovery
            app.state.service_discovery = discovery
        for state_attr, client in clients.items():
            setattr(resources, state_attr, client)
            setattr(app.state, state_attr, client)

        market_client = clients.get("market_data_client")
        if market_client is not None:
            subscription_coordinator = resources.market_subscription_coordinator
            if subscription_coordinator is None:
                subscription_coordinator = MarketSubscriptionCoordinator(market_client)
                resources.market_subscription_coordinator = subscription_coordinator
                app.state.market_subscription_coordinator = subscription_coordinator
                hub.add_disconnect_listener(subscription_coordinator.release_client)
            stream_manager = resources.market_stream_manager
            redis_forwarding_available = resources.redis_manager is not None
            poll_enabled = settings.enable_market_data_polling
            should_start_polling = bool(poll_enabled) or not redis_forwarding_available
            if (
                should_start_polling
                and stream_manager is None
                and subscription_coordinator is not None
            ):
                stream_manager = MarketSubscriptionStreamManager(
                    hub,
                    subscription_coordinator,
                    market_client,
                    poll_interval=settings.market_data_poll_interval,
                    min_poll_interval=settings.market_data_poll_interval_min,
                    max_poll_interval=settings.market_data_poll_interval_max,
                    throttle_backoff=settings.market_data_poll_backoff,
                    throttle_recovery=settings.market_data_poll_recovery,
                )
                resources.market_stream_manager = stream_manager
                app.state.market_stream_manager = stream_manager
                hub.add_disconnect_listener(stream_manager.release_client)

        _ensure_runtime_dependencies()

        strategy_client = clients.get("strategy_client")
        if strategy_client is not None and hasattr(strategy_client, "set_unavailable_handler"):
            strategy_client.set_unavailable_handler(
                getattr(app.state, "strategy_client_unavailable_handler", None)
            )

        for state_attr, resolver in resolvers.items():
            setattr(app.state, f"{state_attr}_resolver", resolver)

    def _build_server_client_specs() -> list[DiscoveredServiceClientSpec]:
        def _account_client(resolver: ServiceConfigResolver) -> AccountServiceClient:
            return AccountServiceClient(
                "",
                timeout=settings.account_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        def _orders_client(resolver: ServiceConfigResolver) -> OrderServiceClient:
            client = OrderServiceClient(
                "",
                timeout=settings.orders_request_timeout,
            )
            client.set_base_url_resolver(_base_url_resolver(resolver))
            return client

        def _market_data_client(
            resolver: ServiceConfigResolver,
        ) -> MarketDataServiceClient:
            return MarketDataServiceClient(
                "",
                timeout=settings.market_data_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        def _risk_client(resolver: ServiceConfigResolver) -> RiskServiceClient:
            return RiskServiceClient(
                "",
                timeout=settings.risk_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        def _simulation_client(
            resolver: ServiceConfigResolver,
        ) -> SimulationServiceClient:
            return SimulationServiceClient(
                "",
                timeout=settings.simulation_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        def _strategy_client(resolver: ServiceConfigResolver) -> StrategyServiceClient:
            return StrategyServiceClient(
                "",
                timeout=settings.strategy_request_timeout,
                long_request_timeout=settings.strategy_long_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
                unavailable_handler=getattr(
                    app.state, "strategy_client_unavailable_handler", None
                ),
            )

        def _ai_model_ops_client(
            resolver: ServiceConfigResolver,
        ) -> ModelOpsServiceClient:
            return ModelOpsServiceClient(
                "",
                timeout=settings.ai_model_ops_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        def _news_service_client(
            resolver: ServiceConfigResolver,
        ) -> NewsServiceClient:
            return NewsServiceClient(
                "",
                timeout=settings.news_service_request_timeout,
                base_url_resolver=_base_url_resolver(resolver),
            )

        specs = [
            DiscoveredServiceClientSpec("account", "account_client", _account_client),
            DiscoveredServiceClientSpec("orders", "orders_client", _orders_client),
            DiscoveredServiceClientSpec(
                "market-data", "market_data_client", _market_data_client
            ),
            DiscoveredServiceClientSpec("risk", "risk_client", _risk_client),
            DiscoveredServiceClientSpec("strategy", "strategy_client", _strategy_client),
            DiscoveredServiceClientSpec(
                "ai-model-ops", "ai_model_ops_client", _ai_model_ops_client
            ),
            DiscoveredServiceClientSpec(
                "news-service", "news_service_client", _news_service_client
            ),
        ]
        license_manager = getattr(app.state, "license_manager", LocalLicenseManager.default())
        licensed_services = {
            str(item).strip()
            for item in license_manager.snapshot().get("allowed_services") or []
        }
        if "simulation" in licensed_services:
            specs.append(
                DiscoveredServiceClientSpec(
                    "simulation", "simulation_client", _simulation_client
                )
            )
        return specs

    async def _start_service_client_bootstrap() -> None:
        bootstrap = DiscoveredServiceClientBootstrap(
            redis_manager=resources.redis_manager,
            app_state=app.state,
            registry_key=settings.service_discovery_registry_key,
            enabled=settings.service_discovery_enabled,
            discovery=resources.service_discovery,
            specs=_build_server_client_specs(),
            retry_interval=5.0,
            on_update=_bind_discovered_server_clients,
            logger=LOGGER,
        )
        app.state.service_client_bootstrap = bootstrap
        ready = await bootstrap.ensure_once()
        if not ready:
            LOGGER.warning(
                "Service client discovery bootstrap is waiting for Redis/discovery recovery"
            )
        app.state.service_client_bootstrap_task = asyncio.create_task(
            bootstrap.run_forever(),
            name="server-service-client-bootstrap",
        )

    def _ensure_runtime_dependencies() -> None:
        nonlocal settings

        current_settings = getattr(app.state, "settings", settings)
        if current_settings is not settings:
            settings = current_settings

        def _close_async_client(client: Any) -> None:
            async def _close() -> None:
                with suppress(Exception):
                    await client.aclose()

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(_close())
            else:
                loop.create_task(_close())

        account_client = resources.account_client
        account_resolver_available = (
            resources.service_discovery is not None and settings.service_discovery_enabled
        )

        async def _resolve_account_base_url() -> str | None:
            return await _resolve_discovered_service_url("account")

        if account_client is None and account_resolver_available:
            account_client_cls = getattr(
                account_routes, "AccountServiceClient", AccountServiceClient
            )
            account_client = account_client_cls(
                "",
                timeout=settings.account_request_timeout,
                base_url_resolver=_resolve_account_base_url,
            )
            resources.account_client = account_client
        elif account_client is not None and account_resolver_available:
            setter = getattr(account_client, "set_base_url_resolver", None)
            if callable(setter):
                setter(_resolve_account_base_url)
        app.state.account_client = account_client
        if account_client is not None:
            app.state.account_client_url = account_client.base_url
            app.state.account_client_timeout = getattr(
                account_client,
                "_timeout",
                settings.account_request_timeout,
            )
        else:
            app.state.account_client_url = None
            app.state.account_client_timeout = None

        async def _resolve_discovered_service_url(name: str) -> str | None:
            discovery = resources.service_discovery
            if discovery is None or not settings.service_discovery_enabled:
                return None
            resolver = ServiceConfigResolver(name, discovery=discovery)
            config = await resolver.resolve()
            return config.base_url

        async def _resolve_orders_base_url() -> str | None:
            return await _resolve_discovered_service_url("orders")

        orders_client = resources.orders_client
        orders_resolver_available = resources.service_discovery is not None and settings.service_discovery_enabled

        if orders_client is None:
            if orders_resolver_available:
                orders_client = OrderServiceClient(
                    "",
                    timeout=settings.orders_request_timeout,
                )
                if orders_resolver_available:
                    orders_client.set_base_url_resolver(_resolve_orders_base_url)
                resources.orders_client = orders_client
        else:
            if orders_resolver_available:
                orders_client.set_base_url_resolver(_resolve_orders_base_url)

        app.state.orders_client = orders_client
        if orders_client is not None:
            app.state.orders_client_timeout = getattr(
                orders_client,
                "_timeout",
                settings.orders_request_timeout,
            )
        else:
            app.state.orders_client_timeout = None

        market_data_client = resources.market_data_client

        async def _resolve_market_base_url() -> str | None:
            return await _resolve_discovered_service_url("market-data")

        resolver_available = resources.service_discovery is not None and settings.service_discovery_enabled

        configured_market_data_url = settings.market_data_service_url
        if market_data_client is None and (
            resolver_available or configured_market_data_url
        ):
            market_data_client = MarketDataServiceClient(
                configured_market_data_url or "",
                timeout=settings.market_data_request_timeout,
                base_url_resolver=_resolve_market_base_url if resolver_available else None,
            )
            resources.market_data_client = market_data_client
        elif market_data_client is not None:
            if resolver_available:
                market_data_client.set_base_url_resolver(_resolve_market_base_url)
        app.state.market_data_client = market_data_client

        subscription_coordinator = resources.market_subscription_coordinator
        if subscription_coordinator is None and market_data_client is not None:
            subscription_coordinator = MarketSubscriptionCoordinator(market_data_client)
            resources.market_subscription_coordinator = subscription_coordinator
        app.state.market_subscription_coordinator = subscription_coordinator
        if subscription_coordinator is not None:
            hub.add_disconnect_listener(subscription_coordinator.release_client)

        redis_forwarding_available = resources.redis_manager is not None
        poll_enabled = settings.enable_market_data_polling
        if poll_enabled is None:
            poll_enabled = not redis_forwarding_available
            settings = replace(settings, enable_market_data_polling=poll_enabled)
            app.state.settings = settings
            _configure_auth_state()

        should_start_polling = (not redis_forwarding_available) or poll_enabled

        stream_manager = resources.market_stream_manager
        if should_start_polling:
            if (
                stream_manager is None
                and subscription_coordinator is not None
                and market_data_client is not None
            ):
                stream_manager = MarketSubscriptionStreamManager(
                    hub,
                    subscription_coordinator,
                    market_data_client,
                    poll_interval=settings.market_data_poll_interval,
                    min_poll_interval=settings.market_data_poll_interval_min,
                    max_poll_interval=settings.market_data_poll_interval_max,
                    throttle_backoff=settings.market_data_poll_backoff,
                    throttle_recovery=settings.market_data_poll_recovery,
                )
                resources.market_stream_manager = stream_manager
        else:
            stream_manager = None
            resources.market_stream_manager = None
        app.state.market_stream_manager = stream_manager
        if stream_manager is not None:
            hub.add_disconnect_listener(stream_manager.release_client)

        app.state.backfill_worker = None

        risk_client = resources.risk_client
        risk_resolver_available = (
            resources.service_discovery is not None and settings.service_discovery_enabled
        )

        async def _resolve_risk_base_url() -> str | None:
            return await _resolve_discovered_service_url("risk")

        if risk_client is None:
            if risk_resolver_available:
                risk_client = RiskServiceClient(
                    "",
                    timeout=settings.risk_request_timeout,
                    base_url_resolver=_resolve_risk_base_url
                    if risk_resolver_available
                    else None,
                )
                resources.risk_client = risk_client
        elif risk_client is not None:
            if risk_resolver_available and hasattr(risk_client, "set_base_url_resolver"):
                risk_client.set_base_url_resolver(_resolve_risk_base_url)
        if risk_client is None:
            LOGGER.warning("Risk client not initialized because discovery resolver is unavailable")
        app.state.risk_client = risk_client

        license_manager = getattr(app.state, "license_manager", LocalLicenseManager.default())
        licensed_services = {
            str(item).strip() for item in license_manager.snapshot().get("allowed_services") or []
        }

        simulation_client = resources.simulation_client
        simulation_resolver_available = (
            resources.service_discovery is not None and settings.service_discovery_enabled
        )

        async def _resolve_simulation_base_url() -> str | None:
            return await _resolve_discovered_service_url("simulation")

        simulation_enabled = "simulation" in licensed_services
        if simulation_client is None:
            if simulation_enabled and simulation_resolver_available:
                simulation_client = SimulationServiceClient(
                    "",
                    timeout=settings.simulation_request_timeout,
                    base_url_resolver=_resolve_simulation_base_url
                    if simulation_resolver_available
                    else None,
                )
                resources.simulation_client = simulation_client
        elif simulation_client is not None:
            if simulation_resolver_available and hasattr(
                simulation_client, "set_base_url_resolver"
            ):
                simulation_client.set_base_url_resolver(_resolve_simulation_base_url)
            if not simulation_enabled:
                _close_async_client(simulation_client)
                simulation_client = None
                resources.simulation_client = None
        app.state.simulation_client = simulation_client
        if simulation_client is not None:
            app.state.simulation_client_url = simulation_client.base_url
            app.state.simulation_client_timeout = getattr(
                simulation_client, "_timeout", None
            )
        else:
            app.state.simulation_client_url = None
            app.state.simulation_client_timeout = None

        strategy_client = resources.strategy_client
        normalized_strategy_url = ""
        try:
            LOGGER.info(
                "strategy.client.init.begin configured_url=%s discovery_enabled=%s resources_client_type=%s has_request=%s current_url=%s",
                "",
                settings.service_discovery_enabled,
                type(strategy_client).__name__ if strategy_client is not None else None,
                bool(hasattr(strategy_client, "_request")) if strategy_client is not None else False,
                getattr(strategy_client, "_base_url", None) if isinstance(strategy_client, StrategyServiceClient) else None,
            )
        except Exception:
            pass
        async def _resolve_strategy_base_url() -> str | None:
            return await _resolve_discovered_service_url("strategy")
        try:
            LOGGER.info("strategy.client.init.normalized_url url=%s", normalized_strategy_url)
        except Exception:
            pass
        if not normalized_strategy_url:
            if settings.service_discovery_enabled and resources.service_discovery is not None:
                try:
                    LOGGER.info(
                        "strategy.client.init.deferred discovery_enabled=%s",
                        settings.service_discovery_enabled,
                    )
                except Exception:
                    pass
                strategy_client = StrategyServiceClient(
                    "",
                    timeout=settings.strategy_request_timeout,
                    long_request_timeout=settings.strategy_long_request_timeout,
                    unavailable_handler=getattr(
                        app.state, "strategy_client_unavailable_handler", None
                    ),
                )
                if hasattr(strategy_client, "set_base_url_resolver"):
                    strategy_client.set_base_url_resolver(_resolve_strategy_base_url)
                if hasattr(strategy_client, "set_unavailable_handler"):
                    strategy_client.set_unavailable_handler(
                        getattr(app.state, "strategy_client_unavailable_handler", None)
                    )
                resources.strategy_client = strategy_client
            else:
                if isinstance(strategy_client, StrategyServiceClient):
                    _close_async_client(strategy_client)
                strategy_client = None
                resources.strategy_client = None
                try:
                    LOGGER.warning("strategy.client.init.disabled reason=no_url")
                except Exception:
                    pass
        else:
            if strategy_client is None:
                try:
                    LOGGER.info(
                        "strategy.client.init.build_new target_url=%s timeout=%s long_timeout=%s",
                        normalized_strategy_url,
                        settings.strategy_request_timeout,
                        settings.strategy_long_request_timeout,
                    )
                except Exception:
                    pass
                strategy_client = StrategyServiceClient(
                    normalized_strategy_url,
                    timeout=settings.strategy_request_timeout,
                    long_request_timeout=settings.strategy_long_request_timeout,
                    unavailable_handler=getattr(
                        app.state, "strategy_client_unavailable_handler", None
                    ),
                )
                if resources.service_discovery is not None and settings.service_discovery_enabled:
                    if hasattr(strategy_client, "set_base_url_resolver"):
                        strategy_client.set_base_url_resolver(_resolve_strategy_base_url)
                if hasattr(strategy_client, "set_unavailable_handler"):
                    strategy_client.set_unavailable_handler(
                        getattr(app.state, "strategy_client_unavailable_handler", None)
                    )
                resources.strategy_client = strategy_client
                try:
                    LOGGER.info(
                        "strategy.client.initialized base_url=%s timeout=%s",
                        normalized_strategy_url,
                        settings.strategy_request_timeout,
                    )
                except Exception:
                    pass
            else:
                current_strategy_url = (
                    getattr(strategy_client, "_base_url", None)
                    if isinstance(strategy_client, StrategyServiceClient)
                    else None
                )
                missing_method = not hasattr(strategy_client, "_request")
                url_changed = current_strategy_url != normalized_strategy_url
                if missing_method or url_changed:
                    try:
                        LOGGER.warning(
                            "strategy.client.rebuild url_changed=%s missing_method=%s current_url=%s target_url=%s",
                            url_changed,
                            missing_method,
                            current_strategy_url,
                            normalized_strategy_url,
                        )
                    except Exception:
                        pass
                    if isinstance(strategy_client, StrategyServiceClient):
                        _close_async_client(strategy_client)
                    try:
                        LOGGER.info(
                            "strategy.client.init.rebuild_new target_url=%s timeout=%s long_timeout=%s",
                            normalized_strategy_url,
                            settings.strategy_request_timeout,
                            settings.strategy_long_request_timeout,
                        )
                    except Exception:
                        pass
                    strategy_client = StrategyServiceClient(
                        normalized_strategy_url,
                        timeout=settings.strategy_request_timeout,
                        long_request_timeout=settings.strategy_long_request_timeout,
                        unavailable_handler=getattr(
                            app.state, "strategy_client_unavailable_handler", None
                        ),
                    )
                    if resources.service_discovery is not None and settings.service_discovery_enabled:
                        if hasattr(strategy_client, "set_base_url_resolver"):
                            strategy_client.set_base_url_resolver(_resolve_strategy_base_url)
                    if hasattr(strategy_client, "set_unavailable_handler"):
                        strategy_client.set_unavailable_handler(
                            getattr(app.state, "strategy_client_unavailable_handler", None)
                        )
                    resources.strategy_client = strategy_client
                else:
                    if resources.service_discovery is not None and settings.service_discovery_enabled:
                        if hasattr(strategy_client, "set_base_url_resolver"):
                            strategy_client.set_base_url_resolver(_resolve_strategy_base_url)
                    if hasattr(strategy_client, "set_unavailable_handler"):
                        strategy_client.set_unavailable_handler(
                            getattr(app.state, "strategy_client_unavailable_handler", None)
                        )
                    resources.strategy_client = strategy_client
        app.state.strategy_client = strategy_client
        if strategy_client is not None:
            app.state.strategy_client_url = getattr(strategy_client, "_base_url", None)
            app.state.strategy_client_timeout = getattr(
                strategy_client,
                "_timeout",
                settings.strategy_request_timeout,
            )
            app.state.strategy_client_long_timeout = getattr(
                strategy_client,
                "_long_request_timeout",
                settings.strategy_long_request_timeout,
            )
            try:
                LOGGER.info(
                    "strategy.client.injected base_url=%s timeout=%s has_request=%s type=%s",
                    app.state.strategy_client_url,
                    app.state.strategy_client_timeout,
                    bool(hasattr(strategy_client, "_request")),
                    type(strategy_client).__name__ if strategy_client is not None else None,
                )
            except Exception:
                pass
        else:
            app.state.strategy_client_url = None
            app.state.strategy_client_timeout = None
            app.state.strategy_client_long_timeout = None

        ai_model_ops_client = resources.ai_model_ops_client
        app.state.ai_model_ops_client = ai_model_ops_client
        if ai_model_ops_client is not None:
            app.state.ai_model_ops_client_url = ai_model_ops_client.base_url
            app.state.ai_model_ops_client_timeout = getattr(
                ai_model_ops_client,
                "_timeout",
                settings.ai_model_ops_request_timeout,
            )
        else:
            app.state.ai_model_ops_client_url = None
            app.state.ai_model_ops_client_timeout = None

        news_service_client = resources.news_service_client
        app.state.news_service_client = news_service_client
        if news_service_client is not None:
            app.state.news_service_client_url = news_service_client.base_url
            app.state.news_service_client_timeout = getattr(
                news_service_client,
                "_timeout",
                settings.news_service_request_timeout,
            )
        else:
            app.state.news_service_client_url = None
            app.state.news_service_client_timeout = None

        predictive_repository = resources.predictive_model_repository
        if predictive_repository is None:
            predictive_repository = PredictiveModelRepository()
            resources.predictive_model_repository = predictive_repository
        app.state.predictive_model_repository = predictive_repository

        inference_engine = resources.predictive_inference_engine
        if inference_engine is None:
            if os.environ.get("ENABLE_LOCAL_INFERENCE") == "true":
                from .predictive_inference_engine import LocalPredictiveInferenceEngine

                inference_engine = LocalPredictiveInferenceEngine()
                resources.predictive_inference_engine = inference_engine
        app.state.predictive_inference_engine = inference_engine

        predictive_inference_client = None
        if ai_model_ops_client is not None and inference_engine is not None:
            predictive_inference_client = PredictiveInferenceClient(
                ai_model_ops_client,
                inference_engine,
            )
        app.state.predictive_inference_client = predictive_inference_client

        runtime_dependencies = getattr(app.state, "strategy_runtime_dependencies", None)
        if runtime_dependencies is None:
            runtime_dependencies = {}
            app.state.strategy_runtime_dependencies = runtime_dependencies
        runtime_dependencies["predictive_model_repository"] = predictive_repository
        if predictive_inference_client is not None:
            runtime_dependencies["predictive_inference_client"] = predictive_inference_client
        else:
            runtime_dependencies.pop("predictive_inference_client", None)

    app.state.ensure_runtime_dependencies = _ensure_runtime_dependencies
    _ensure_runtime_dependencies()

    wildcard_credentials = (
        settings.cors_enabled
        and settings.cors_allow_credentials
        and "*" in settings.cors_allow_origins
    )

    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(DemoModeMiddleware)
    app.add_middleware(MembershipAccessMiddleware)
    app.add_middleware(LocalFeatureEntitlementMiddleware)
    install_audit_http_middleware(app, service="api", reporter=audit_reporter)
    if not settings.allow_anonymous_access:
        app.add_middleware(
            AuthMiddleware,
            secret=settings.jwt_secret,
            exempt_paths=(
                "/auth/login",
                "/api/login",
                "/login",
                "/logout",
                "/healthz",
            ),
        )

    if settings.cors_enabled:
        allow_origin_regex = None
        allow_origins = [origin for origin in settings.cors_allow_origins if origin != "*"]

        if "*" in settings.cors_allow_methods:
            allow_methods = ["*"]
        else:
            normalized_methods = {method.upper() for method in settings.cors_allow_methods if method}
            normalized_methods.add("OPTIONS")
            allow_methods = sorted(normalized_methods)

        if "*" in settings.cors_allow_headers:
            allow_headers = ["*"]
        else:
            allow_headers = sorted(
                {
                    header.lower()
                    for header in settings.cors_allow_headers
                    if header
                }
            )
        if wildcard_credentials:
            allow_origin_regex = ".*"
        elif "*" in settings.cors_allow_origins:
            allow_origins = ["*"]

        cors_kwargs = dict(
            allow_origins=allow_origins,
            allow_methods=allow_methods,
            allow_headers=allow_headers,
            allow_credentials=settings.cors_allow_credentials,
        )
        if allow_origin_regex is not None:
            cors_kwargs["allow_origin_regex"] = allow_origin_regex

        app.add_middleware(CORSMiddleware, **cors_kwargs)
        app.add_middleware(
            CredentialedWildcardCORSMiddleware,
            allow_methods=allow_methods,
            allow_headers=allow_headers,
        )

    # Mount reports directory for static access (e.g. for viewing simulation results)
    reports_dir = os.path.join(os.getcwd(), "reports")
    if os.path.isdir(reports_dir):
        app.mount("/reports", StaticFiles(directory=reports_dir), name="reports")

    include_routes(app)

    configure_docs_ui(
        app,
        docs_url=settings.docs_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )
    configure_redoc_docs(
        app,
        docs_url=settings.redoc_url,
        openapi_url=settings.openapi_url,
        title=settings.app_name,
    )

    return app
