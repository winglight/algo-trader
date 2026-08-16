"""Configuration helpers for the Risk service application."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Tuple

from ati_shared_sdk.common.pricing_defaults import DEFAULT_PRICE_NORMALIZATION_RULES
from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.common.service_channels import resolve_market_data_channels, resolve_orders_channels

__all__ = [
    "RiskServiceSettings",
    "load_risk_service_settings",
    "load_risk_example_defaults",
]


_RISK_ENV_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "risk_service.env.example"
)


@dataclass(slots=True, frozen=True)
class RiskServiceSettings:
    """Runtime configuration for the Risk FastAPI service."""

    app_name: str = "Risk Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = False
    cors_allow_origins: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_methods: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_headers: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    request_id_header: str = "X-Request-ID"
    alerts_channel: str = "risk.alert"
    metrics_channel: str = "risk.metric"
    exit_summary_channel: str = "risk.exit.summary"
    publish_metrics: bool = True
    event_history_limit: int = 200
    performance_metric_keys: Tuple[str, ...] = ("unrealized_pnl", "realized_pnl")
    service_registry_enabled: bool = True
    service_registry_name: str = "risk"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8103
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    orders_service_name: str = "orders"
    sim_service_name: str = "simulation"
    market_data_service_name: str = "market-data"
    account_service_name: str = "account"
    market_data_channel_prefix: str | None = ""
    market_data_dom_channel: str | None = "market.dom"
    market_data_ticker_channel: str | None = "market.ticker"
    market_data_latest_price_channel: str | None = "market.price.latest"
    market_data_ticker_pattern_enabled: bool = True
    market_data_bar_channel: str | None = "market.bar"
    market_data_rest_base_url: str | None = "http://127.0.0.1:8102"
    market_data_rest_timeout: float = 5.0
    market_data_rest_instruments: Tuple[Tuple[str, str | None], ...] = tuple()
    market_data_dom_throttle_seconds: float | None = None
    market_data_ticker_throttle_seconds: float | None = None
    market_data_bar_throttle_seconds: float | None = None
    market_data_retry_interval_seconds: float | None = 5.0
    market_data_health_check_interval_seconds: float | None = 30.0
    orders_channel_prefix: str | None = ""
    orders_status_channel: str | None = "orders.status"
    orders_fill_channel: str | None = "orders.fill"
    # Position-to-SPEC attribution is part of exit safety.  The Risk container
    # must be able to query filled orders even while Redis discovery is
    # recovering, so use the compose service address as its primary endpoint.
    orders_rest_base_url: str | None = "http://orders-service:8101"
    orders_rest_timeout: float = 10.0
    account_rest_base_url: str | None = None
    account_rest_timeout: float = 5.0
    sim_rest_base_url: str | None = "http://127.0.0.1:8111"
    sim_rest_timeout: float = 5.0
    sim_service_enabled: bool = False
    sim_service_dry_run: bool = True
    account_channel_prefix: str = ""
    account_positions_channel: str = "account.positions"
    account_snapshots_channel: str = "account.snapshots"
    orders_poll_interval_seconds: float = 10.0
    market_timezone: str = "America/New_York"
    exit_position_epsilon: float = 1e-4
    exit_order_guard_seconds: float = 30.0
    exit_order_guard_stale_seconds: float = 300.0
    spec_take_profit_order_min_interval_seconds: float = 15.0
    spec_take_profit_order_min_delta: float = 0.25
    alert_dedup_seconds: float = 180.0
    price_ticker_stale_seconds: float | None = 60.0
    price_account_stale_seconds: float | None = 60.0
    position_snapshot_stale_seconds: float | None = 120.0
    position_snapshot_recovery_cooldown_seconds: float = 15.0
    position_snapshot_restart_cooldown_seconds: float = 300.0
    position_snapshot_restart_url: str | None = (
        "http://service-watchdog:8110/watchdog/actions/services/risk/restart"
    )
    disabled_symbols: Tuple[str, ...] = ("IBKR",)
    price_normalization_rules: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_PRICE_NORMALIZATION_RULES)
    )


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_optional_float(value: str | None, *, default: float | None) -> float | None:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _resolve_optional_str(
    *candidates: str | None, default: str | None
) -> str | None:
    """Return the first non-empty string from candidates or the default."""

    saw_blank = False
    for candidate in candidates:
        if candidate is None:
            continue
        text = candidate.strip()
        if text:
            return text
        saw_blank = True
    if saw_blank:
        return default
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


@lru_cache()
def _load_risk_env_defaults() -> Mapping[str, str]:
    if _RISK_ENV_PATH.exists():
        return parse_env_file(_RISK_ENV_PATH)

    defaults = RiskServiceSettings()
    baseline: dict[str, object] = {
        "RISK_APP_NAME": defaults.app_name,
        "RISK_APP_VERSION": defaults.version,
        "RISK_APP_DEBUG": defaults.debug,
        "RISK_DOCS_URL": defaults.docs_url,
        "RISK_REDOC_URL": defaults.redoc_url,
        "RISK_OPENAPI_URL": defaults.openapi_url,
        "RISK_CORS_ENABLED": defaults.cors_enabled,
        "RISK_CORS_ALLOW_ORIGINS": defaults.cors_allow_origins,
        "RISK_CORS_ALLOW_METHODS": defaults.cors_allow_methods,
        "RISK_CORS_ALLOW_HEADERS": defaults.cors_allow_headers,
        "RISK_REQUEST_ID_HEADER": defaults.request_id_header,
        "RISK_ALERTS_CHANNEL": defaults.alerts_channel,
        "RISK_METRICS_CHANNEL": defaults.metrics_channel,
        "RISK_EXIT_SUMMARY_CHANNEL": defaults.exit_summary_channel,
        "RISK_PUBLISH_METRICS": defaults.publish_metrics,
        "RISK_EVENT_HISTORY_LIMIT": defaults.event_history_limit,
        "RISK_PERFORMANCE_METRICS": defaults.performance_metric_keys,
        "RISK_MARKET_DATA_DOM_THROTTLE_SECONDS": defaults.market_data_dom_throttle_seconds,
        "RISK_MARKET_DATA_TICKER_THROTTLE_SECONDS": (
            defaults.market_data_ticker_throttle_seconds
        ),
        "RISK_MARKET_DATA_TICKER_PATTERN_ENABLED": (
            defaults.market_data_ticker_pattern_enabled
        ),
        "RISK_MARKET_DATA_BAR_THROTTLE_SECONDS": defaults.market_data_bar_throttle_seconds,
        "RISK_MARKET_DATA_RETRY_INTERVAL": defaults.market_data_retry_interval_seconds,
        "RISK_MARKET_DATA_HEALTH_CHECK_INTERVAL": (
            defaults.market_data_health_check_interval_seconds
        ),
        "RISK_PRICE_TICKER_STALE_SECONDS": defaults.price_ticker_stale_seconds,
        "RISK_PRICE_ACCOUNT_STALE_SECONDS": defaults.price_account_stale_seconds,
        "RISK_POSITION_SNAPSHOT_STALE_SECONDS": defaults.position_snapshot_stale_seconds,
        "RISK_POSITION_SNAPSHOT_RECOVERY_COOLDOWN_SECONDS": (
            defaults.position_snapshot_recovery_cooldown_seconds
        ),
        "RISK_POSITION_SNAPSHOT_RESTART_COOLDOWN_SECONDS": (
            defaults.position_snapshot_restart_cooldown_seconds
        ),
        "RISK_POSITION_SNAPSHOT_RESTART_URL": (
            defaults.position_snapshot_restart_url or ""
        ),
        "RISK_DISABLED_SYMBOLS": defaults.disabled_symbols,
        "RISK_MARKET_DATA_BASE_URL": defaults.market_data_rest_base_url,
        "RISK_EXIT_POSITION_EPSILON": defaults.exit_position_epsilon,
        "RISK_EXIT_ORDER_GUARD_SECONDS": defaults.exit_order_guard_seconds,
        "RISK_EXIT_ORDER_GUARD_STALE_SECONDS": defaults.exit_order_guard_stale_seconds,
        "RISK_SPEC_TAKE_PROFIT_ORDER_MIN_INTERVAL_SECONDS": (
            defaults.spec_take_profit_order_min_interval_seconds
        ),
        "RISK_SPEC_TAKE_PROFIT_ORDER_MIN_DELTA": defaults.spec_take_profit_order_min_delta,
        "RISK_ALERT_DEDUP_SECONDS": defaults.alert_dedup_seconds,
        "RISK_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "RISK_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "RISK_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "RISK_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "RISK_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "RISK_SERVICE_REGISTRY_URL": defaults.service_registry_url,
        "RISK_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "RISK_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "RISK_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": defaults.service_registry_registration_attempts,
        "RISK_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode,
        "RISK_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container,
        "RISK_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host,
        "RISK_SERVICE_DISCOVERY_ENABLED": defaults.service_discovery_enabled,
        "RISK_SERVICE_DISCOVERY_REGISTRY_KEY": (
            defaults.service_discovery_registry_key
        ),
        "RISK_ORDERS_SERVICE_NAME": defaults.orders_service_name,
        "RISK_SIM_SERVICE_NAME": defaults.sim_service_name,
        "RISK_MARKET_DATA_SERVICE_NAME": defaults.market_data_service_name,
        "RISK_ACCOUNT_SERVICE_NAME": defaults.account_service_name,
        "RISK_ACCOUNT_BASE_URL": defaults.account_rest_base_url,
        "RISK_ACCOUNT_TIMEOUT": defaults.account_rest_timeout,
        "RISK_SIM_BASE_URL": defaults.sim_rest_base_url,
        "RISK_SIM_TIMEOUT": defaults.sim_rest_timeout,
        "SIM_SERVICE_ENABLED": defaults.sim_service_enabled,
        "SIM_SERVICE_DRY_RUN": defaults.sim_service_dry_run,
    }

    if defaults.market_data_rest_instruments:
        baseline["RISK_MARKET_DATA_SYMBOLS"] = ",".join(
            f"{symbol}:{timeframe}" if timeframe else symbol
            for symbol, timeframe in defaults.market_data_rest_instruments
        )
    else:
        baseline["RISK_MARKET_DATA_SYMBOLS"] = ""

    if defaults.price_normalization_rules:
        baseline["RISK_PRICE_NORMALIZATION_RULES"] = ",".join(
            f"{symbol}={scale}" for symbol, scale in defaults.price_normalization_rules.items()
        )

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def load_risk_example_defaults() -> dict[str, str]:
    """Return default environment values for the Risk service."""

    return dict(_load_risk_env_defaults())


def _parse_symbol_timeframes(value: str | None) -> Tuple[Tuple[str, str | None], ...]:
    if not value:
        return tuple()

    parsed: list[Tuple[str, str | None]] = []
    for segment in value.split(","):
        token = segment.strip()
        if not token:
            continue
        if ":" in token:
            symbol_raw, timeframe_raw = token.split(":", 1)
            symbol = symbol_raw.strip().upper()
            timeframe = timeframe_raw.strip() or None
        else:
            symbol = token.strip().upper()
            timeframe = None
        if symbol:
            parsed.append((symbol, timeframe))
    return tuple(parsed)


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    normalised: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        normalised[key] = value if isinstance(value, str) else str(value)
    return normalised


def _resolve_account_channels(env: Mapping[str, str]) -> dict[str, str]:
    defaults = RiskServiceSettings()

    def _pick(key: str, fallback: str) -> str:
        value = env.get(key)
        if value is None or str(value).strip() == "":
            return fallback
        return str(value)

    return {
        "ACCOUNT_REDIS_CHANNEL_PREFIX": _pick(
            "ACCOUNT_REDIS_CHANNEL_PREFIX", defaults.account_channel_prefix
        ),
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL": _pick(
            "ACCOUNT_REDIS_ACCOUNT_CHANNEL", defaults.account_snapshots_channel
        ),
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": _pick(
            "ACCOUNT_REDIS_POSITIONS_CHANNEL", defaults.account_positions_channel
        ),
    }


def _build_risk_env(env: Mapping[str, object] | None) -> dict[str, str]:
    baseline = load_risk_example_defaults()
    explicit_env = _normalise_env(env)

    helper_env = dict(baseline)
    helper_env.update(explicit_env)

    merged: dict[str, str] = dict(baseline)
    market_channels = resolve_market_data_channels(helper_env)
    merged.update(market_channels)

    orders_channels = resolve_orders_channels(helper_env)
    merged.update(orders_channels)
    merged["RISK_ORDERS_CHANNEL_PREFIX"] = orders_channels[
        "ORDERS_REDIS_CHANNEL_PREFIX"
    ]
    merged["RISK_ORDERS_STATUS_CHANNEL"] = orders_channels[
        "ORDERS_REDIS_STATUS_CHANNEL"
    ]
    merged["RISK_ORDERS_FILL_CHANNEL"] = orders_channels[
        "ORDERS_REDIS_FILL_CHANNEL"
    ]

    account_channels = _resolve_account_channels(helper_env)
    merged.update(account_channels)

    merged.update(explicit_env)
    return merged


def load_risk_service_settings(env: Mapping[str, object] | None = None) -> RiskServiceSettings:
    """Load :class:`RiskServiceSettings` from environment variables."""

    env_map = _build_risk_env(env)
    defaults = RiskServiceSettings()

    app_name = env_map.get("RISK_APP_NAME", defaults.app_name)
    version = env_map.get("RISK_APP_VERSION", defaults.version)
    debug = _coerce_bool(env_map.get("RISK_APP_DEBUG"), default=defaults.debug)

    docs_url = env_map.get("RISK_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env_map.get("RISK_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env_map.get("RISK_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = _coerce_bool(
        env_map.get("RISK_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = (
        _split_env_list(env_map.get("RISK_CORS_ALLOW_ORIGINS"))
        or defaults.cors_allow_origins
    )
    cors_allow_methods = (
        _split_env_list(env_map.get("RISK_CORS_ALLOW_METHODS"))
        or defaults.cors_allow_methods
    )
    cors_allow_headers = (
        _split_env_list(env_map.get("RISK_CORS_ALLOW_HEADERS"))
        or defaults.cors_allow_headers
    )

    alerts_channel = env_map.get("RISK_ALERTS_CHANNEL", defaults.alerts_channel)
    metrics_channel = env_map.get("RISK_METRICS_CHANNEL", defaults.metrics_channel)
    exit_summary_channel = env_map.get(
        "RISK_EXIT_SUMMARY_CHANNEL", defaults.exit_summary_channel
    )
    publish_metrics = _coerce_bool(
        env_map.get("RISK_PUBLISH_METRICS"), default=defaults.publish_metrics
    )
    history_limit = int(
        env_map.get("RISK_EVENT_HISTORY_LIMIT", defaults.event_history_limit)
    )
    performance_metric_keys = tuple(
        key
        for key in _split_env_list(env_map.get("RISK_PERFORMANCE_METRICS"))
        or defaults.performance_metric_keys
    )
    market_data_channel_prefix = _resolve_optional_str(
        env_map.get("MARKET_DATA_REDIS_CHANNEL_PREFIX"),
        default=defaults.market_data_channel_prefix,
    )
    market_data_dom_channel = _resolve_optional_str(
        env_map.get("MARKET_DATA_REDIS_DOM_CHANNEL"),
        default=defaults.market_data_dom_channel,
    )
    market_data_ticker_channel = _resolve_optional_str(
        env_map.get("MARKET_DATA_REDIS_TICKER_CHANNEL"),
        default=defaults.market_data_ticker_channel,
    )
    market_data_latest_price_channel = _resolve_optional_str(
        env_map.get("MARKET_DATA_REDIS_LATEST_PRICE_CHANNEL"),
        default=defaults.market_data_latest_price_channel,
    )
    market_data_ticker_pattern_enabled = _coerce_bool(
        env_map.get("RISK_MARKET_DATA_TICKER_PATTERN_ENABLED"),
        default=defaults.market_data_ticker_pattern_enabled,
    )
    market_data_bar_channel = _resolve_optional_str(
        env_map.get("MARKET_DATA_REDIS_BAR_CHANNEL"),
        default=defaults.market_data_bar_channel,
    )
    market_data_rest_base_url_raw = _resolve_optional_str(
        env_map.get("RISK_MARKET_DATA_BASE_URL"),
        default=defaults.market_data_rest_base_url,
    )
    market_data_rest_base_url = (
        market_data_rest_base_url_raw.rstrip("/") if market_data_rest_base_url_raw else None
    )
    market_data_rest_timeout_raw = env_map.get("RISK_MARKET_DATA_TIMEOUT")
    market_data_rest_timeout = _coerce_optional_float(
        market_data_rest_timeout_raw,
        default=defaults.market_data_rest_timeout,
    )
    if market_data_rest_timeout is None:
        market_data_rest_timeout = defaults.market_data_rest_timeout
    market_data_rest_instruments = (
        _parse_symbol_timeframes(env_map.get("RISK_MARKET_DATA_SYMBOLS"))
        or defaults.market_data_rest_instruments
    )
    dom_throttle_seconds = _coerce_optional_float(
        env_map.get("RISK_MARKET_DATA_DOM_THROTTLE_SECONDS"),
        default=defaults.market_data_dom_throttle_seconds,
    )
    ticker_throttle_seconds = _coerce_optional_float(
        env_map.get("RISK_MARKET_DATA_TICKER_THROTTLE_SECONDS"),
        default=defaults.market_data_ticker_throttle_seconds,
    )
    bar_throttle_seconds = _coerce_optional_float(
        env_map.get("RISK_MARKET_DATA_BAR_THROTTLE_SECONDS"),
        default=defaults.market_data_bar_throttle_seconds,
    )
    retry_interval = _coerce_optional_float(
        env_map.get("RISK_MARKET_DATA_RETRY_INTERVAL"),
        default=defaults.market_data_retry_interval_seconds,
    )
    health_check_interval = _coerce_optional_float(
        env_map.get("RISK_MARKET_DATA_HEALTH_CHECK_INTERVAL"),
        default=defaults.market_data_health_check_interval_seconds,
    )
    orders_channel_prefix = _resolve_optional_str(
        env_map.get("RISK_ORDERS_CHANNEL_PREFIX"),
        env_map.get("ORDERS_REDIS_CHANNEL_PREFIX"),
        default=defaults.orders_channel_prefix,
    )
    orders_status_channel = _resolve_optional_str(
        env_map.get("RISK_ORDERS_STATUS_CHANNEL"),
        env_map.get("ORDERS_REDIS_STATUS_CHANNEL"),
        default=defaults.orders_status_channel,
    )
    orders_fill_channel = _resolve_optional_str(
        env_map.get("RISK_ORDERS_FILL_CHANNEL"),
        env_map.get("ORDERS_REDIS_FILL_CHANNEL"),
        default=defaults.orders_fill_channel,
    )
    orders_rest_base_url_raw = _resolve_optional_str(
        env_map.get("RISK_ORDERS_BASE_URL"),
        env_map.get("ORDERS_SERVICE_URL"),
        default=defaults.orders_rest_base_url,
    )
    orders_rest_base_url = (
        orders_rest_base_url_raw.rstrip("/") if orders_rest_base_url_raw else None
    )
    orders_rest_timeout_raw = env_map.get("RISK_ORDERS_TIMEOUT")
    orders_rest_timeout = _coerce_optional_float(
        orders_rest_timeout_raw,
        default=defaults.orders_rest_timeout,
    )
    if orders_rest_timeout is None:
        orders_rest_timeout = defaults.orders_rest_timeout
    sim_rest_base_url_raw = _resolve_optional_str(
        env_map.get("RISK_SIM_BASE_URL"),
        default=defaults.sim_rest_base_url,
    )
    sim_rest_base_url = sim_rest_base_url_raw.rstrip("/") if sim_rest_base_url_raw else None
    sim_rest_timeout = _coerce_optional_float(
        env_map.get("RISK_SIM_TIMEOUT"),
        default=defaults.sim_rest_timeout,
    )
    if sim_rest_timeout is None:
        sim_rest_timeout = defaults.sim_rest_timeout
    sim_service_enabled = _coerce_bool(
        env_map.get("SIM_SERVICE_ENABLED"),
        default=defaults.sim_service_enabled,
    )
    sim_service_dry_run = _coerce_bool(
        env_map.get("SIM_SERVICE_DRY_RUN"),
        default=defaults.sim_service_dry_run,
    )
    account_channel_prefix = env_map.get(
        "ACCOUNT_REDIS_CHANNEL_PREFIX", defaults.account_channel_prefix
    )
    account_positions_channel = env_map.get(
        "ACCOUNT_REDIS_POSITIONS_CHANNEL", defaults.account_positions_channel
    )
    account_snapshots_channel = env_map.get(
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL", defaults.account_snapshots_channel
    )
    price_normalization_rules = _parse_price_normalization_rules(
        env_map.get("RISK_PRICE_NORMALIZATION_RULES"),
        default=defaults.price_normalization_rules,
    )
    service_discovery_enabled = _coerce_bool(
        env_map.get("RISK_SERVICE_DISCOVERY_ENABLED"),
        default=defaults.service_discovery_enabled,
    )
    service_discovery_registry_key = env_map.get(
        "RISK_SERVICE_DISCOVERY_REGISTRY_KEY",
        defaults.service_discovery_registry_key,
    )
    orders_service_name = env_map.get(
        "RISK_ORDERS_SERVICE_NAME", defaults.orders_service_name
    )
    sim_service_name = env_map.get(
        "RISK_SIM_SERVICE_NAME", defaults.sim_service_name
    )
    market_data_service_name = env_map.get(
        "RISK_MARKET_DATA_SERVICE_NAME", defaults.market_data_service_name
    )
    account_service_name = env_map.get(
        "RISK_ACCOUNT_SERVICE_NAME", defaults.account_service_name
    )
    account_rest_base_url = (
        env_map.get("RISK_ACCOUNT_BASE_URL")
        or env_map.get("RISK_ACCOUNT_REST_BASE_URL")
        or env_map.get("ACCOUNT_SERVICE_URL")
        or defaults.account_rest_base_url
    )
    account_rest_timeout = _coerce_optional_float(
        env_map.get("RISK_ACCOUNT_TIMEOUT"),
        default=defaults.account_rest_timeout,
    ) or defaults.account_rest_timeout

    orders_poll_interval_raw = env_map.get("RISK_ORDERS_POLL_INTERVAL")
    orders_poll_interval = _coerce_optional_float(
        orders_poll_interval_raw, default=defaults.orders_poll_interval_seconds
    ) or defaults.orders_poll_interval_seconds
    market_timezone = env_map.get(
        "STRATEGY_MARKET_TIMEZONE",
        env_map.get("RISK_MARKET_TIMEZONE", defaults.market_timezone),
    ) or defaults.market_timezone
    exit_position_epsilon = _coerce_optional_float(
        env_map.get("RISK_EXIT_POSITION_EPSILON"),
        default=defaults.exit_position_epsilon,
    )
    if exit_position_epsilon is None or exit_position_epsilon <= 0:
        exit_position_epsilon = defaults.exit_position_epsilon
    exit_order_guard_seconds = _coerce_optional_float(
        env_map.get("RISK_EXIT_ORDER_GUARD_SECONDS"),
        default=defaults.exit_order_guard_seconds,
    )
    if exit_order_guard_seconds is None or exit_order_guard_seconds <= 0:
        exit_order_guard_seconds = defaults.exit_order_guard_seconds
    exit_order_guard_stale_seconds = _coerce_optional_float(
        env_map.get("RISK_EXIT_ORDER_GUARD_STALE_SECONDS"),
        default=defaults.exit_order_guard_stale_seconds,
    )
    if exit_order_guard_stale_seconds is None:
        exit_order_guard_stale_seconds = defaults.exit_order_guard_stale_seconds
    exit_order_guard_stale_seconds = max(
        exit_order_guard_seconds,
        exit_order_guard_stale_seconds,
    )
    spec_take_profit_order_min_interval_seconds = _coerce_optional_float(
        env_map.get("RISK_SPEC_TAKE_PROFIT_ORDER_MIN_INTERVAL_SECONDS"),
        default=defaults.spec_take_profit_order_min_interval_seconds,
    )
    if (
        spec_take_profit_order_min_interval_seconds is None
        or spec_take_profit_order_min_interval_seconds <= 0
    ):
        spec_take_profit_order_min_interval_seconds = (
            defaults.spec_take_profit_order_min_interval_seconds
        )
    spec_take_profit_order_min_delta = _coerce_optional_float(
        env_map.get("RISK_SPEC_TAKE_PROFIT_ORDER_MIN_DELTA"),
        default=defaults.spec_take_profit_order_min_delta,
    )
    if spec_take_profit_order_min_delta is None or spec_take_profit_order_min_delta < 0:
        spec_take_profit_order_min_delta = defaults.spec_take_profit_order_min_delta
    alert_dedup_seconds = _coerce_optional_float(
        env_map.get("RISK_ALERT_DEDUP_SECONDS"),
        default=defaults.alert_dedup_seconds,
    )
    if alert_dedup_seconds is None or alert_dedup_seconds <= 0:
        alert_dedup_seconds = defaults.alert_dedup_seconds
    price_ticker_stale_seconds = _coerce_optional_float(
        env_map.get("RISK_PRICE_TICKER_STALE_SECONDS"),
        default=defaults.price_ticker_stale_seconds,
    )
    if price_ticker_stale_seconds is not None and price_ticker_stale_seconds <= 0:
        price_ticker_stale_seconds = None
    price_account_stale_seconds = _coerce_optional_float(
        env_map.get("RISK_PRICE_ACCOUNT_STALE_SECONDS"),
        default=defaults.price_account_stale_seconds,
    )
    if price_account_stale_seconds is not None and price_account_stale_seconds <= 0:
        price_account_stale_seconds = None
    position_snapshot_stale_seconds = _coerce_optional_float(
        env_map.get("RISK_POSITION_SNAPSHOT_STALE_SECONDS"),
        default=defaults.position_snapshot_stale_seconds,
    )
    if (
        position_snapshot_stale_seconds is not None
        and position_snapshot_stale_seconds <= 0
    ):
        position_snapshot_stale_seconds = None
    position_snapshot_recovery_cooldown_seconds = _coerce_optional_float(
        env_map.get("RISK_POSITION_SNAPSHOT_RECOVERY_COOLDOWN_SECONDS"),
        default=defaults.position_snapshot_recovery_cooldown_seconds,
    )
    if (
        position_snapshot_recovery_cooldown_seconds is None
        or position_snapshot_recovery_cooldown_seconds < 0
    ):
        position_snapshot_recovery_cooldown_seconds = (
            defaults.position_snapshot_recovery_cooldown_seconds
        )
    position_snapshot_restart_cooldown_seconds = _coerce_optional_float(
        env_map.get("RISK_POSITION_SNAPSHOT_RESTART_COOLDOWN_SECONDS"),
        default=defaults.position_snapshot_restart_cooldown_seconds,
    )
    if (
        position_snapshot_restart_cooldown_seconds is None
        or position_snapshot_restart_cooldown_seconds < 0
    ):
        position_snapshot_restart_cooldown_seconds = (
            defaults.position_snapshot_restart_cooldown_seconds
        )
    position_snapshot_restart_url = _resolve_optional_str(
        env_map.get("RISK_POSITION_SNAPSHOT_RESTART_URL"),
        default=defaults.position_snapshot_restart_url,
    )
    disabled_symbols = tuple(
        symbol.strip().upper()
        for symbol in _split_env_list(env_map.get("RISK_DISABLED_SYMBOLS"))
    )
    if not disabled_symbols and "RISK_DISABLED_SYMBOLS" not in env_map:
        disabled_symbols = defaults.disabled_symbols

    return RiskServiceSettings(
        app_name=app_name,
        version=version,
        debug=debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        cors_enabled=cors_enabled,
        cors_allow_origins=cors_allow_origins,
        cors_allow_methods=cors_allow_methods,
        cors_allow_headers=cors_allow_headers,
        request_id_header=env_map.get("RISK_REQUEST_ID_HEADER", defaults.request_id_header),
        alerts_channel=alerts_channel,
        metrics_channel=metrics_channel,
        exit_summary_channel=exit_summary_channel,
        publish_metrics=publish_metrics,
        event_history_limit=history_limit,
        performance_metric_keys=performance_metric_keys or defaults.performance_metric_keys,
        market_data_channel_prefix=market_data_channel_prefix,
        market_data_dom_channel=market_data_dom_channel,
        market_data_ticker_channel=market_data_ticker_channel,
        market_data_latest_price_channel=market_data_latest_price_channel,
        market_data_ticker_pattern_enabled=market_data_ticker_pattern_enabled,
        market_data_bar_channel=market_data_bar_channel,
        market_data_rest_base_url=market_data_rest_base_url,
        market_data_rest_timeout=market_data_rest_timeout,
        market_data_rest_instruments=market_data_rest_instruments,
        market_data_dom_throttle_seconds=dom_throttle_seconds,
        market_data_ticker_throttle_seconds=ticker_throttle_seconds,
        market_data_bar_throttle_seconds=bar_throttle_seconds,
        market_data_retry_interval_seconds=retry_interval,
        market_data_health_check_interval_seconds=health_check_interval,
        orders_channel_prefix=orders_channel_prefix,
        orders_status_channel=orders_status_channel,
        orders_fill_channel=orders_fill_channel,
        orders_rest_base_url=orders_rest_base_url,
        orders_rest_timeout=orders_rest_timeout,
        sim_rest_base_url=sim_rest_base_url,
        sim_rest_timeout=sim_rest_timeout,
        sim_service_enabled=sim_service_enabled,
        sim_service_dry_run=sim_service_dry_run,
        account_channel_prefix=account_channel_prefix,
        account_positions_channel=account_positions_channel,
        account_snapshots_channel=account_snapshots_channel,
        orders_poll_interval_seconds=orders_poll_interval,
        market_timezone=market_timezone,
        exit_position_epsilon=exit_position_epsilon,
        exit_order_guard_seconds=exit_order_guard_seconds,
        exit_order_guard_stale_seconds=exit_order_guard_stale_seconds,
        spec_take_profit_order_min_interval_seconds=spec_take_profit_order_min_interval_seconds,
        spec_take_profit_order_min_delta=spec_take_profit_order_min_delta,
        alert_dedup_seconds=alert_dedup_seconds,
        price_ticker_stale_seconds=price_ticker_stale_seconds,
        price_account_stale_seconds=price_account_stale_seconds,
        position_snapshot_stale_seconds=position_snapshot_stale_seconds,
        position_snapshot_recovery_cooldown_seconds=(
            position_snapshot_recovery_cooldown_seconds
        ),
        position_snapshot_restart_cooldown_seconds=(
            position_snapshot_restart_cooldown_seconds
        ),
        position_snapshot_restart_url=position_snapshot_restart_url,
        disabled_symbols=disabled_symbols,
        price_normalization_rules=price_normalization_rules,
        service_registry_enabled=_coerce_bool(
            env_map.get("RISK_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get(
            "RISK_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env_map.get(
            "RISK_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env_map.get(
            "RISK_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=int(
            env_map.get(
                "RISK_SERVICE_REGISTRY_PORT",
                str(defaults.service_registry_port),
            )
        ),
        service_registry_url=(
            env_map.get("RISK_SERVICE_REGISTRY_URL", defaults.service_registry_url or "")
            or None
        ),
        service_registry_key=env_map.get(
            "RISK_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=float(
            env_map.get(
                "RISK_SERVICE_REGISTRY_HEARTBEAT",
                str(defaults.service_registry_heartbeat),
            )
        ),
        service_registry_registration_attempts=int(
            env_map.get(
                "RISK_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                str(defaults.service_registry_registration_attempts),
            )
        ),
        service_registry_restart_mode=(
            env_map.get(
                "RISK_SERVICE_REGISTRY_RESTART_MODE",
                defaults.service_registry_restart_mode or "",
            )
            or None
        ),
        service_registry_docker_container=(
            env_map.get(
                "RISK_SERVICE_REGISTRY_DOCKER_CONTAINER",
                defaults.service_registry_docker_container or "",
            )
            or None
        ),
        service_registry_docker_host=(
            env_map.get(
                "RISK_SERVICE_REGISTRY_DOCKER_HOST",
                defaults.service_registry_docker_host or "",
            )
            or None
        ),
        service_discovery_enabled=service_discovery_enabled,
        service_discovery_registry_key=service_discovery_registry_key,
        orders_service_name=orders_service_name,
        sim_service_name=sim_service_name,
        market_data_service_name=market_data_service_name,
        account_service_name=account_service_name,
        account_rest_base_url=account_rest_base_url,
        account_rest_timeout=account_rest_timeout,
    )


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
