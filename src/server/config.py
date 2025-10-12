"""Application configuration primitives for the FastAPI backend."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Tuple

from .services import ManagedServiceConfig, parse_managed_services

__all__ = [
    "AppSettings",
    "ManagedServiceConfig",
    "ServiceDocConfig",
    "WebSocketChannelMapping",
    "load_app_settings",
]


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
    redoc_url: str | None = "/docs"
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
    service_restart_timeout: float = 30.0
    market_data_path: str = "data/market_data"
    backfill_queue_name: str | None = None
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    account_service_url: str | None = None
    account_request_timeout: float = 5.0
    orders_service_url: str | None = None
    orders_request_timeout: float = 5.0
    market_data_service_url: str | None = None
    market_data_request_timeout: float = 5.0
    risk_service_url: str | None = None
    risk_request_timeout: float = 5.0
    strategy_service_url: str | None = None
    strategy_request_timeout: float = 5.0
    optimizer_service_url: str | None = None
    optimizer_request_timeout: float = 5.0

    def __post_init__(self) -> None:
        """Augment configuration with sensible defaults based on provided URLs."""

        docs: list[ServiceDocConfig] = list(self.service_docs)
        websocket_channels = {channel for channel in self.websocket_channels if channel}
        channel_mappings = {
            mapping.source: mapping.target
            for mapping in self.websocket_channel_mappings
            if mapping.source and mapping.target
        }

        if self.account_service_url:
            base_url = self.account_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "account" for doc in docs):
                    docs.append(ServiceDocConfig(name="account", openapi_url=openapi_url))
        websocket_channels.add("account.snapshots")
        websocket_channels.add("account.positions")
        channel_mappings.setdefault("account.snapshots", "account.snapshot")
        channel_mappings.setdefault("account.positions", "positions.update")

        if self.orders_service_url:
            base_url = self.orders_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "orders" for doc in docs):
                    docs.append(ServiceDocConfig(name="orders", openapi_url=openapi_url))
        websocket_channels.add("orders.status")
        websocket_channels.add("orders.fill")
        channel_mappings.setdefault("orders.status", "orders.status")
        channel_mappings.setdefault("orders.fill", "orders.fill")

        if self.market_data_service_url:
            base_url = self.market_data_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "market-data" for doc in docs):
                    docs.append(
                        ServiceDocConfig(name="market-data", openapi_url=openapi_url)
                    )
        websocket_channels.update({"market.ticker", "market.dom", "market.depth"})
        channel_mappings.setdefault("market.ticker", "market.ticker")
        channel_mappings.setdefault("market.dom", "market.dom")
        channel_mappings.setdefault("market.depth", "market.depth")

        if self.risk_service_url:
            base_url = self.risk_service_url.rstrip("/")
            if base_url:
                openapi_url = f"{base_url}/openapi.json"
                if not any(doc.name == "risk" for doc in docs):
                    docs.append(ServiceDocConfig(name="risk", openapi_url=openapi_url))
        websocket_channels.add("risk.alert")
        websocket_channels.add("risk.metric")
        channel_mappings.setdefault("risk.alert", "risk.alert")
        channel_mappings.setdefault("risk.metric", "risk.metric")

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
        channel_mappings.setdefault("strategy.status", "strategy.status")
        channel_mappings.setdefault("strategy.metric", "strategy.metric")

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


def load_app_settings(env: dict[str, str] | None = None) -> AppSettings:
    """Load :class:`AppSettings` from environment variables."""

    env = env or os.environ

    defaults = AppSettings()

    app_name = env.get("APP_NAME", defaults.app_name)
    version = env.get("APP_VERSION", defaults.version)
    debug = env.get("APP_DEBUG", str(defaults.debug)).lower() in {"1", "true", "yes"}

    docs_url = env.get("APP_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env.get("APP_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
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

    managed_services = parse_managed_services(env.get("APP_MANAGED_SERVICES"))
    service_health_timeout = float(
        env.get("SERVICE_HEALTH_TIMEOUT", str(defaults.service_health_timeout))
    )
    service_restart_timeout = float(
        env.get("SERVICE_RESTART_TIMEOUT", str(defaults.service_restart_timeout))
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
    account_service_url = env.get("ACCOUNT_SERVICE_URL", defaults.account_service_url or "") or None
    account_request_timeout = float(
        env.get("ACCOUNT_SERVICE_TIMEOUT", str(defaults.account_request_timeout))
    )
    orders_service_url = env.get("ORDERS_SERVICE_URL", defaults.orders_service_url or "") or None
    orders_request_timeout = float(
        env.get("ORDERS_SERVICE_TIMEOUT", str(defaults.orders_request_timeout))
    )
    market_data_service_url = (
        env.get("MARKET_DATA_SERVICE_URL", defaults.market_data_service_url or "") or None
    )
    market_data_request_timeout = float(
        env.get(
            "MARKET_DATA_SERVICE_TIMEOUT",
            str(defaults.market_data_request_timeout),
        )
    )
    risk_service_url = env.get("RISK_SERVICE_URL", defaults.risk_service_url or "") or None
    risk_request_timeout = float(
        env.get("RISK_SERVICE_TIMEOUT", str(defaults.risk_request_timeout))
    )
    strategy_service_url = (
        env.get("STRATEGY_SERVICE_URL", defaults.strategy_service_url or "") or None
    )
    strategy_request_timeout = float(
        env.get("STRATEGY_SERVICE_TIMEOUT", str(defaults.strategy_request_timeout))
    )
    optimizer_service_url = (
        env.get("OPTIMIZER_SERVICE_URL", defaults.optimizer_service_url or "") or None
    )
    optimizer_request_timeout = float(
        env.get("OPTIMIZER_SERVICE_TIMEOUT", str(defaults.optimizer_request_timeout))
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
        jwt_secret=jwt_secret,
        token_expire_minutes=token_expire_minutes,
        docs_request_timeout=docs_request_timeout,
        service_docs=service_docs,
        service_docs_auth_header_name=service_docs_auth_header_name,
        service_docs_auth_header_value=service_docs_auth_header_value,
        websocket_channels=websocket_channels,
        websocket_channel_prefix=websocket_channel_prefix,
        websocket_channel_mappings=websocket_channel_mappings,
        managed_services=managed_services,
        service_health_timeout=service_health_timeout,
        service_restart_timeout=service_restart_timeout,
        service_discovery_enabled=service_discovery_enabled,
        service_discovery_registry_key=service_discovery_registry_key,
        market_data_path=env.get("MARKET_DATA_PATH", defaults.market_data_path),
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
        risk_service_url=risk_service_url,
        risk_request_timeout=risk_request_timeout,
        strategy_service_url=strategy_service_url,
        strategy_request_timeout=strategy_request_timeout,
        optimizer_service_url=optimizer_service_url,
        optimizer_request_timeout=optimizer_request_timeout,
    )
