from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import pytest

from src.strategy_service.config import (
    StrategyServiceSettings,
    load_strategy_example_defaults,
    load_strategy_service_settings,
)


_FIELD_TO_ENV_KEY = {
    "app_name": "STRATEGY_APP_NAME",
    "version": "STRATEGY_APP_VERSION",
    "debug": "STRATEGY_APP_DEBUG",
    "docs_url": "STRATEGY_DOCS_URL",
    "redoc_url": "STRATEGY_REDOC_URL",
    "openapi_url": "STRATEGY_OPENAPI_URL",
    "cors_enabled": "STRATEGY_CORS_ENABLED",
    "cors_allow_origins": "STRATEGY_CORS_ALLOW_ORIGINS",
    "cors_allow_methods": "STRATEGY_CORS_ALLOW_METHODS",
    "cors_allow_headers": "STRATEGY_CORS_ALLOW_HEADERS",
    "request_id_header": "STRATEGY_REQUEST_ID_HEADER",
    "status_channel": "STRATEGY_STATUS_CHANNEL",
    "metrics_channel": "STRATEGY_METRICS_CHANNEL",
    "publish_status_events": "STRATEGY_PUBLISH_STATUS_EVENTS",
    "publish_metric_events": "STRATEGY_PUBLISH_METRIC_EVENTS",
    "metrics_refresh_interval": "STRATEGY_METRICS_REFRESH_INTERVAL",
    "performance_periods": "STRATEGY_PERFORMANCE_PERIODS",
    "strategy_source_dir": "STRATEGY_SOURCE_DIR",
    "strategy_package": "STRATEGY_PACKAGE",
    "market_data_channel_prefix": "STRATEGY_MARKET_DATA_CHANNEL_PREFIX",
    "market_data_dom_channel": "STRATEGY_MARKET_DATA_DOM_CHANNEL",
    "market_data_ticker_channel": "STRATEGY_MARKET_DATA_TICKER_CHANNEL",
    "market_data_bar_channel": "STRATEGY_MARKET_DATA_BAR_CHANNEL",
    "market_data_rest_base_url": "STRATEGY_MARKET_DATA_BASE_URL",
    "market_data_rest_timeout": "STRATEGY_MARKET_DATA_TIMEOUT",
    "market_data_rest_instruments": "STRATEGY_MARKET_DATA_SYMBOLS",
    "market_data_dom_throttle_seconds": "STRATEGY_MARKET_DATA_DOM_THROTTLE_SECONDS",
    "market_data_ticker_throttle_seconds": "STRATEGY_MARKET_DATA_TICKER_THROTTLE_SECONDS",
    "market_data_bar_throttle_seconds": "STRATEGY_MARKET_DATA_BAR_THROTTLE_SECONDS",
    "account_service_base_url": "STRATEGY_ACCOUNT_BASE_URL",
    "account_service_timeout": "STRATEGY_ACCOUNT_TIMEOUT",
    "orders_service_base_url": "STRATEGY_ORDERS_BASE_URL",
    "orders_service_timeout": "STRATEGY_ORDERS_TIMEOUT",
    "orders_channel_prefix": "STRATEGY_ORDERS_CHANNEL_PREFIX",
    "orders_status_channel": "STRATEGY_ORDERS_STATUS_CHANNEL",
    "orders_fill_channel": "STRATEGY_ORDERS_FILL_CHANNEL",
    "service_registry_enabled": "STRATEGY_SERVICE_REGISTRY_ENABLED",
    "service_registry_name": "STRATEGY_SERVICE_REGISTRY_NAME",
    "service_registry_scheme": "STRATEGY_SERVICE_REGISTRY_SCHEME",
    "service_registry_host": "STRATEGY_SERVICE_REGISTRY_HOST",
    "service_registry_port": "STRATEGY_SERVICE_REGISTRY_PORT",
    "service_registry_url": "STRATEGY_SERVICE_REGISTRY_URL",
    "service_registry_key": "STRATEGY_SERVICE_REGISTRY_KEY",
    "service_registry_heartbeat": "STRATEGY_SERVICE_REGISTRY_HEARTBEAT",
    "service_registry_registration_attempts": "STRATEGY_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
    "service_discovery_enabled": "STRATEGY_SERVICE_DISCOVERY_ENABLED",
    "service_discovery_registry_key": "STRATEGY_SERVICE_DISCOVERY_REGISTRY_KEY",
    "orders_service_name": "STRATEGY_ORDERS_SERVICE_NAME",
    "risk_service_name": "STRATEGY_RISK_SERVICE_NAME",
    "market_data_service_name": "STRATEGY_MARKET_DATA_SERVICE_NAME",
}


def _stringify_env_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(item, (list, tuple)) and item for item in value):
            tokens: list[str] = []
            for symbol, *rest in value:  # type: ignore[misc]
                timeframe = rest[0] if rest else None
                token = str(symbol)
                if timeframe:
                    token = f"{token}:{timeframe}"
                tokens.append(token)
            return ",".join(tokens)
        return ",".join(str(item) for item in value)
    return str(value)


def _build_env_overrides(overrides: Mapping[str, Any]) -> dict[str, str]:
    env_overrides: dict[str, str] = {}
    for key, value in overrides.items():
        env_key = _FIELD_TO_ENV_KEY.get(key, key)
        env_overrides[env_key] = _stringify_env_value(value)
    return env_overrides


@pytest.fixture()
def strategy_settings_factory() -> Callable[[Mapping[str, Any] | None], StrategyServiceSettings]:
    def _factory(overrides: Mapping[str, Any] | None = None) -> StrategyServiceSettings:
        env = dict(load_strategy_example_defaults())
        if overrides:
            env.update(_build_env_overrides(overrides))
        return load_strategy_service_settings(env)

    return _factory
