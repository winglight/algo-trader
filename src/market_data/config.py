"""Configuration primitives for the Market Data service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

__all__ = [
    "MarketDataApiSettings",
    "MarketDataServiceSettings",
    "MarketDataSubscription",
    "load_market_data_api_settings",
    "load_market_data_settings",
]


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(slots=True, frozen=True)
class MarketDataApiSettings:
    """FastAPI application settings for the Market Data API service."""

    app_name: str = "Market Data Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    default_timeframe: str = "bar_1s"
    cors_enabled: bool = False
    cors_allow_origins: tuple[str, ...] = ()
    cors_allow_methods: tuple[str, ...] = ()
    cors_allow_headers: tuple[str, ...] = ()
    service_registry_enabled: bool = True
    service_registry_name: str = "market-data"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8102
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0


@dataclass(slots=True, frozen=True)
class MarketDataServiceSettings:
    """Runtime configuration for market data subscriptions."""

    redis_dom_channel: str = "market.dom"
    redis_ticker_channel: str = "market.ticker"
    redis_channel_prefix: str = ""
    default_depth_rows: int = 10
    dom_throttle_seconds: float = 0.0
    price_throttle_seconds: float = 0.0
    auto_restart: bool = True
    restart_delay_seconds: float = 3.0

    def channel_name(self, base: str) -> str:
        prefix = self.redis_channel_prefix
        if not prefix:
            return base
        return f"{prefix}{base}"


@dataclass(slots=True)
class MarketDataSubscription:
    """Describe a desired market data subscription."""

    symbol: str
    sec_type: str = "STK"
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    contract: Any | None = None
    enable_dom: bool = True
    enable_ticker: bool = True
    depth_rows: int | None = None
    dom_channel: str | None = None
    ticker_channel: str | None = None
    dom_throttle_seconds: float | None = None
    ticker_throttle_seconds: float | None = None
    ticker_snapshot: bool = False
    metadata: Mapping[str, Any] | None = None
    auto_restart: bool | None = None
    restart_delay_seconds: float | None = None

    def __post_init__(self) -> None:
        self.symbol = self.symbol.strip()
        if not self.symbol:
            raise ValueError("symbol must not be empty")
        self.sec_type = (self.sec_type or "STK").upper()
        if self.exchange:
            self.exchange = self.exchange.upper()
        if self.currency:
            self.currency = self.currency.upper()

    @property
    def subscription_id(self) -> str:
        parts = [self.symbol.upper(), self.sec_type]
        if self.exchange:
            parts.append(self.exchange)
        if self.currency:
            parts.append(self.currency)
        if self.local_symbol:
            parts.append(self.local_symbol.upper())
        return "|".join(parts)

    def dom_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.dom_channel or settings.redis_dom_channel
        return settings.channel_name(base)

    def ticker_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.ticker_channel or settings.redis_ticker_channel
        return settings.channel_name(base)

    def dom_throttle(self, settings: MarketDataServiceSettings) -> float:
        return self.dom_throttle_seconds if self.dom_throttle_seconds is not None else settings.dom_throttle_seconds

    def price_throttle(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.ticker_throttle_seconds
            if self.ticker_throttle_seconds is not None
            else settings.price_throttle_seconds
        )

    def restart_delay(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.restart_delay_seconds
            if self.restart_delay_seconds is not None
            else settings.restart_delay_seconds
        )

    def should_auto_restart(self, settings: MarketDataServiceSettings) -> bool:
        return self.auto_restart if self.auto_restart is not None else settings.auto_restart


def load_market_data_settings(env: Mapping[str, str] | None = None) -> MarketDataServiceSettings:
    """Load :class:`MarketDataServiceSettings` from environment variables."""

    env = dict(env or os.environ)
    defaults = MarketDataServiceSettings()

    redis_dom_channel = env.get("MARKET_DATA_REDIS_DOM_CHANNEL", defaults.redis_dom_channel)
    redis_ticker_channel = env.get(
        "MARKET_DATA_REDIS_TICKER_CHANNEL", defaults.redis_ticker_channel
    )
    redis_channel_prefix = env.get(
        "MARKET_DATA_REDIS_CHANNEL_PREFIX", defaults.redis_channel_prefix
    )
    default_depth_rows = _coerce_int(
        env.get("MARKET_DATA_DEFAULT_DEPTH_ROWS"), default=defaults.default_depth_rows
    )
    dom_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_DOM_THROTTLE_SECONDS"),
        default=defaults.dom_throttle_seconds,
    )
    price_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_PRICE_THROTTLE_SECONDS"),
        default=defaults.price_throttle_seconds,
    )
    auto_restart = _coerce_bool(
        env.get("MARKET_DATA_AUTO_RESTART"), default=defaults.auto_restart
    )
    restart_delay_seconds = _coerce_float(
        env.get("MARKET_DATA_RESTART_DELAY_SECONDS"),
        default=defaults.restart_delay_seconds,
    )

    return MarketDataServiceSettings(
        redis_dom_channel=redis_dom_channel,
        redis_ticker_channel=redis_ticker_channel,
        redis_channel_prefix=redis_channel_prefix,
        default_depth_rows=default_depth_rows,
        dom_throttle_seconds=dom_throttle_seconds,
        price_throttle_seconds=price_throttle_seconds,
        auto_restart=auto_restart,
        restart_delay_seconds=restart_delay_seconds,
    )


def load_market_data_api_settings(
    env: Mapping[str, str] | None = None,
) -> MarketDataApiSettings:
    """Load :class:`MarketDataApiSettings` from environment variables."""

    env = dict(env or os.environ)
    defaults = MarketDataApiSettings()

    app_name = env.get("MARKET_DATA_APP_NAME", defaults.app_name)
    version = env.get("MARKET_DATA_APP_VERSION", defaults.version)
    debug = _coerce_bool(env.get("MARKET_DATA_APP_DEBUG"), default=defaults.debug)

    docs_url = env.get("MARKET_DATA_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env.get("MARKET_DATA_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env.get("MARKET_DATA_OPENAPI_URL", defaults.openapi_url)

    default_timeframe = env.get(
        "MARKET_DATA_DEFAULT_TIMEFRAME", defaults.default_timeframe
    )

    cors_enabled = _coerce_bool(
        env.get("MARKET_DATA_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = tuple(
        item.strip()
        for item in env.get("MARKET_DATA_CORS_ALLOW_ORIGINS", "").split(",")
        if item.strip()
    )
    cors_allow_methods = tuple(
        item.strip()
        for item in env.get("MARKET_DATA_CORS_ALLOW_METHODS", "").split(",")
        if item.strip()
    )
    cors_allow_headers = tuple(
        item.strip()
        for item in env.get("MARKET_DATA_CORS_ALLOW_HEADERS", "").split(",")
        if item.strip()
    )

    request_id_header = env.get(
        "MARKET_DATA_REQUEST_ID_HEADER", defaults.request_id_header
    )

    return MarketDataApiSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        request_id_header=request_id_header,
        default_timeframe=default_timeframe,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_allow_origins,
        cors_allow_methods=cors_allow_methods,
        cors_allow_headers=cors_allow_headers,
        service_registry_enabled=_coerce_bool(
            env.get("MARKET_DATA_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env.get(
            "MARKET_DATA_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env.get(
            "MARKET_DATA_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env.get(
            "MARKET_DATA_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=_coerce_int(
            env.get("MARKET_DATA_SERVICE_REGISTRY_PORT"),
            default=defaults.service_registry_port,
        ),
        service_registry_url=(
            env.get(
                "MARKET_DATA_SERVICE_REGISTRY_URL",
                defaults.service_registry_url or "",
            )
            or None
        ),
        service_registry_key=env.get(
            "MARKET_DATA_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=_coerce_float(
            env.get("MARKET_DATA_SERVICE_REGISTRY_HEARTBEAT"),
            default=defaults.service_registry_heartbeat,
        ),
    )
