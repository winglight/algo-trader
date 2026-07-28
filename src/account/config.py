"""Configuration primitives for the Account service."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Tuple

from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.common.service_channels import ACCOUNT_CHANNEL_ENV_VARS, resolve_account_channels
from ati_shared_sdk.common.pricing_defaults import DEFAULT_PRICE_NORMALIZATION_RULES

__all__ = [
    "AccountServiceSettings",
    "load_account_settings",
    "load_account_example_defaults",
    "ACCOUNT_CHANNEL_ENV_VARS",
    "resolve_account_channels",
]


@dataclass(slots=True, frozen=True)
class AccountServiceSettings:
    """Runtime configuration for the Account microservice."""

    app_name: str = "Account Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    cors_enabled: bool = False
    cors_allow_origins: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_methods: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    cors_allow_headers: Tuple[str, ...] = field(default_factory=lambda: ("*",))
    redis_account_channel: str = "account.snapshots"
    redis_positions_channel: str = "account.positions"
    redis_position_prices_channel: str = "account.position_pricing"
    redis_channel_prefix: str = ""
    orders_channel_prefix: str = ""
    orders_fill_channel: str = "orders.fill"
    publish_on_startup: bool = True
    subscription_poll_interval: float = 3.0
    snapshot_timeout: float = 4.0
    fill_event_refresh_enabled: bool = True
    fill_event_refresh_debounce_seconds: float = 0.25
    ib_position_push_enabled: bool = True
    request_id_header: str = "X-Request-ID"
    subscription_queue_name: str | None = None
    service_registry_enabled: bool = True
    service_registry_name: str = "account"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8100
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    price_normalization_rules: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_PRICE_NORMALIZATION_RULES)
    )
    market_data_service_name: str | None = "market-data"
    market_data_rest_base_url: str | None = None
    market_data_rest_timeout: float = 5.0
    market_data_stale_after_seconds: float = 10.0
    market_data_owner_id: str | None = "account-service"
    market_data_channel_prefix: str | None = ""
    market_data_ticker_channel: str | None = "market.ticker"
    market_data_latest_price_channel: str | None = "market.price.latest"
    market_data_ticker_throttle_seconds: float | None = 1.0
    service_discovery_enabled: bool = True
    service_discovery_registry_key: str = "services:registry"
    ib_connection_required: bool = True
    ib_connection_timeout: float = 30.0
    ib_connection_retry_attempts: int = 3
    ib_connection_retry_delay: float = 5.0
    allow_degraded_mode: bool = True


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _coerce_optional_float(value: str | None, *, default: float | None) -> float | None:
    if value is None:
        return default
    token = value.strip()
    if not token:
        return default
    try:
        return float(token)
    except ValueError:
        return default


def _optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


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


def load_account_example_defaults() -> dict[str, str]:
    """Return default environment values for the Account service."""

    root_dir = Path(__file__).resolve().parents[2]
    example_path = root_dir / "config" / "account_service.env.example"
    if example_path.exists():
        return parse_env_file(example_path)

    defaults = AccountServiceSettings()
    baseline: dict[str, object] = {
        "ACCOUNT_APP_NAME": defaults.app_name,
        "ACCOUNT_APP_VERSION": defaults.version,
        "ACCOUNT_APP_DEBUG": defaults.debug,
        "ACCOUNT_DOCS_URL": defaults.docs_url,
        "ACCOUNT_REDOC_URL": defaults.redoc_url,
        "ACCOUNT_OPENAPI_URL": defaults.openapi_url,
        "ACCOUNT_CORS_ENABLED": defaults.cors_enabled,
        "ACCOUNT_CORS_ALLOW_ORIGINS": defaults.cors_allow_origins,
        "ACCOUNT_CORS_ALLOW_METHODS": defaults.cors_allow_methods,
        "ACCOUNT_CORS_ALLOW_HEADERS": defaults.cors_allow_headers,
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL": defaults.redis_account_channel,
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": defaults.redis_positions_channel,
        "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL": defaults.redis_position_prices_channel,
        "ACCOUNT_REDIS_CHANNEL_PREFIX": defaults.redis_channel_prefix,
        "ACCOUNT_ORDERS_CHANNEL_PREFIX": defaults.orders_channel_prefix,
        "ACCOUNT_ORDERS_FILL_CHANNEL": defaults.orders_fill_channel,
        "ACCOUNT_PUBLISH_ON_STARTUP": defaults.publish_on_startup,
        "ACCOUNT_SUBSCRIPTION_POLL_INTERVAL": defaults.subscription_poll_interval,
        "ACCOUNT_SNAPSHOT_TIMEOUT": defaults.snapshot_timeout,
        "ACCOUNT_FILL_EVENT_REFRESH_ENABLED": defaults.fill_event_refresh_enabled,
        "ACCOUNT_FILL_EVENT_REFRESH_DEBOUNCE_SECONDS": defaults.fill_event_refresh_debounce_seconds,
        "ACCOUNT_IB_POSITION_PUSH_ENABLED": defaults.ib_position_push_enabled,
        "ACCOUNT_SUBSCRIPTION_QUEUE": defaults.subscription_queue_name,
        "ACCOUNT_REQUEST_ID_HEADER": defaults.request_id_header,
        "ACCOUNT_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "ACCOUNT_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "ACCOUNT_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "ACCOUNT_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "ACCOUNT_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "ACCOUNT_SERVICE_REGISTRY_URL": defaults.service_registry_url,
        "ACCOUNT_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "ACCOUNT_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "ACCOUNT_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": defaults.service_registry_registration_attempts,
        "ACCOUNT_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode,
        "ACCOUNT_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container,
        "ACCOUNT_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host,
    }

    baseline["ACCOUNT_MARKET_DATA_SERVICE_NAME"] = defaults.market_data_service_name or ""
    baseline["ACCOUNT_MARKET_DATA_BASE_URL"] = defaults.market_data_rest_base_url or ""
    baseline["ACCOUNT_MARKET_DATA_TIMEOUT"] = defaults.market_data_rest_timeout
    baseline["ACCOUNT_MARKET_DATA_STALE_AFTER_SECONDS"] = (
        defaults.market_data_stale_after_seconds
    )
    baseline["ACCOUNT_MARKET_DATA_OWNER_ID"] = defaults.market_data_owner_id or ""
    baseline["ACCOUNT_MARKET_DATA_CHANNEL_PREFIX"] = defaults.market_data_channel_prefix or ""
    baseline["ACCOUNT_MARKET_DATA_TICKER_CHANNEL"] = defaults.market_data_ticker_channel or ""
    baseline["ACCOUNT_MARKET_DATA_LATEST_PRICE_CHANNEL"] = (
        defaults.market_data_latest_price_channel or ""
    )
    throttle = defaults.market_data_ticker_throttle_seconds
    baseline["ACCOUNT_MARKET_DATA_TICKER_THROTTLE_SECONDS"] = "" if throttle is None else throttle
    baseline["ACCOUNT_SERVICE_DISCOVERY_ENABLED"] = defaults.service_discovery_enabled
    baseline["ACCOUNT_SERVICE_DISCOVERY_KEY"] = defaults.service_discovery_registry_key
    baseline["ACCOUNT_IB_CONNECTION_REQUIRED"] = defaults.ib_connection_required
    baseline["ACCOUNT_IB_CONNECTION_TIMEOUT"] = defaults.ib_connection_timeout
    baseline["ACCOUNT_IB_CONNECTION_RETRY_ATTEMPTS"] = defaults.ib_connection_retry_attempts
    baseline["ACCOUNT_IB_CONNECTION_RETRY_DELAY"] = defaults.ib_connection_retry_delay
    baseline["ACCOUNT_ALLOW_DEGRADED_MODE"] = defaults.allow_degraded_mode

    if defaults.price_normalization_rules:
        baseline["ACCOUNT_PRICE_NORMALIZATION_RULES"] = ",".join(
            f"{symbol}={scale}" for symbol, scale in defaults.price_normalization_rules.items()
        )

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    normalised: dict[str, str] = {}
    for key, value in env.items():
        if value is None:
            continue
        normalised[key] = value if isinstance(value, str) else str(value)
    return normalised


def load_account_settings(env: Mapping[str, object] | None = None) -> AccountServiceSettings:
    """Load :class:`AccountServiceSettings` from environment variables."""

    baseline = load_account_example_defaults()
    explicit_env = _normalise_env(env)

    env_map: dict[str, str] = dict(baseline)
    env_map.update(explicit_env)

    defaults = AccountServiceSettings()

    app_name = env_map.get("ACCOUNT_APP_NAME", defaults.app_name)
    version = env_map.get("ACCOUNT_APP_VERSION", defaults.version)
    debug = _coerce_bool(env_map.get("ACCOUNT_APP_DEBUG"), default=defaults.debug)

    docs_url = env_map.get("ACCOUNT_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env_map.get("ACCOUNT_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url
    openapi_url = env_map.get("ACCOUNT_OPENAPI_URL", defaults.openapi_url)

    cors_enabled = _coerce_bool(
        env_map.get("ACCOUNT_CORS_ENABLED"), default=defaults.cors_enabled
    )
    cors_allow_origins = _split_env_list(env_map.get("ACCOUNT_CORS_ALLOW_ORIGINS")) or (
        "*",
    )
    cors_allow_methods = _split_env_list(env_map.get("ACCOUNT_CORS_ALLOW_METHODS")) or (
        "*",
    )
    cors_allow_headers = _split_env_list(env_map.get("ACCOUNT_CORS_ALLOW_HEADERS")) or (
        "*",
    )

    redis_account_channel = env_map.get(
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL", defaults.redis_account_channel
    )
    redis_positions_channel = env_map.get(
        "ACCOUNT_REDIS_POSITIONS_CHANNEL", defaults.redis_positions_channel
    )
    redis_position_prices_channel = env_map.get(
        "ACCOUNT_REDIS_POSITION_PRICES_CHANNEL", defaults.redis_position_prices_channel
    )
    redis_channel_prefix = env_map.get(
        "ACCOUNT_REDIS_CHANNEL_PREFIX", defaults.redis_channel_prefix
    )
    orders_channel_prefix = env_map.get(
        "ACCOUNT_ORDERS_CHANNEL_PREFIX", defaults.orders_channel_prefix
    )
    orders_fill_channel = env_map.get(
        "ACCOUNT_ORDERS_FILL_CHANNEL", defaults.orders_fill_channel
    )
    publish_on_startup = _coerce_bool(
        env_map.get("ACCOUNT_PUBLISH_ON_STARTUP"), default=defaults.publish_on_startup
    )
    subscription_poll_interval = float(
        env_map.get(
            "ACCOUNT_SUBSCRIPTION_POLL_INTERVAL",
            str(defaults.subscription_poll_interval),
        )
    )
    snapshot_timeout_raw = env_map.get(
        "ACCOUNT_SNAPSHOT_TIMEOUT",
        str(defaults.snapshot_timeout),
    )
    try:
        snapshot_timeout = float(snapshot_timeout_raw)
    except (TypeError, ValueError):
        snapshot_timeout = defaults.snapshot_timeout
    if snapshot_timeout <= 0:
        snapshot_timeout = defaults.snapshot_timeout
    fill_event_refresh_enabled = _coerce_bool(
        env_map.get("ACCOUNT_FILL_EVENT_REFRESH_ENABLED"),
        default=defaults.fill_event_refresh_enabled,
    )
    fill_event_refresh_debounce_seconds = _coerce_optional_float(
        env_map.get("ACCOUNT_FILL_EVENT_REFRESH_DEBOUNCE_SECONDS"),
        default=defaults.fill_event_refresh_debounce_seconds,
    )
    if (
        fill_event_refresh_debounce_seconds is None
        or fill_event_refresh_debounce_seconds < 0
    ):
        fill_event_refresh_debounce_seconds = defaults.fill_event_refresh_debounce_seconds
    ib_position_push_enabled = _coerce_bool(
        env_map.get("ACCOUNT_IB_POSITION_PUSH_ENABLED"),
        default=defaults.ib_position_push_enabled,
    )
    request_id_header = env_map.get(
        "ACCOUNT_REQUEST_ID_HEADER", defaults.request_id_header
    )
    subscription_queue_name = env_map.get(
        "ACCOUNT_SUBSCRIPTION_QUEUE", defaults.subscription_queue_name or ""
    ) or None

    service_registry_enabled = _coerce_bool(
        env_map.get("ACCOUNT_SERVICE_REGISTRY_ENABLED"),
        default=defaults.service_registry_enabled,
    )
    service_registry_name = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_NAME", defaults.service_registry_name
    )
    service_registry_scheme = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
    )
    service_registry_host = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_HOST", defaults.service_registry_host
    )
    service_registry_port = int(
        env_map.get(
            "ACCOUNT_SERVICE_REGISTRY_PORT",
            str(defaults.service_registry_port),
        )
    )
    service_registry_url = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_URL", defaults.service_registry_url or ""
    ) or None
    service_registry_key = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_KEY", defaults.service_registry_key
    )
    service_registry_heartbeat = float(
        env_map.get(
            "ACCOUNT_SERVICE_REGISTRY_HEARTBEAT",
            str(defaults.service_registry_heartbeat),
        )
    )
    service_registry_registration_attempts = int(
        env_map.get(
            "ACCOUNT_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
            str(defaults.service_registry_registration_attempts),
        )
    )
    service_registry_restart_mode = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_RESTART_MODE",
        defaults.service_registry_restart_mode or "",
    ) or None
    service_registry_docker_container = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_DOCKER_CONTAINER",
        defaults.service_registry_docker_container or "",
    ) or None
    service_registry_docker_host = env_map.get(
        "ACCOUNT_SERVICE_REGISTRY_DOCKER_HOST",
        defaults.service_registry_docker_host or "",
    ) or None

    price_normalization_rules = _parse_price_normalization_rules(
        env_map.get("ACCOUNT_PRICE_NORMALIZATION_RULES"),
        default=defaults.price_normalization_rules,
    )

    market_data_service_name = _optional_str(
        env_map.get("ACCOUNT_MARKET_DATA_SERVICE_NAME")
    )
    if market_data_service_name is None:
        market_data_service_name = defaults.market_data_service_name

    market_data_rest_base_url = _optional_str(
        env_map.get("ACCOUNT_MARKET_DATA_BASE_URL")
    )
    if market_data_rest_base_url is None:
        market_data_rest_base_url = defaults.market_data_rest_base_url

    market_data_rest_timeout = _coerce_optional_float(
        env_map.get("ACCOUNT_MARKET_DATA_TIMEOUT"),
        default=defaults.market_data_rest_timeout,
    )
    if market_data_rest_timeout is None or market_data_rest_timeout <= 0:
        market_data_rest_timeout = defaults.market_data_rest_timeout

    market_data_stale_after_seconds = _coerce_optional_float(
        env_map.get("ACCOUNT_MARKET_DATA_STALE_AFTER_SECONDS"),
        default=defaults.market_data_stale_after_seconds,
    )
    if (
        market_data_stale_after_seconds is None
        or market_data_stale_after_seconds <= 0
    ):
        market_data_stale_after_seconds = defaults.market_data_stale_after_seconds

    market_data_owner_id = _optional_str(
        env_map.get("ACCOUNT_MARKET_DATA_OWNER_ID")
    )
    if market_data_owner_id is None:
        market_data_owner_id = defaults.market_data_owner_id

    market_data_channel_prefix = env_map.get(
        "ACCOUNT_MARKET_DATA_CHANNEL_PREFIX",
        defaults.market_data_channel_prefix or "",
    )

    market_data_ticker_channel = _optional_str(
        env_map.get("ACCOUNT_MARKET_DATA_TICKER_CHANNEL")
    )
    if market_data_ticker_channel is None:
        market_data_ticker_channel = defaults.market_data_ticker_channel
    market_data_latest_price_channel = _optional_str(
        env_map.get("ACCOUNT_MARKET_DATA_LATEST_PRICE_CHANNEL")
    )
    if market_data_latest_price_channel is None:
        market_data_latest_price_channel = defaults.market_data_latest_price_channel

    market_data_ticker_throttle_seconds = _coerce_optional_float(
        env_map.get("ACCOUNT_MARKET_DATA_TICKER_THROTTLE_SECONDS"),
        default=defaults.market_data_ticker_throttle_seconds,
    )

    service_discovery_enabled = _coerce_bool(
        env_map.get("ACCOUNT_SERVICE_DISCOVERY_ENABLED"),
        default=defaults.service_discovery_enabled,
    )
    service_discovery_registry_key = env_map.get(
        "ACCOUNT_SERVICE_DISCOVERY_KEY",
        defaults.service_discovery_registry_key,
    )

    ib_connection_required = _coerce_bool(
        env_map.get("ACCOUNT_IB_CONNECTION_REQUIRED"),
        default=defaults.ib_connection_required,
    )
    ib_connection_timeout = _coerce_optional_float(
        env_map.get("ACCOUNT_IB_CONNECTION_TIMEOUT"),
        default=defaults.ib_connection_timeout,
    )
    if ib_connection_timeout is None or ib_connection_timeout <= 0:
        ib_connection_timeout = defaults.ib_connection_timeout

    ib_connection_retry_attempts = int(
        env_map.get(
            "ACCOUNT_IB_CONNECTION_RETRY_ATTEMPTS",
            str(defaults.ib_connection_retry_attempts),
        )
    )
    if ib_connection_retry_attempts < 0:
        ib_connection_retry_attempts = defaults.ib_connection_retry_attempts

    ib_connection_retry_delay = _coerce_optional_float(
        env_map.get("ACCOUNT_IB_CONNECTION_RETRY_DELAY"),
        default=defaults.ib_connection_retry_delay,
    )
    if ib_connection_retry_delay is None or ib_connection_retry_delay < 0:
        ib_connection_retry_delay = defaults.ib_connection_retry_delay

    allow_degraded_mode = _coerce_bool(
        env_map.get("ACCOUNT_ALLOW_DEGRADED_MODE"),
        default=defaults.allow_degraded_mode,
    )

    return AccountServiceSettings(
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
        redis_account_channel=redis_account_channel,
        redis_positions_channel=redis_positions_channel,
        redis_position_prices_channel=redis_position_prices_channel,
        redis_channel_prefix=redis_channel_prefix,
        orders_channel_prefix=orders_channel_prefix,
        orders_fill_channel=orders_fill_channel,
        publish_on_startup=publish_on_startup,
        subscription_poll_interval=subscription_poll_interval,
        snapshot_timeout=snapshot_timeout,
        fill_event_refresh_enabled=fill_event_refresh_enabled,
        fill_event_refresh_debounce_seconds=fill_event_refresh_debounce_seconds,
        ib_position_push_enabled=ib_position_push_enabled,
        request_id_header=request_id_header,
        subscription_queue_name=subscription_queue_name,
        service_registry_enabled=service_registry_enabled,
        service_registry_name=service_registry_name,
        service_registry_scheme=service_registry_scheme,
        service_registry_host=service_registry_host,
        service_registry_port=service_registry_port,
        service_registry_url=service_registry_url,
        service_registry_key=service_registry_key,
        service_registry_heartbeat=service_registry_heartbeat,
        service_registry_registration_attempts=service_registry_registration_attempts,
        service_registry_restart_mode=service_registry_restart_mode,
        service_registry_docker_container=service_registry_docker_container,
        service_registry_docker_host=service_registry_docker_host,
        price_normalization_rules=price_normalization_rules,
        market_data_service_name=market_data_service_name,
        market_data_rest_base_url=market_data_rest_base_url,
        market_data_rest_timeout=market_data_rest_timeout,
        market_data_stale_after_seconds=market_data_stale_after_seconds,
        market_data_owner_id=market_data_owner_id,
        market_data_channel_prefix=market_data_channel_prefix,
        market_data_ticker_channel=market_data_ticker_channel,
        market_data_latest_price_channel=market_data_latest_price_channel,
        market_data_ticker_throttle_seconds=market_data_ticker_throttle_seconds,
        service_discovery_enabled=service_discovery_enabled,
        service_discovery_registry_key=service_discovery_registry_key,
        ib_connection_required=ib_connection_required,
        ib_connection_timeout=ib_connection_timeout,
        ib_connection_retry_attempts=ib_connection_retry_attempts,
        ib_connection_retry_delay=ib_connection_retry_delay,
        allow_degraded_mode=allow_degraded_mode,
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
