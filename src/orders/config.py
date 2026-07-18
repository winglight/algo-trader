"""Configuration helpers for the Orders service."""

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Mapping

from ati_shared_sdk.common.env_shared import parse_env_file

__all__ = [
    "OrdersServiceSettings",
    "load_orders_settings",
    "load_orders_example_defaults",
    "ORDERS_CHANNEL_ENV_VARS",
]


_ORDERS_ENV_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "orders_service.env.example"
)


@dataclass(slots=True, frozen=True)
class OrdersServiceSettings:
    """Runtime configuration for order execution and event publishing."""

    app_name: str = "Orders Service"
    version: str = "0.1.0"
    debug: bool = False
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/docs"
    openapi_url: str = "/openapi.json"
    request_id_header: str = "X-Request-ID"
    redis_status_channel: str = "orders.status"
    redis_fill_channel: str = "orders.fill"
    redis_sync_channel: str = "orders.sync"
    redis_spec_metrics_channel: str = "strategy_spec.metrics"
    redis_channel_prefix: str = ""
    default_stock_exchange: str = "SMART"
    default_stock_currency: str = "USD"
    default_future_exchange: str = "CME"
    default_future_currency: str = "USD"
    default_time_in_force: str = "DAY"
    enable_status_events: bool = True
    enable_fill_events: bool = True
    enable_child_fill_orders: bool = False
    service_registry_enabled: bool = True
    service_registry_name: str = "orders"
    service_registry_scheme: str = "http"
    service_registry_host: str = "127.0.0.1"
    service_registry_port: int = 8101
    service_registry_url: str | None = None
    service_registry_key: str = "services:registry"
    service_registry_heartbeat: float = 30.0
    service_registry_registration_attempts: int = 10
    service_registry_restart_mode: str | None = None
    service_registry_docker_container: str | None = None
    service_registry_docker_host: str | None = None
    max_unmatched_update_age_seconds: float = 43200.0
    sync_timeout_seconds: float = 30.0
    market_auto_cancel_delay_seconds: float = 3.0
    zombie_order_age_threshold_seconds: float = 15.0
    ib_gateway_auto_restart_enabled: bool = False
    ib_gateway_auto_restart_min_failures: int = 6
    ib_gateway_auto_restart_cooldown_seconds: float = 300.0
    ib_gateway_auto_restart_pending_order_threshold: int = 0
    ib_gateway_restart_base_url: str | None = None


def _coerce_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _coerce_float(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


@lru_cache()
def _load_orders_env_defaults() -> Mapping[str, str]:
    if _ORDERS_ENV_PATH.exists():
        return parse_env_file(_ORDERS_ENV_PATH)

    defaults = OrdersServiceSettings()
    baseline: dict[str, object] = {
        "ORDERS_APP_NAME": defaults.app_name,
        "ORDERS_APP_VERSION": defaults.version,
        "ORDERS_APP_DEBUG": defaults.debug,
        "ORDERS_DOCS_URL": defaults.docs_url,
        "ORDERS_REDOC_URL": defaults.redoc_url,
        "ORDERS_OPENAPI_URL": defaults.openapi_url,
        "ORDERS_REQUEST_ID_HEADER": defaults.request_id_header,
        "ORDERS_REDIS_STATUS_CHANNEL": defaults.redis_status_channel,
        "ORDERS_REDIS_FILL_CHANNEL": defaults.redis_fill_channel,
        "ORDERS_REDIS_SYNC_CHANNEL": defaults.redis_sync_channel,
        "ORDERS_REDIS_SPEC_METRICS_CHANNEL": defaults.redis_spec_metrics_channel,
        "ORDERS_REDIS_CHANNEL_PREFIX": defaults.redis_channel_prefix,
        "ORDERS_DEFAULT_STOCK_EXCHANGE": defaults.default_stock_exchange,
        "ORDERS_DEFAULT_STOCK_CURRENCY": defaults.default_stock_currency,
        "ORDERS_DEFAULT_FUTURE_EXCHANGE": defaults.default_future_exchange,
        "ORDERS_DEFAULT_FUTURE_CURRENCY": defaults.default_future_currency,
        "ORDERS_DEFAULT_TIF": defaults.default_time_in_force,
        "ORDERS_ENABLE_STATUS_EVENTS": defaults.enable_status_events,
        "ORDERS_ENABLE_FILL_EVENTS": defaults.enable_fill_events,
        "ORDERS_ENABLE_CHILD_FILL_ORDERS": defaults.enable_child_fill_orders,
        "ORDERS_SERVICE_REGISTRY_ENABLED": defaults.service_registry_enabled,
        "ORDERS_SERVICE_REGISTRY_NAME": defaults.service_registry_name,
        "ORDERS_SERVICE_REGISTRY_SCHEME": defaults.service_registry_scheme,
        "ORDERS_SERVICE_REGISTRY_HOST": defaults.service_registry_host,
        "ORDERS_SERVICE_REGISTRY_PORT": defaults.service_registry_port,
        "ORDERS_SERVICE_REGISTRY_URL": defaults.service_registry_url,
        "ORDERS_SERVICE_REGISTRY_KEY": defaults.service_registry_key,
        "ORDERS_SERVICE_REGISTRY_HEARTBEAT": defaults.service_registry_heartbeat,
        "ORDERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS": defaults.service_registry_registration_attempts,
        "ORDERS_SERVICE_REGISTRY_RESTART_MODE": defaults.service_registry_restart_mode,
        "ORDERS_SERVICE_REGISTRY_DOCKER_CONTAINER": defaults.service_registry_docker_container,
        "ORDERS_SERVICE_REGISTRY_DOCKER_HOST": defaults.service_registry_docker_host,
        "ORDERS_MAX_UNMATCHED_UPDATE_AGE_SECONDS": defaults.max_unmatched_update_age_seconds,
        "ORDERS_SYNC_TIMEOUT_SECONDS": defaults.sync_timeout_seconds,
        "ORDERS_MARKET_AUTO_CANCEL_DELAY_SECONDS": defaults.market_auto_cancel_delay_seconds,
        "ORDERS_ZOMBIE_ORDER_AGE_THRESHOLD_SECONDS": defaults.zombie_order_age_threshold_seconds,
        "ORDERS_IB_GATEWAY_AUTO_RESTART_ENABLED": defaults.ib_gateway_auto_restart_enabled,
        "ORDERS_IB_GATEWAY_AUTO_RESTART_MIN_FAILURES": defaults.ib_gateway_auto_restart_min_failures,
        "ORDERS_IB_GATEWAY_AUTO_RESTART_COOLDOWN_SECONDS": defaults.ib_gateway_auto_restart_cooldown_seconds,
        "ORDERS_IB_GATEWAY_AUTO_RESTART_PENDING_ORDER_THRESHOLD": (
            defaults.ib_gateway_auto_restart_pending_order_threshold
        ),
        "ORDERS_IB_GATEWAY_RESTART_BASE_URL": defaults.ib_gateway_restart_base_url,
    }

    return {key: _stringify_env_value(value) for key, value in baseline.items()}


def load_orders_example_defaults() -> dict[str, str]:
    """Return default environment values for the Orders service."""

    return dict(_load_orders_env_defaults())


def _normalise_env(env: Mapping[str, object] | None) -> dict[str, str]:
    if env is None:
        return dict(os.environ)
    return {
        key: (value if isinstance(value, str) else str(value))
        for key, value in env.items()
        if value is not None
    }


def _build_orders_env(env: Mapping[str, object] | None) -> dict[str, str]:
    baseline = load_orders_example_defaults()
    explicit_env = _normalise_env(env)

    merged: dict[str, str] = dict(baseline)
    merged.update(explicit_env)
    return merged


def load_orders_settings(
    env: Mapping[str, object] | None = None,
) -> OrdersServiceSettings:
    """Load :class:`OrdersServiceSettings` from environment variables."""

    env_map = _build_orders_env(env)

    defaults = OrdersServiceSettings()

    docs_url = env_map.get("ORDERS_DOCS_URL", defaults.docs_url or "") or None
    redoc_url = env_map.get("ORDERS_REDOC_URL", defaults.redoc_url or "") or None
    if docs_url is None and redoc_url is not None:
        docs_url = redoc_url
    if redoc_url is None:
        redoc_url = docs_url

    return OrdersServiceSettings(
        app_name=env_map.get("ORDERS_APP_NAME", defaults.app_name),
        version=env_map.get("ORDERS_APP_VERSION", defaults.version),
        debug=_coerce_bool(env_map.get("ORDERS_APP_DEBUG"), default=defaults.debug),
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=env_map.get("ORDERS_OPENAPI_URL", defaults.openapi_url),
        request_id_header=env_map.get(
            "ORDERS_REQUEST_ID_HEADER", defaults.request_id_header
        ),
        redis_status_channel=env_map.get(
            "ORDERS_REDIS_STATUS_CHANNEL", defaults.redis_status_channel
        ),
        redis_fill_channel=env_map.get(
            "ORDERS_REDIS_FILL_CHANNEL", defaults.redis_fill_channel
        ),
        redis_sync_channel=env_map.get(
            "ORDERS_REDIS_SYNC_CHANNEL", defaults.redis_sync_channel
        ),
        redis_spec_metrics_channel=env_map.get(
            "ORDERS_REDIS_SPEC_METRICS_CHANNEL", defaults.redis_spec_metrics_channel
        ),
        redis_channel_prefix=env_map.get(
            "ORDERS_REDIS_CHANNEL_PREFIX", defaults.redis_channel_prefix
        ),
        default_stock_exchange=env_map.get(
            "ORDERS_DEFAULT_STOCK_EXCHANGE", defaults.default_stock_exchange
        ),
        default_stock_currency=env_map.get(
            "ORDERS_DEFAULT_STOCK_CURRENCY", defaults.default_stock_currency
        ),
        default_future_exchange=env_map.get(
            "ORDERS_DEFAULT_FUTURE_EXCHANGE", defaults.default_future_exchange
        ),
        default_future_currency=env_map.get(
            "ORDERS_DEFAULT_FUTURE_CURRENCY", defaults.default_future_currency
        ),
        default_time_in_force=env_map.get(
            "ORDERS_DEFAULT_TIF", defaults.default_time_in_force
        ),
        enable_status_events=_coerce_bool(
            env_map.get("ORDERS_ENABLE_STATUS_EVENTS"),
            default=defaults.enable_status_events,
        ),
        enable_fill_events=_coerce_bool(
            env_map.get("ORDERS_ENABLE_FILL_EVENTS"),
            default=defaults.enable_fill_events,
        ),
        enable_child_fill_orders=_coerce_bool(
            env_map.get("ORDERS_ENABLE_CHILD_FILL_ORDERS"),
            default=defaults.enable_child_fill_orders,
        ),
        service_registry_enabled=_coerce_bool(
            env_map.get("ORDERS_SERVICE_REGISTRY_ENABLED"),
            default=defaults.service_registry_enabled,
        ),
        service_registry_name=env_map.get(
            "ORDERS_SERVICE_REGISTRY_NAME", defaults.service_registry_name
        ),
        service_registry_scheme=env_map.get(
            "ORDERS_SERVICE_REGISTRY_SCHEME", defaults.service_registry_scheme
        ),
        service_registry_host=env_map.get(
            "ORDERS_SERVICE_REGISTRY_HOST", defaults.service_registry_host
        ),
        service_registry_port=int(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_PORT",
                str(defaults.service_registry_port),
            )
        ),
        service_registry_url=(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_URL", defaults.service_registry_url or "",
            )
            or None
        ),
        service_registry_key=env_map.get(
            "ORDERS_SERVICE_REGISTRY_KEY", defaults.service_registry_key
        ),
        service_registry_heartbeat=float(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_HEARTBEAT",
                str(defaults.service_registry_heartbeat),
            )
        ),
        service_registry_registration_attempts=int(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
                str(defaults.service_registry_registration_attempts),
            )
        ),
        service_registry_restart_mode=(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_RESTART_MODE",
                defaults.service_registry_restart_mode or "",
            )
            or None
        ),
        service_registry_docker_container=(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_DOCKER_CONTAINER",
                defaults.service_registry_docker_container or "",
            )
            or None
        ),
        service_registry_docker_host=(
            env_map.get(
                "ORDERS_SERVICE_REGISTRY_DOCKER_HOST",
                defaults.service_registry_docker_host or "",
            )
            or None
        ),
        max_unmatched_update_age_seconds=_coerce_float(
            env_map.get("ORDERS_MAX_UNMATCHED_UPDATE_AGE_SECONDS"),
            default=defaults.max_unmatched_update_age_seconds,
        ),
        sync_timeout_seconds=_coerce_float(
            env_map.get("ORDERS_SYNC_TIMEOUT_SECONDS"),
            default=defaults.sync_timeout_seconds,
        ),
        market_auto_cancel_delay_seconds=_coerce_float(
            env_map.get("ORDERS_MARKET_AUTO_CANCEL_DELAY_SECONDS"),
            default=defaults.market_auto_cancel_delay_seconds,
        ),
        zombie_order_age_threshold_seconds=_coerce_float(
            env_map.get("ORDERS_ZOMBIE_ORDER_AGE_THRESHOLD_SECONDS"),
            default=defaults.zombie_order_age_threshold_seconds,
        ),
        ib_gateway_auto_restart_enabled=_coerce_bool(
            env_map.get("ORDERS_IB_GATEWAY_AUTO_RESTART_ENABLED"),
            default=defaults.ib_gateway_auto_restart_enabled,
        ),
        ib_gateway_auto_restart_min_failures=max(
            1,
            int(
                env_map.get(
                    "ORDERS_IB_GATEWAY_AUTO_RESTART_MIN_FAILURES",
                    str(defaults.ib_gateway_auto_restart_min_failures),
                )
            ),
        ),
        ib_gateway_auto_restart_cooldown_seconds=max(
            0.0,
            _coerce_float(
                env_map.get("ORDERS_IB_GATEWAY_AUTO_RESTART_COOLDOWN_SECONDS"),
                default=defaults.ib_gateway_auto_restart_cooldown_seconds,
            ),
        ),
        ib_gateway_auto_restart_pending_order_threshold=max(
            0,
            int(
                env_map.get(
                    "ORDERS_IB_GATEWAY_AUTO_RESTART_PENDING_ORDER_THRESHOLD",
                    str(defaults.ib_gateway_auto_restart_pending_order_threshold),
                )
            ),
        ),
        ib_gateway_restart_base_url=(
            env_map.get(
                "ORDERS_IB_GATEWAY_RESTART_BASE_URL",
                defaults.ib_gateway_restart_base_url or "",
            )
            or None
        ),
    )


ORDERS_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "ORDERS_REDIS_CHANNEL_PREFIX",
    "ORDERS_REDIS_STATUS_CHANNEL",
    "ORDERS_REDIS_FILL_CHANNEL",
    "ORDERS_REDIS_SYNC_CHANNEL",
    "ORDERS_REDIS_SPEC_METRICS_CHANNEL",
)
