"""Application configuration primitives for the FastAPI backend."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Tuple
from urllib.parse import urljoin

from ati_shared_sdk.common.pricing_defaults import DEFAULT_PRICE_NORMALIZATION_RULES

from src.server.services import (
    ManagedServiceConfig,
    extract_restart_metadata,
    normalize_restart_mode,
)
from .discovery import ServiceInstance, build_service_url, normalize_service_url
from .websocket import MARKET_DATA_BACKFILL_TOPIC_PREFIX

__all__ = [
    "AppSettings",
    "ManagedServiceConfig",
    "ServiceDocConfig",
    "WebSocketChannelMapping",
    "load_app_settings",
]

_CLOUD_ONLY_MANAGED_SERVICE_NAMES = {
    "agents",
    "agents-service",
    "cloud-agents",
    "cloud-agents-service",
    "cloud-frontend-studio",
    "cloud-strategy-studio",
    "cloud-strategy-studio-service",
    "studio-market-data",
    "studio",
    "strategy-studio",
    "strategy-studio-service",
}


def _normalize_managed_service_name(name: str | None) -> str:
    return str(name or "").strip().lower().replace("_", "-")


def _is_local_managed_service_name(name: str | None) -> bool:
    normalized = _normalize_managed_service_name(name)
    return (
        bool(normalized)
        and not normalized.startswith("cloud-")
        and normalized not in _CLOUD_ONLY_MANAGED_SERVICE_NAMES
    )


@dataclass(slots=True, frozen=True)
class ServiceDocConfig:
    """Configuration describing a downstream service OpenAPI endpoint."""

    name: str
    openapi_url: str


@dataclass(slots=True, frozen=True)
class WebSocketChannelMapping:
    """Maps a Redis channel name to a WebSocket event type."""

    source: str
    target: str


@dataclass(slots=True, frozen=True)
class AppSettings:
    """Runtime configuration for the FastAPI application."""

    app_name: str = "Algo Trader Backend"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = True
    cors_allow_origins: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )
    cors_allow_methods: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )
    cors_allow_headers: Tuple[str, ...] = field(
        default_factory=lambda: ("*",),
    )
    cors_allow_credentials: bool = True
    admin_username: str = "admin"
    admin_password: str = "admin"
    allow_anonymous_access: bool = False
    anonymous_username: str = "guest"
    anonymous_roles: Tuple[str, ...] = field(default_factory=tuple)
    jwt_secret: str = "change-me"
    token_expire_minutes: int = 60
    docs_request_timeout: float = 5.0
    service_docs: Tuple[ServiceDocConfig, ...] = field(default_factory=tuple)
    service_docs_auth_header_name: str | None = None
    service_docs_auth_header_value: str | None = None
    websocket_channels: Tuple[str, ...] = field(default_factory=tuple)
    websocket_channel_prefix: str = ""
    websocket_channel_mappings: Tuple[WebSocketChannelMapping, ...] = field(
        default_factory=tuple
    )
    managed_services: Tuple[ManagedServiceConfig, ...] = field(default_factory=tuple)
    service_health_timeout: float = 2.0
    service_status_refresh_interval: float = 60.0
    metrics_queue_poll_interval: float = 5.0
    service_restart_timeout: float = 120.0
    service_watchdog_url: str | None = "http://service-watchdog:8110"
    market_data_path: str = "data/market-data"
    market_data_preferred_symbol: str | None = None
    backfill_queue_name: str | None = None
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    account_service_url: str | None = None
    account_request_timeout: float = 5.0
    orders_service_url: str | None = None
    orders_request_timeout: float = 5.0
    market_data_service_url: str | None = None
    market_data_request_timeout: float = 20.0
    enable_market_data_polling: bool | None = None
    market_data_poll_interval: float = 2.0
    market_data_poll_interval_min: float = 1.0
    market_data_poll_interval_max: float = 12.0
    market_data_poll_backoff: float = 1.5
    market_data_poll_recovery: float = 0.5
    risk_service_url: str | None = None
    risk_request_timeout: float = 5.0
    simulation_service_url: str | None = None
    simulation_request_timeout: float = 5.0
    strategy_service_url: str | None = None
    strategy_request_timeout: float = 5.0
    strategy_long_request_timeout: float = 30.0
    strategy_studio_service_url: str | None = None
    strategy_studio_request_timeout: float = 10.0
    strategy_spec_service_url: str | None = None
    strategy_spec_request_timeout: float = 10.0
    strategy_spec_long_request_timeout: float = 60.0
    screeners_admin_preview_enabled: bool = False
    screeners_request_timeout: float = 10.0
    screeners_gateway_shared_secret: str | None = None
    optimizer_service_url: str | None = None
    optimizer_request_timeout: float = 5.0
    ai_model_ops_service_url: str | None = None
    ai_model_ops_request_timeout: float = 5.0
    news_service_url: str | None = None
    news_service_request_timeout: float = 5.0
    audit_service_url: str | None = None
    audit_request_timeout: float = 20.0
    agents_service_url: str | None = None
    agents_request_timeout: float = 10.0
    price_normalization_rules: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_PRICE_NORMALIZATION_RULES)
    )

    def __post_init__(self) -> None:
        """Augment configuration with sensible defaults based on provided URLs."""

        docs: list[ServiceDocConfig] = list(self.service_docs)
        websocket_channels = {channel for channel in self.websocket_channels if channel}
        channel_mappings = {
            mapping.source: mapping.target
            for mapping in self.websocket_channel_mappings
            if mapping.source and mapping.target
        }
        websocket_channels.add("notifications")
        channel_mappings.setdefault("notifications", "notifications")

        if self.account_service_url:
            base_url = self.account_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "account" for doc in docs):
                    docs.append(ServiceDocConfig(name="account", openapi_url=openapi_url))
        websocket_channels.add("account.snapshots")
        websocket_channels.add("account.positions")
        websocket_channels.add("account.position_pricing")
        channel_mappings.setdefault("account.snapshots", "account.snapshot")
        channel_mappings.setdefault("account.positions", "positions.update")
        channel_mappings.setdefault("account.position_pricing", "positions.pricing")

        if self.orders_service_url:
            base_url = self.orders_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "orders" for doc in docs):
                    docs.append(ServiceDocConfig(name="orders", openapi_url=openapi_url))
        websocket_channels.add("orders.status")
        websocket_channels.add("orders.fill")
        websocket_channels.add("orders.sync")
        websocket_channels.add("orders.snapshot")
        channel_mappings.setdefault("orders.status", "orders.status")
        channel_mappings.setdefault("orders.fill", "orders.fill")
        channel_mappings.setdefault("orders.sync", "orders.sync")
        channel_mappings.setdefault("orders.snapshot", "orders.snapshot")

        if self.market_data_service_url:
            base_url = self.market_data_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "market-data" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="market-data", openapi_url=openapi_url)
                    )
        default_market_topics = {
            "market.ticker",
            "market.price.latest",
            "market.dom",
            "market.depth",
            "market.bar",
            "market.indicators",
            "market.news",
        }
        websocket_channels.update(default_market_topics)
        websocket_channels.add(MARKET_DATA_BACKFILL_TOPIC_PREFIX)
        if self.websocket_channel_prefix:
            prefixed_topics = {
                f"{self.websocket_channel_prefix}{topic}" for topic in default_market_topics
            }
            websocket_channels.update(prefixed_topics)
            for topic in default_market_topics:
                prefixed = f"{self.websocket_channel_prefix}{topic}"
                channel_mappings.setdefault(prefixed, channel_mappings.get(topic, topic))
            websocket_channels.add(
                f"{self.websocket_channel_prefix}{MARKET_DATA_BACKFILL_TOPIC_PREFIX}"
            )
        channel_mappings.setdefault("market.ticker", "market.ticker")
        channel_mappings.setdefault("market.price.latest", "market.price.latest")
        channel_mappings.setdefault("market.dom", "market.dom")
        channel_mappings.setdefault("market.depth", "market.depth")
        channel_mappings.setdefault("market.bar", "market.bar")
        channel_mappings.setdefault("market.indicators", "market.indicators")
        channel_mappings.setdefault("market.news", "market.news")

        if self.risk_service_url:
            base_url = self.risk_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "risk" for doc in docs):
                    docs.append(ServiceDocConfig(name="risk", openapi_url=openapi_url))
        websocket_channels.add("risk.alert")
        websocket_channels.add("risk.metric")
        websocket_channels.add("risk.status")
        websocket_channels.add("risk.exit.summary")
        channel_mappings.setdefault("risk.alert", "risk.alert")
        channel_mappings.setdefault("risk.metric", "risk.metric")
        channel_mappings.setdefault("risk.status", "risk.status")
        channel_mappings.setdefault("risk.exit.summary", "risk.exit.summary")

        if self.simulation_service_url:
            base_url = self.simulation_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "simulation" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="simulation", openapi_url=openapi_url)
                    )

        if self.strategy_service_url:
            base_url = self.strategy_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "strategy" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="strategy", openapi_url=openapi_url)
                    )
        websocket_channels.add("strategy.status")
        websocket_channels.add("strategy.metric")
        websocket_channels.add("strategy.market_data")
        websocket_channels.add("market_data.cache_coverage")
        websocket_channels.add("market_data.cache_scan")
        websocket_channels.add("market_data.backfill_log")
        websocket_channels.add("strategy_spec.runtime")
        websocket_channels.add("strategy_spec.subscription_status")
        websocket_channels.add("strategy_spec.metrics")
        websocket_channels.add("screeners:runtime:summaries")
        websocket_channels.add("screeners:runtime:*:events")
        websocket_channels.add("screeners:preview:*:events")
        channel_mappings.setdefault("strategy.status", "strategy.status")
        channel_mappings.setdefault("strategy.metric", "strategy.metric")
        channel_mappings.setdefault("strategy.market_data", "strategy.market_data")
        channel_mappings.setdefault("market_data.cache_coverage", "market_data.cache_coverage")
        channel_mappings.setdefault("market_data.cache_scan", "market_data.cache_scan")
        channel_mappings.setdefault("market_data.backfill_log", "market_data.backfill_log")
        channel_mappings.setdefault("strategy_spec.runtime", "strategy_spec.runtime")
        channel_mappings.setdefault("strategy_spec.metrics", "strategy_spec.metrics")
        channel_mappings.setdefault(
            "screeners:runtime:summaries", "screener.runtime.summary"
        )
        channel_mappings.setdefault(
            "screeners:runtime:*:events", "screener.runtime.event"
        )
        channel_mappings.setdefault(
            "screeners:preview:*:events", "screener.preview.event"
        )
        channel_mappings.setdefault(
            "strategy_spec.subscription_status",
            "strategy_spec.subscription_status",
        )
        if self.strategy_studio_service_url:
            base_url = self.strategy_studio_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "strategy-studio" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="strategy-studio", openapi_url=openapi_url)
                    )
        websocket_channels.add("strategy_studio.job")
        channel_mappings.setdefault("strategy_studio.job", "strategy_studio.job")
        websocket_channels.add("strategy_studio.run")
        channel_mappings.setdefault("strategy_studio.run", "strategy_studio.run")
        websocket_channels.add("strategy_studio.research")
        channel_mappings.setdefault("strategy_studio.research", "strategy_studio.research")

        websocket_channels.add("services.status")
        channel_mappings.setdefault("services.status", "services.status")

        if self.optimizer_service_url:
            base_url = self.optimizer_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "optimizer" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="optimizer", openapi_url=openapi_url)
                    )
        websocket_channels.add("optimizer.progress")
        websocket_channels.add("optimizer.result")
        channel_mappings.setdefault("optimizer.progress", "optimizer.progress")
        channel_mappings.setdefault("optimizer.result", "optimizer.result")

        if self.ai_model_ops_service_url:
            base_url = self.ai_model_ops_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "ai-model-ops" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="ai-model-ops", openapi_url=openapi_url)
                    )
        websocket_channels.add("ai_model_ops.progress")
        websocket_channels.add("ai_model_ops.result")
        channel_mappings.setdefault("ai_model_ops.progress", "ai_model_ops.progress")
        channel_mappings.setdefault("ai_model_ops.result", "ai_model_ops.result")

        if self.news_service_url:
            base_url = self.news_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "news-service" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="news-service", openapi_url=openapi_url)
                    )
        websocket_channels.add("news_service.signals")
        websocket_channels.add("news_service.model.activated")
        websocket_channels.add("news_service.jobs")
        channel_mappings.setdefault("news_service.signals", "news_service.signals")
        channel_mappings.setdefault(
            "news_service.model.activated", "news_service.model.activated"
        )
        channel_mappings.setdefault("news_service.jobs", "news_service.jobs")

        if self.audit_service_url:
            base_url = self.audit_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "audit" for doc in docs):
                    docs.append(ServiceDocConfig(name="audit", openapi_url=openapi_url))
        websocket_channels.add("audit.signal_monitor")
        channel_mappings.setdefault("audit.signal_monitor", "audit.signal_monitor")

        if self.agents_service_url:
            base_url = self.agents_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "agents" for doc in docs):
                    docs.append(ServiceDocConfig(name="agents", openapi_url=openapi_url))
        websocket_channels.add("agents.session")
        websocket_channels.add("agents.run")
        channel_mappings.setdefault("agents.session", "agents.session")
        channel_mappings.setdefault("agents.run", "agents.run")

        object.__setattr__(self, "service_docs", tuple(docs))
        object.__setattr__(self, "websocket_channels", tuple(sorted(websocket_channels)))
        object.__setattr__(
            self,
            "websocket_channel_mappings",
            tuple(
                WebSocketChannelMapping(source=source, target=target)
                for source, target in sorted(channel_mappings.items())
            ),
        )


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _parse_service_docs(value: str | None) -> tuple[ServiceDocConfig, ...]:
    if not value:
        return tuple()

    services: list[ServiceDocConfig] = []
    # Support either semicolon or comma separated lists, to make env var authoring flexible.
    for raw_entry in value.replace(",", ";").split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        if "=" in entry:
            name, url = entry.split("=", 1)
        elif ":" in entry:
            # Allow legacy ``name:url`` syntax; URLs always contain ``://`` so we split only once.
            name, url = entry.split(":", 1)
        else:
            # Skip malformed entries silently to avoid breaking startup when a single item is bad.
            continue
        name = name.strip()
        url = url.strip()
        if not name or not url:
            continue
        services.append(ServiceDocConfig(name=name, openapi_url=url))
    return tuple(services)


def _parse_channel_mappings(value: str | None) -> tuple[WebSocketChannelMapping, ...]:
    if not value:
        return tuple()

    mappings: list[WebSocketChannelMapping] = []
    for raw_entry in value.replace(",", ";").split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        if "=" in entry:
            source, target = entry.split("=", 1)
        elif ":" in entry:
            source, target = entry.split(":", 1)
        else:
            continue
        source = source.strip()
        target = target.strip()
        if not source or not target:
            continue
        mappings.append(WebSocketChannelMapping(source=source, target=target))
    return tuple(mappings)


def _parse_price_normalization_rules(
    raw: str | None, *, default: Mapping[str, float]
) -> Mapping[str, float]:
    if raw is None or not raw.strip():
        return dict(default)

    parsed: dict[str, float] = dict(default)
    for segment in raw.split(","):
        token = segment.strip()
        if not token or "=" not in token:
            continue
        key, value = token.split("=", 1)
        key_token = key.strip()
        if not key_token:
            continue
        try:
            scale = float(value.strip())
        except (TypeError, ValueError):
            continue
        if scale <= 0.0:
            continue
        parsed[key_token] = scale
    return parsed


def _coerce_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _coerce_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _coerce_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if not normalized:
        return default
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _coerce_str(value: str | None, default: str) -> str:
    if value is None:
        return default
    stripped = value.strip()
    return stripped or default


def _metadata_to_str(metadata: Mapping[str, Any]) -> dict[str, str]:
    payload: dict[str, str] = {}
    for key, value in metadata.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, str):
            payload[key] = value
        else:
            payload[key] = str(value)
    return payload


def _merge_managed_service_config(
    config: ManagedServiceConfig,
    instance: ServiceInstance | None,
) -> ManagedServiceConfig:
    if instance is None:
        return config

    base_url = build_service_url(instance) or build_service_url(instance, default=config.health_url)
    health_default = None
    if base_url:
        health_default = urljoin(f"{base_url.rstrip('/')}/", "healthz")
    has_explicit_health = False
    if isinstance(instance.metadata, Mapping):
        for key in ("health_url", "health_endpoint", "health_path", "health"):
            value = instance.metadata.get(key)
            if isinstance(value, str) and value.strip():
                has_explicit_health = True
                break
    discovered_health = build_service_url(
        instance,
        metadata_keys=("health_url", "health_endpoint", "health_path", "health"),
        default=health_default,
    )
    if not has_explicit_health and health_default:
        if not discovered_health or (
            base_url and normalize_service_url(discovered_health) == normalize_service_url(base_url)
        ):
            discovered_health = health_default
    merged_metadata = dict(config.metadata)
    instance_metadata = _metadata_to_str(instance.metadata)
    if base_url:
        merged_metadata["url"] = base_url
    if instance.status:
        merged_metadata.setdefault("status", instance.status)
    if instance.updated_at:
        merged_metadata.setdefault("updated_at", instance.updated_at)
    for key, value in instance_metadata.items():
        if key == "url":
            continue
        merged_metadata.setdefault(key, value)

    metadata_mode, metadata_container, metadata_host = extract_restart_metadata(
        merged_metadata
    )
    restart_mode = normalize_restart_mode(config.restart_mode) or metadata_mode
    docker_container = config.docker_container or metadata_container
    docker_host = config.docker_host or metadata_host

    return ManagedServiceConfig(
        name=config.name,
        health_url=config.health_url or discovered_health,
        restart_command=config.restart_command,
        log_path=config.log_path,
        metadata=merged_metadata,
        restart_mode=restart_mode,
        docker_container=docker_container,
        docker_host=docker_host,
    )


def _config_from_discovery(
    name: str, instance: ServiceInstance | None
) -> ManagedServiceConfig | None:
    if instance is None:
        return None
    base_url = build_service_url(instance)
    if not base_url:
        return None
    health_default = urljoin(f"{base_url.rstrip('/')}/", "healthz")
    has_explicit_health = False
    if isinstance(instance.metadata, Mapping):
        for key in ("health_url", "health_endpoint", "health_path", "health"):
            value = instance.metadata.get(key)
            if isinstance(value, str) and value.strip():
                has_explicit_health = True
                break
    health_url = build_service_url(
        instance,
        metadata_keys=("health_url", "health_endpoint", "health_path", "health"),
        default=health_default,
    )
    if not has_explicit_health and health_default:
        if not health_url or (
            base_url and normalize_service_url(health_url) == normalize_service_url(base_url)
        ):
            health_url = health_default
    metadata = _metadata_to_str(instance.metadata)
    metadata.setdefault("url", base_url)
    if instance.status:
        metadata.setdefault("status", instance.status)
    if instance.updated_at:
        metadata.setdefault("updated_at", instance.updated_at)
    metadata_mode, metadata_container, metadata_host = extract_restart_metadata(metadata)
    return ManagedServiceConfig(
        name=name,
        health_url=health_url,
        metadata=metadata,
        restart_mode=metadata_mode,
        docker_container=metadata_container,
        docker_host=metadata_host,
    )


def _merge_managed_services_with_discovery(
    base: tuple[ManagedServiceConfig, ...],
    discovered: Mapping[str, ServiceInstance | None],
) -> tuple[ManagedServiceConfig, ...]:
    local_base = tuple(
        config for config in base if _is_local_managed_service_name(config.name)
    )
    if not discovered:
        return local_base

    merged: list[ManagedServiceConfig] = []
    seen: set[str] = set()
    for config in local_base:
        seen.add(config.name)
        instance = discovered.get(config.name)
        merged.append(_merge_managed_service_config(config, instance))

    for discovered_name, instance in discovered.items():
        if not _is_local_managed_service_name(discovered_name):
            continue
        if discovered_name in seen:
            continue
        created = _config_from_discovery(discovered_name, instance)
        if created is not None:
            merged.append(created)

    return tuple(merged)


def _service_url_from_discovery(
    name: str,
    discovered: Mapping[str, ServiceInstance | None],
    fallback: str | None,
) -> str | None:
    """Resolve a service URL preferring discovery entries when available."""

    instance = discovered.get(name)

    if instance is not None:
        url = build_service_url(instance)
        return url or None
    if name in discovered:
        return None

    return fallback or None


def load_app_settings(
    env: dict[str, str] | None = None,
    *,
    discovered_services: Mapping[str, ServiceInstance | None] | None = None,
) -> AppSettings:
    """Load :class:`AppSettings` from environment variables."""

    env = env or os.environ

    defaults = AppSettings()

    app_name = env.get("APP_NAME", defaults.app_name)
    version = env.get("APP_VERSION", defaults.version)
    debug = env.get("APP_DEBUG", str(defaults.debug)).lower() in {"1", "true", "yes"}

    docs_url = env.get("APP_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env.get("APP_REDOC_URL", defaults.redoc_url or "") or None
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env.get("APP_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = env.get("APP_CORS_ENABLED", str(defaults.cors_enabled)).lower() in {
        "1",
        "true",
        "yes",
    }
    cors_origins = _split_env_list(env.get("APP_CORS_ALLOW_ORIGINS")) or (
        "*",
    )
    cors_methods = _split_env_list(env.get("APP_CORS_ALLOW_METHODS")) or ("*",)
    cors_headers = _split_env_list(env.get("APP_CORS_ALLOW_HEADERS")) or ("*",)
    cors_allow_credentials = env.get(
        "APP_CORS_ALLOW_CREDENTIALS",
        str(defaults.cors_allow_credentials),
    ).lower() in {"1", "true", "yes"}

    admin_username = env.get("ADMIN_USERNAME", defaults.admin_username)
    admin_password = env.get("ADMIN_PASSWORD", defaults.admin_password)
    allow_anonymous_access = _coerce_bool(
        env.get("ALLOW_ANONYMOUS_ACCESS"), defaults.allow_anonymous_access
    )
    anonymous_username = _coerce_str(
        env.get("ANONYMOUS_USERNAME"), defaults.anonymous_username
    )
    if "ANONYMOUS_ROLES" in env:
        anonymous_roles = _split_env_list(env.get("ANONYMOUS_ROLES"))
    else:
        anonymous_roles = defaults.anonymous_roles
    jwt_secret = env.get("JWT_SECRET", defaults.jwt_secret)
    token_expire_minutes = int(
        env.get("TOKEN_EXPIRE_MINUTES", str(defaults.token_expire_minutes))
    )
    docs_request_timeout = float(
        env.get("DOCS_REQUEST_TIMEOUT", str(defaults.docs_request_timeout))
    )
    service_docs = _parse_service_docs(env.get("APP_SERVICE_OPENAPI_ENDPOINTS"))
    service_docs_auth_header_name = (
        env.get(
            "APP_SERVICE_OPENAPI_AUTH_HEADER_NAME",
            defaults.service_docs_auth_header_name or "",
        )
        or None
    )
    service_docs_auth_header_value = (
        env.get(
            "APP_SERVICE_OPENAPI_AUTH_HEADER_VALUE",
            defaults.service_docs_auth_header_value or "",
        )
        or None
    )
    if not service_docs_auth_header_name or not service_docs_auth_header_value:
        service_docs_auth_header_name = None
        service_docs_auth_header_value = None
    websocket_channels = _split_env_list(env.get("APP_WS_CHANNELS"))
    websocket_channel_prefix = env.get(
        "APP_WS_CHANNEL_PREFIX", defaults.websocket_channel_prefix
    )
    websocket_channel_mappings = _parse_channel_mappings(env.get("APP_WS_CHANNEL_MAP"))

    # Managed-service membership and endpoints are runtime topology, so they
    # come exclusively from service registration/discovery.  In particular,
    # do not revive a stale APP_MANAGED_SERVICES value from an older .env.
    managed_services: tuple[ManagedServiceConfig, ...] = ()
    service_health_timeout = float(
        env.get("SERVICE_HEALTH_TIMEOUT", str(defaults.service_health_timeout))
    )
    service_status_refresh_interval = float(
        env.get(
            "SERVICE_STATUS_REFRESH_INTERVAL",
            str(defaults.service_status_refresh_interval),
        )
    )
    metrics_queue_poll_interval = _coerce_float(
        env.get("METRICS_QUEUE_POLL_INTERVAL"),
        defaults.metrics_queue_poll_interval,
    )
    service_restart_timeout = _coerce_float(
        env.get("SERVICE_RESTART_TIMEOUT"),
        defaults.service_restart_timeout,
    )
    if service_restart_timeout <= 0:
        service_restart_timeout = defaults.service_restart_timeout
    service_watchdog_url = (
        env.get("SERVICE_WATCHDOG_URL", defaults.service_watchdog_url or "")
        or None
    )
    service_discovery_enabled = env.get(
        "SERVICE_DISCOVERY_ENABLED",
        str(defaults.service_discovery_enabled),
    ).lower() in {"1", "true", "yes"}
    service_discovery_registry_key = (
        env.get(
            "SERVICE_DISCOVERY_REGISTRY_KEY",
            defaults.service_discovery_registry_key,
        )
        or defaults.service_discovery_registry_key
    )
    discovered_services = discovered_services or {}

    account_fallback = env.get("ACCOUNT_SERVICE_URL") or None
    account_service_url = _service_url_from_discovery(
        "account", discovered_services, account_fallback
    )
    account_request_timeout = _coerce_float(
        env.get("ACCOUNT_SERVICE_TIMEOUT"),
        defaults.account_request_timeout,
    )
    orders_fallback = env.get("ORDERS_SERVICE_URL") or None
    orders_service_url = _service_url_from_discovery(
        "orders", discovered_services, orders_fallback
    )
    orders_request_timeout = _coerce_float(
        env.get("ORDERS_SERVICE_TIMEOUT"),
        defaults.orders_request_timeout,
    )
    market_data_fallback = env.get("MARKET_DATA_SERVICE_URL") or None
    market_data_service_url = _service_url_from_discovery(
        "market-data", discovered_services, market_data_fallback
    )
    market_data_preferred_symbol_raw = env.get("MARKET_DATA_DEFAULT_SYMBOL")
    if market_data_preferred_symbol_raw is None:
        market_data_preferred_symbol_raw = (
            defaults.market_data_preferred_symbol or ""
        )
    if market_data_preferred_symbol_raw:
        cleaned_symbol = market_data_preferred_symbol_raw.strip().upper()
        market_data_preferred_symbol = cleaned_symbol or None
    else:
        market_data_preferred_symbol = None
    market_data_request_timeout = _coerce_float(
        env.get("MARKET_DATA_SERVICE_TIMEOUT"),
        defaults.market_data_request_timeout,
    )
    market_data_poll_enabled_raw = env.get("MARKET_DATA_POLL_ENABLED")
    if market_data_poll_enabled_raw is None:
        enable_market_data_polling = defaults.enable_market_data_polling
    else:
        enable_market_data_polling = _coerce_bool(
            market_data_poll_enabled_raw,
            defaults.enable_market_data_polling
            if defaults.enable_market_data_polling is not None
            else True,
        )

    market_data_poll_interval = _coerce_float(
        env.get("MARKET_DATA_POLL_INTERVAL"),
        defaults.market_data_poll_interval,
    )
    market_data_poll_interval_min = _coerce_float(
        env.get("MARKET_DATA_POLL_INTERVAL_MIN"),
        defaults.market_data_poll_interval_min,
    )
    market_data_poll_interval_max = _coerce_float(
        env.get("MARKET_DATA_POLL_INTERVAL_MAX"),
        defaults.market_data_poll_interval_max,
    )
    market_data_poll_backoff = _coerce_float(
        env.get("MARKET_DATA_POLL_BACKOFF"),
        defaults.market_data_poll_backoff,
    )
    market_data_poll_recovery = _coerce_float(
        env.get("MARKET_DATA_POLL_RECOVERY"),
        defaults.market_data_poll_recovery,
    )
    risk_fallback = env.get("RISK_SERVICE_URL") or None
    risk_service_url = _service_url_from_discovery(
        "risk", discovered_services, risk_fallback
    )
    risk_request_timeout = _coerce_float(
        env.get("RISK_SERVICE_TIMEOUT"),
        defaults.risk_request_timeout,
    )
    simulation_fallback = (
        env.get("SIM_SERVICE_URL")
        or env.get("SIMULATION_SERVICE_URL")
        or None
    )
    simulation_service_url = _service_url_from_discovery(
        "simulation", discovered_services, simulation_fallback
    )
    simulation_request_timeout = _coerce_float(
        env.get("SIM_SERVICE_TIMEOUT") or env.get("SIMULATION_SERVICE_TIMEOUT"),
        defaults.simulation_request_timeout,
    )
    strategy_fallback = env.get("STRATEGY_SERVICE_URL") or None
    strategy_service_url = _service_url_from_discovery(
        "strategy", discovered_services, strategy_fallback
    )
    strategy_request_timeout = _coerce_float(
        env.get("STRATEGY_SERVICE_TIMEOUT"),
        defaults.strategy_request_timeout,
    )
    strategy_long_request_timeout = _coerce_float(
        env.get("STRATEGY_SERVICE_LONG_TIMEOUT"),
        defaults.strategy_long_request_timeout,
    )
    strategy_studio_fallback = env.get("STRATEGY_STUDIO_SERVICE_URL") or None
    strategy_studio_service_url = _service_url_from_discovery(
        "strategy-studio", discovered_services, strategy_studio_fallback
    )
    strategy_studio_request_timeout = _coerce_float(
        env.get("STRATEGY_STUDIO_SERVICE_TIMEOUT"),
        defaults.strategy_studio_request_timeout,
    )
    strategy_spec_fallback = env.get("STRATEGY_SPEC_SERVICE_URL") or None
    strategy_spec_service_url = _service_url_from_discovery(
        "strategy-spec", discovered_services, strategy_spec_fallback
    )
    strategy_spec_request_timeout = _coerce_float(
        env.get("STRATEGY_SPEC_SERVICE_TIMEOUT"),
        defaults.strategy_spec_request_timeout,
    )
    strategy_spec_long_request_timeout = _coerce_float(
        env.get("STRATEGY_SPEC_SERVICE_LONG_TIMEOUT"),
        defaults.strategy_spec_long_request_timeout,
    )
    screeners_admin_preview_enabled = _coerce_bool(
        env.get("SCREENERS_ADMIN_PREVIEW_ENABLED"),
        defaults.screeners_admin_preview_enabled,
    )
    screeners_request_timeout = _coerce_float(
        env.get("SCREENERS_SERVICE_TIMEOUT"),
        defaults.screeners_request_timeout,
    )
    screeners_gateway_shared_secret = _coerce_str(
        env.get("SCREENERS_GATEWAY_SHARED_SECRET"), ""
    ) or None
    optimizer_fallback = env.get("OPTIMIZER_SERVICE_URL") or None
    optimizer_service_url = _service_url_from_discovery(
        "optimizer", discovered_services, optimizer_fallback
    )
    optimizer_request_timeout = _coerce_float(
        env.get("OPTIMIZER_SERVICE_TIMEOUT"),
        defaults.optimizer_request_timeout,
    )
    ai_model_ops_fallback = env.get("AI_MODEL_OPS_SERVICE_URL") or None
    ai_model_ops_service_url = _service_url_from_discovery(
        "ai-model-ops", discovered_services, ai_model_ops_fallback
    )
    ai_model_ops_request_timeout = _coerce_float(
        env.get("AI_MODEL_OPS_SERVICE_TIMEOUT"),
        defaults.ai_model_ops_request_timeout,
    )
    news_service_fallback = env.get("NEWS_SERVICE_URL") or None
    news_service_url = _service_url_from_discovery(
        "news-service", discovered_services, news_service_fallback
    )
    news_service_request_timeout = _coerce_float(
        env.get("NEWS_SERVICE_TIMEOUT"),
        defaults.news_service_request_timeout,
    )
    audit_fallback = env.get("AUDIT_SERVICE_URL") or None
    audit_service_url = _service_url_from_discovery(
        "audit", discovered_services, audit_fallback
    )
    audit_request_timeout = _coerce_float(
        env.get("AUDIT_SERVICE_TIMEOUT"),
        defaults.audit_request_timeout,
    )
    agents_fallback = env.get("AGENTS_SERVICE_URL") or None
    agents_service_url = _service_url_from_discovery(
        "agents", discovered_services, agents_fallback
    )
    agents_request_timeout = _coerce_float(
        env.get("AGENTS_SERVICE_TIMEOUT"),
        defaults.agents_request_timeout,
    )

    price_normalization_rules = _parse_price_normalization_rules(
        env.get("APP_PRICE_NORMALIZATION_RULES"),
        default=defaults.price_normalization_rules,
    )

    return AppSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_origins,
        cors_allow_methods=cors_methods,
        cors_allow_headers=cors_headers,
        cors_allow_credentials=cors_allow_credentials,
        admin_username=admin_username,
        admin_password=admin_password,
        allow_anonymous_access=allow_anonymous_access,
        anonymous_username=anonymous_username,
        anonymous_roles=anonymous_roles,
        jwt_secret=jwt_secret,
        token_expire_minutes=token_expire_minutes,
        docs_request_timeout=docs_request_timeout,
        service_docs=service_docs,
        service_docs_auth_header_name=service_docs_auth_header_name,
        service_docs_auth_header_value=service_docs_auth_header_value,
        websocket_channels=websocket_channels,
        websocket_channel_prefix=websocket_channel_prefix,
        websocket_channel_mappings=websocket_channel_mappings,
        managed_services=_merge_managed_services_with_discovery(
            managed_services, discovered_services
        ),
        service_health_timeout=service_health_timeout,
        service_status_refresh_interval=service_status_refresh_interval,
        metrics_queue_poll_interval=metrics_queue_poll_interval,
        service_restart_timeout=service_restart_timeout,
        service_watchdog_url=service_watchdog_url,
        service_discovery_enabled=service_discovery_enabled,
        service_discovery_registry_key=service_discovery_registry_key,
        market_data_path=env.get("MARKET_DATA_PATH", defaults.market_data_path),
        market_data_preferred_symbol=market_data_preferred_symbol,
        backfill_queue_name=(
            env.get("BACKFILL_QUEUE_NAME")
            or defaults.backfill_queue_name
        ),
        account_service_url=account_service_url,
        account_request_timeout=account_request_timeout,
        orders_service_url=orders_service_url,
        orders_request_timeout=orders_request_timeout,
        market_data_service_url=market_data_service_url,
        market_data_request_timeout=market_data_request_timeout,
        enable_market_data_polling=enable_market_data_polling,
        market_data_poll_interval=market_data_poll_interval,
        market_data_poll_interval_min=market_data_poll_interval_min,
        market_data_poll_interval_max=market_data_poll_interval_max,
        market_data_poll_backoff=market_data_poll_backoff,
        market_data_poll_recovery=market_data_poll_recovery,
        risk_service_url=risk_service_url,
        risk_request_timeout=risk_request_timeout,
        simulation_service_url=simulation_service_url,
        simulation_request_timeout=simulation_request_timeout,
        strategy_service_url=strategy_service_url,
        strategy_request_timeout=strategy_request_timeout,
        strategy_long_request_timeout=strategy_long_request_timeout,
        strategy_studio_service_url=strategy_studio_service_url,
        strategy_studio_request_timeout=strategy_studio_request_timeout,
        strategy_spec_service_url=strategy_spec_service_url,
        strategy_spec_request_timeout=strategy_spec_request_timeout,
        strategy_spec_long_request_timeout=strategy_spec_long_request_timeout,
        screeners_admin_preview_enabled=screeners_admin_preview_enabled,
        screeners_request_timeout=screeners_request_timeout,
        screeners_gateway_shared_secret=screeners_gateway_shared_secret,
        optimizer_service_url=optimizer_service_url,
        optimizer_request_timeout=optimizer_request_timeout,
        ai_model_ops_service_url=ai_model_ops_service_url,
        ai_model_ops_request_timeout=ai_model_ops_request_timeout,
        news_service_url=news_service_url,
        news_service_request_timeout=news_service_request_timeout,
        audit_service_url=audit_service_url,
        audit_request_timeout=audit_request_timeout,
        agents_service_url=agents_service_url,
        agents_request_timeout=agents_request_timeout,
        price_normalization_rules=price_normalization_rules,
    )
