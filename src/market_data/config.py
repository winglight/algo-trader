"""Configuration primitives for the Market Data service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Mapping

from ..common.pricing_defaults import DEFAULT_PRICE_NORMALIZATION_RULES
from scripts._env_shared import _parse_env_file

__all__ = [
    "MarketDataApiSettings",
    "MarketDataServiceSettings",
    "MarketDataPersistenceSettings",
    "MarketDataSubscription",
    "load_market_data_api_settings",
    "load_market_data_settings",
    "load_market_data_example_defaults",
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


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, Mapping):
        return ",".join(f"{key}={value}" for key, value in value.items())
    return str(value)


def load_market_data_example_defaults() -> dict[str, str]:
    """Return default environment values for the Market Data service."""

    root_dir = Path(__file__).resolve().parents[2]
    example_path = root_dir / "config" / "market_data_service.env.example"
    if example_path.exists():
        return _parse_env_file(example_path)

    api_defaults = MarketDataApiSettings()
    service_defaults = MarketDataServiceSettings()
    persistence_defaults = service_defaults.persistence

    baseline: dict[str, object] = {
        "MARKET_DATA_APP_NAME": api_defaults.app_name,
        "MARKET_DATA_APP_VERSION": api_defaults.version,
        "MARKET_DATA_APP_DEBUG": api_defaults.debug,
        "MARKET_DATA_DOCS_URL": api_defaults.docs_url,
        "MARKET_DATA_REDOC_URL": api_defaults.redoc_url,
        "MARKET_DATA_OPENAPI_URL": api_defaults.openapi_url,
        "MARKET_DATA_REQUEST_ID_HEADER": api_defaults.request_id_header,
        "MARKET_DATA_DEFAULT_TIMEFRAME": api_defaults.default_timeframe,
        "MARKET_DATA_CORS_ENABLED": api_defaults.cors_enabled,
        "MARKET_DATA_CORS_ALLOW_ORIGINS": api_defaults.cors_allow_origins,
        "MARKET_DATA_CORS_ALLOW_METHODS": api_defaults.cors_allow_methods,
        "MARKET_DATA_CORS_ALLOW_HEADERS": api_defaults.cors_allow_headers,
        "MARKET_DATA_REDIS_DOM_CHANNEL": service_defaults.redis_dom_channel,
        "MARKET_DATA_REDIS_TICKER_CHANNEL": service_defaults.redis_ticker_channel,
        "MARKET_DATA_REDIS_BAR_CHANNEL": service_defaults.redis_bar_channel,
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": service_defaults.redis_channel_prefix,
        "MARKET_DATA_DEFAULT_DEPTH_ROWS": service_defaults.default_depth_rows,
        "MARKET_DATA_DOM_THROTTLE_SECONDS": service_defaults.dom_throttle_seconds,
        "MARKET_DATA_PRICE_THROTTLE_SECONDS": service_defaults.price_throttle_seconds,
        "MARKET_DATA_BAR_THROTTLE_SECONDS": service_defaults.bar_throttle_seconds,
        "MARKET_DATA_AUTO_RESTART": service_defaults.auto_restart,
        "MARKET_DATA_RESTART_DELAY_SECONDS": service_defaults.restart_delay_seconds,
        "MARKET_DATA_DEFAULT_BAR_SIZE": service_defaults.default_bar_size,
        "MARKET_DATA_DEFAULT_BAR_DURATION": service_defaults.default_bar_duration,
        "MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW": service_defaults.default_bar_what_to_show,
        "MARKET_DATA_DEFAULT_BAR_USE_RTH": service_defaults.default_bar_use_rth,
        "MARKET_DATA_DEFAULT_STOCK_EXCHANGE": service_defaults.default_stock_exchange,
        "MARKET_DATA_DEFAULT_STOCK_CURRENCY": service_defaults.default_stock_currency,
        "MARKET_DATA_DEFAULT_FOREX_EXCHANGE": service_defaults.default_forex_exchange,
        "MARKET_DATA_DEFAULT_FOREX_CURRENCY": service_defaults.default_forex_currency,
        "MARKET_DATA_DEFAULT_FUTURE_EXCHANGE": service_defaults.default_future_exchange,
        "MARKET_DATA_DEFAULT_FUTURE_CURRENCY": service_defaults.default_future_currency,
        "MARKET_DATA_DEFAULT_INDEX_EXCHANGE": service_defaults.default_index_exchange,
        "MARKET_DATA_DEFAULT_INDEX_CURRENCY": service_defaults.default_index_currency,
        "MARKET_DATA_PERSISTENCE_ENABLED": persistence_defaults.enabled,
        "MARKET_DATA_PERSISTENCE_BASE_PATH": persistence_defaults.base_path,
        "MARKET_DATA_PERSISTENCE_BARS_SUBDIR": persistence_defaults.bars_subdirectory,
        "MARKET_DATA_PERSISTENCE_DOM_SUBDIR": persistence_defaults.dom_subdirectory,
        "MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS": (
            persistence_defaults.flush_interval_seconds
        ),
        "MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE": persistence_defaults.max_batch_size,
        "MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE": persistence_defaults.max_queue_size,
        "MARKET_DATA_SERVICE_REGISTRY_ENABLED": api_defaults.service_registry_enabled,
        "MARKET_DATA_SERVICE_REGISTRY_NAME": api_defaults.service_registry_name,
        "MARKET_DATA_SERVICE_REGISTRY_SCHEME": api_defaults.service_registry_scheme,
        "MARKET_DATA_SERVICE_REGISTRY_HOST": api_defaults.service_registry_host,
        "MARKET_DATA_SERVICE_REGISTRY_PORT": api_defaults.service_registry_port,
        "MARKET_DATA_SERVICE_REGISTRY_URL": api_defaults.service_registry_url,
        "MARKET_DATA_SERVICE_REGISTRY_KEY": api_defaults.service_registry_key,
        "MARKET_DATA_SERVICE_REGISTRY_HEARTBEAT": api_defaults.service_registry_heartbeat,
    }

    if service_defaults.price_normalization_rules:
        baseline["MARKET_DATA_PRICE_NORMALIZATION_RULES"] = ",".join(
            f"{symbol}={scale}"
            for symbol, scale in service_defaults.price_normalization_rules.items()
        )

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def _parse_price_normalization_rules(
    raw: str | None, *, default: Mapping[str, float]
) -> Mapping[str, float]:
    if raw is None or not raw.strip():
        return dict(default)

    parsed: dict[str, float] = dict(default)
    pairs = [segment.strip() for segment in raw.split(",") if segment.strip()]
    for pair in pairs:
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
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
class MarketDataPersistenceSettings:
    """Configuration options controlling Parquet persistence."""

    enabled: bool = True
    base_path: str = "data/market-data"
    bars_subdirectory: str | None = None
    dom_subdirectory: str = "dom"
    dom_metrics_subdirectory: str = "dom_metrics"
    flush_interval_seconds: float = 5.0
    max_batch_size: int = 200
    max_queue_size: int = 1000
    bar_partition_columns: tuple[str, ...] = ("symbol", "date")
    dom_partition_columns: tuple[str, ...] = ("symbol", "date")
    dom_metrics_partition_columns: tuple[str, ...] = ("symbol", "date")


@dataclass(slots=True, frozen=True)
class MarketDataServiceSettings:
    """Runtime configuration for market data subscriptions."""

    redis_dom_channel: str = "market.dom"
    redis_ticker_channel: str = "market.ticker"
    redis_bar_channel: str = "market.bar"
    redis_channel_prefix: str = ""
    default_depth_rows: int = 10
    dom_throttle_seconds: float = 0.0
    price_throttle_seconds: float = 0.0
    bar_throttle_seconds: float = 0.0
    auto_restart: bool = True
    restart_delay_seconds: float = 3.0
    default_bar_size: str = "1 min"
    default_bar_duration: str = "1 D"
    default_bar_what_to_show: str = "TRADES"
    default_bar_use_rth: bool = True
    default_stock_exchange: str = "SMART"
    default_stock_currency: str = "USD"
    default_forex_exchange: str = "IDEALPRO"
    default_forex_currency: str = "USD"
    default_future_exchange: str = "CME"
    default_future_currency: str = "USD"
    default_index_exchange: str = "CBOE"
    default_index_currency: str = "USD"
    price_normalization_rules: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_PRICE_NORMALIZATION_RULES)
    )
    persistence: MarketDataPersistenceSettings = field(
        default_factory=MarketDataPersistenceSettings
    )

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
    enable_bars: bool = False
    depth_rows: int | None = None
    dom_channel: str | None = None
    ticker_channel: str | None = None
    bar_channel: str | None = None
    bar_timeframe: str | None = None
    dom_throttle_seconds: float | None = None
    ticker_throttle_seconds: float | None = None
    bar_throttle_seconds: float | None = None
    ticker_snapshot: bool = False
    bar_size: str | None = None
    bar_duration: str | None = None
    bar_what_to_show: str | None = None
    bar_use_rth: bool | None = None
    keep_up_to_date: bool = True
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
        return self.symbol.upper()

    def dom_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.dom_channel or settings.redis_dom_channel
        return settings.channel_name(base)

    def ticker_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.ticker_channel or settings.redis_ticker_channel
        return settings.channel_name(base)

    def bar_channel_name(self, settings: MarketDataServiceSettings) -> str:
        base = self.bar_channel or settings.redis_bar_channel
        return settings.channel_name(base)

    def dom_throttle(self, settings: MarketDataServiceSettings) -> float:
        return self.dom_throttle_seconds if self.dom_throttle_seconds is not None else settings.dom_throttle_seconds

    def price_throttle(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.ticker_throttle_seconds
            if self.ticker_throttle_seconds is not None
            else settings.price_throttle_seconds
        )

    def bar_throttle(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.bar_throttle_seconds
            if self.bar_throttle_seconds is not None
            else settings.bar_throttle_seconds
        )

    def restart_delay(self, settings: MarketDataServiceSettings) -> float:
        return (
            self.restart_delay_seconds
            if self.restart_delay_seconds is not None
            else settings.restart_delay_seconds
        )

    def should_auto_restart(self, settings: MarketDataServiceSettings) -> bool:
        return self.auto_restart if self.auto_restart is not None else settings.auto_restart

    def resolved_bar_size(self, settings: MarketDataServiceSettings) -> str:
        if self.bar_size:
            return self.bar_size

        timeframe_hint: str | None = self.bar_timeframe
        if not timeframe_hint:
            metadata = self.metadata or {}
            raw_metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
            if isinstance(raw_metadata_timeframe, str):
                timeframe_hint = raw_metadata_timeframe

        if timeframe_hint:
            try:
                normalized = _normalise_bar_timeframe(timeframe_hint)
            except ValueError:
                normalized = None
            if normalized:
                try:
                    return _bar_size_from_timeframe(normalized)
                except ValueError:
                    pass

        return settings.default_bar_size

    def resolved_bar_duration(self, settings: MarketDataServiceSettings) -> str:
        return self.bar_duration or settings.default_bar_duration

    def resolved_bar_what_to_show(self, settings: MarketDataServiceSettings) -> str:
        return self.bar_what_to_show or settings.default_bar_what_to_show

    def resolved_bar_use_rth(self, settings: MarketDataServiceSettings) -> bool:
        return self.bar_use_rth if self.bar_use_rth is not None else settings.default_bar_use_rth

    def resolved_bar_timeframe(self, settings: MarketDataServiceSettings) -> str:
        timeframe = self.bar_timeframe
        if timeframe:
            normalised = _normalise_bar_timeframe(timeframe)
            if normalised:
                return normalised
        metadata = self.metadata or {}
        metadata_timeframe = metadata.get("bar_timeframe") or metadata.get("timeframe")
        if isinstance(metadata_timeframe, str):
            try:
                return _normalise_bar_timeframe(metadata_timeframe)
            except ValueError:
                pass
        return "bar_1s"


_TIMEFRAME_ALIAS_PATTERN = re.compile(r"^\s*(?:bar_)?(?P<value>\d+)\s*(?P<unit>[a-zA-Z]+)\s*$")
_NORMALISED_TIMEFRAME_PATTERN = re.compile(r"^bar_(?P<value>\d+)(?P<unit>[smhdw])$")


def _bar_size_from_timeframe(timeframe: str) -> str:
    """Map a normalised timeframe token (``bar_5m``) to an IB bar size string."""

    match = _NORMALISED_TIMEFRAME_PATTERN.match(timeframe)
    if not match:
        raise ValueError(f"Unsupported timeframe token: {timeframe}")

    magnitude = int(match.group("value"))
    unit = match.group("unit")

    suffix_map = {
        "s": ("sec", "secs"),
        "m": ("min", "mins"),
        "h": ("hour", "hours"),
        "d": ("day", "days"),
        "w": ("week", "weeks"),
    }

    suffix_tuple = suffix_map.get(unit)
    if suffix_tuple is None:
        raise ValueError(f"Unsupported timeframe unit: {unit}")

    singular, plural = suffix_tuple
    suffix = singular if magnitude == 1 else plural
    return f"{magnitude} {suffix}"


def _normalise_bar_timeframe(value: str | None) -> str:
    if value is None:
        raise ValueError("timeframe must be provided")
    value = value.strip()
    if not value:
        raise ValueError("timeframe must be a non-empty string")
    if value.lower().startswith("bar_"):
        return value.lower()

    match = _TIMEFRAME_ALIAS_PATTERN.match(value)
    if not match:
        raise ValueError(f"Unsupported timeframe format: {value}")

    unit_alias = match.group("unit").lower()
    unit_map = {
        "s": "s",
        "sec": "s",
        "secs": "s",
        "second": "s",
        "seconds": "s",
        "m": "m",
        "min": "m",
        "mins": "m",
        "minute": "m",
        "minutes": "m",
        "h": "h",
        "hr": "h",
        "hrs": "h",
        "hour": "h",
        "hours": "h",
        "d": "d",
        "day": "d",
        "days": "d",
        "w": "w",
        "week": "w",
        "weeks": "w",
    }
    unit = unit_map.get(unit_alias)
    if unit is None:
        raise ValueError(f"Unsupported timeframe unit: {unit_alias}")

    numeric = match.group("value")
    return f"bar_{numeric}{unit}"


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
    redis_bar_channel = env.get(
        "MARKET_DATA_REDIS_BAR_CHANNEL", defaults.redis_bar_channel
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
    bar_throttle_seconds = _coerce_float(
        env.get("MARKET_DATA_BAR_THROTTLE_SECONDS"),
        default=defaults.bar_throttle_seconds,
    )
    auto_restart = _coerce_bool(
        env.get("MARKET_DATA_AUTO_RESTART"), default=defaults.auto_restart
    )
    restart_delay_seconds = _coerce_float(
        env.get("MARKET_DATA_RESTART_DELAY_SECONDS"),
        default=defaults.restart_delay_seconds,
    )
    default_bar_size = env.get(
        "MARKET_DATA_DEFAULT_BAR_SIZE", defaults.default_bar_size
    )
    default_bar_duration = env.get(
        "MARKET_DATA_DEFAULT_BAR_DURATION", defaults.default_bar_duration
    )
    default_bar_what_to_show = env.get(
        "MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW", defaults.default_bar_what_to_show
    )
    default_bar_use_rth = _coerce_bool(
        env.get("MARKET_DATA_DEFAULT_BAR_USE_RTH"),
        default=defaults.default_bar_use_rth,
    )

    default_stock_exchange = env.get(
        "MARKET_DATA_DEFAULT_STOCK_EXCHANGE", defaults.default_stock_exchange
    )
    default_stock_currency = env.get(
        "MARKET_DATA_DEFAULT_STOCK_CURRENCY", defaults.default_stock_currency
    )
    default_forex_exchange = env.get(
        "MARKET_DATA_DEFAULT_FOREX_EXCHANGE", defaults.default_forex_exchange
    )
    default_forex_currency = env.get(
        "MARKET_DATA_DEFAULT_FOREX_CURRENCY", defaults.default_forex_currency
    )
    default_future_exchange = env.get(
        "MARKET_DATA_DEFAULT_FUTURE_EXCHANGE", defaults.default_future_exchange
    )
    default_future_currency = env.get(
        "MARKET_DATA_DEFAULT_FUTURE_CURRENCY", defaults.default_future_currency
    )
    default_index_exchange = env.get(
        "MARKET_DATA_DEFAULT_INDEX_EXCHANGE", defaults.default_index_exchange
    )
    default_index_currency = env.get(
        "MARKET_DATA_DEFAULT_INDEX_CURRENCY", defaults.default_index_currency
    )

    persistence_defaults = defaults.persistence
    persistence_enabled = _coerce_bool(
        env.get("MARKET_DATA_PERSISTENCE_ENABLED"), default=persistence_defaults.enabled
    )
    persistence_base_path = env.get(
        "MARKET_DATA_PERSISTENCE_BASE_PATH", persistence_defaults.base_path
    )
    persistence_bars_subdir = env.get(
        "MARKET_DATA_PERSISTENCE_BARS_SUBDIR", persistence_defaults.bars_subdirectory
    )
    if persistence_bars_subdir is not None:
        persistence_bars_subdir = persistence_bars_subdir.strip() or None
    persistence_dom_subdir = env.get(
        "MARKET_DATA_PERSISTENCE_DOM_SUBDIR", persistence_defaults.dom_subdirectory
    )
    persistence_flush = _coerce_float(
        env.get("MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS"),
        default=persistence_defaults.flush_interval_seconds,
    )
    persistence_batch = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE"),
        default=persistence_defaults.max_batch_size,
    )
    persistence_queue = _coerce_int(
        env.get("MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE"),
        default=persistence_defaults.max_queue_size,
    )

    normalization_rules = _parse_price_normalization_rules(
        env.get("MARKET_DATA_PRICE_NORMALIZATION_RULES"),
        default=defaults.price_normalization_rules,
    )

    persistence_settings = MarketDataPersistenceSettings(
        enabled=persistence_enabled,
        base_path=persistence_base_path,
        bars_subdirectory=persistence_bars_subdir,
        dom_subdirectory=persistence_dom_subdir,
        flush_interval_seconds=persistence_flush,
        max_batch_size=persistence_batch,
        max_queue_size=persistence_queue,
        bar_partition_columns=persistence_defaults.bar_partition_columns,
        dom_partition_columns=persistence_defaults.dom_partition_columns,
    )

    return MarketDataServiceSettings(
        redis_dom_channel=redis_dom_channel,
        redis_ticker_channel=redis_ticker_channel,
        redis_bar_channel=redis_bar_channel,
        redis_channel_prefix=redis_channel_prefix,
        default_depth_rows=default_depth_rows,
        dom_throttle_seconds=dom_throttle_seconds,
        price_throttle_seconds=price_throttle_seconds,
        bar_throttle_seconds=bar_throttle_seconds,
        auto_restart=auto_restart,
        restart_delay_seconds=restart_delay_seconds,
        default_bar_size=default_bar_size,
        default_bar_duration=default_bar_duration,
        default_bar_what_to_show=default_bar_what_to_show,
        default_bar_use_rth=default_bar_use_rth,
        default_stock_exchange=default_stock_exchange,
        default_stock_currency=default_stock_currency,
        default_forex_exchange=default_forex_exchange,
        default_forex_currency=default_forex_currency,
        default_future_exchange=default_future_exchange,
        default_future_currency=default_future_currency,
        default_index_exchange=default_index_exchange,
        default_index_currency=default_index_currency,
        price_normalization_rules=normalization_rules,
        persistence=persistence_settings,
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
