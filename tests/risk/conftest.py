from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, AsyncIterator, Iterator, Tuple

import pytest

from src.database.engine import AsyncEngine, create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.risk.repository import RiskRuleRepository
from src.risk_service.config import (
    RiskServiceSettings,
    load_risk_example_defaults,
    load_risk_service_settings,
)


async def _create_risk_repository() -> Tuple[RiskRuleRepository, AsyncEngine]:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
        await session.execute(
            """
            CREATE TABLE risk_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                position_limit TEXT NULL,
                loss_limit TEXT NULL,
                stop_loss_offset REAL NULL,
                take_profit_offset REAL NULL,
                stop_loss_price REAL NULL,
                take_profit_price REAL NULL,
                max_loss_percent REAL NULL,
                max_time_span INTEGER NULL,
                trailing_stop TEXT NULL,
                auto_trailing INTEGER NOT NULL DEFAULT 0,
                atr_params TEXT NULL,
                atr_day_percentage REAL NULL,
                session_decay REAL NULL,
                rule_type TEXT NOT NULL DEFAULT 'fixed',
                min_adx REAL NULL,
                max_adx REAL NULL,
                min_atr_ratio REAL NULL,
                max_atr_ratio REAL NULL,
                max_bullish_fractals INTEGER NULL,
                max_bearish_fractals INTEGER NULL,
                notes TEXT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                UNIQUE(symbol)
            )
            """
        )

    repository = RiskRuleRepository(session_factory)
    return repository, engine


class DummyPublisher:
    """Async publisher stub capturing messages for assertions."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, message: dict[str, Any]) -> int:
        self.messages.append((channel, message))
        return 1


@pytest.fixture
def dummy_publisher() -> DummyPublisher:
    """Provide a publisher fixture shared across risk service tests."""

    return DummyPublisher()


@pytest.fixture
def anyio_backend() -> str:
    """Force asyncio backend for anyio-powered async tests."""

    return "asyncio"


@pytest.fixture
async def risk_repository() -> AsyncIterator[RiskRuleRepository]:
    repository, engine = await _create_risk_repository()
    try:
        yield repository
    finally:
        await engine.dispose()


@pytest.fixture
def risk_repository_sync() -> Iterator[RiskRuleRepository]:
    repository, engine = asyncio.run(_create_risk_repository())
    try:
        yield repository
    finally:
        asyncio.run(engine.dispose())


_FIELD_TO_ENV_KEY = {
    "app_name": "RISK_APP_NAME",
    "version": "RISK_APP_VERSION",
    "debug": "RISK_APP_DEBUG",
    "docs_url": "RISK_DOCS_URL",
    "redoc_url": "RISK_REDOC_URL",
    "openapi_url": "RISK_OPENAPI_URL",
    "cors_enabled": "RISK_CORS_ENABLED",
    "cors_allow_origins": "RISK_CORS_ALLOW_ORIGINS",
    "cors_allow_methods": "RISK_CORS_ALLOW_METHODS",
    "cors_allow_headers": "RISK_CORS_ALLOW_HEADERS",
    "request_id_header": "RISK_REQUEST_ID_HEADER",
    "alerts_channel": "RISK_ALERTS_CHANNEL",
    "metrics_channel": "RISK_METRICS_CHANNEL",
    "publish_metrics": "RISK_PUBLISH_METRICS",
    "event_history_limit": "RISK_EVENT_HISTORY_LIMIT",
    "performance_metric_keys": "RISK_PERFORMANCE_METRICS",
    "service_registry_enabled": "RISK_SERVICE_REGISTRY_ENABLED",
    "service_registry_name": "RISK_SERVICE_REGISTRY_NAME",
    "service_registry_scheme": "RISK_SERVICE_REGISTRY_SCHEME",
    "service_registry_host": "RISK_SERVICE_REGISTRY_HOST",
    "service_registry_port": "RISK_SERVICE_REGISTRY_PORT",
    "service_registry_url": "RISK_SERVICE_REGISTRY_URL",
    "service_registry_key": "RISK_SERVICE_REGISTRY_KEY",
    "service_registry_heartbeat": "RISK_SERVICE_REGISTRY_HEARTBEAT",
    "service_registry_registration_attempts": "RISK_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS",
    "market_data_channel_prefix": "MARKET_DATA_REDIS_CHANNEL_PREFIX",
    "market_data_dom_channel": "MARKET_DATA_REDIS_DOM_CHANNEL",
    "market_data_ticker_channel": "MARKET_DATA_REDIS_TICKER_CHANNEL",
    "market_data_ticker_pattern_enabled": "RISK_MARKET_DATA_TICKER_PATTERN_ENABLED",
    "market_data_bar_channel": "MARKET_DATA_REDIS_BAR_CHANNEL",
    "market_data_rest_base_url": "RISK_MARKET_DATA_BASE_URL",
    "market_data_rest_timeout": "RISK_MARKET_DATA_TIMEOUT",
    "market_data_dom_throttle_seconds": "RISK_MARKET_DATA_DOM_THROTTLE_SECONDS",
    "market_data_ticker_throttle_seconds": "RISK_MARKET_DATA_TICKER_THROTTLE_SECONDS",
    "market_data_bar_throttle_seconds": "RISK_MARKET_DATA_BAR_THROTTLE_SECONDS",
    "market_data_retry_interval_seconds": "RISK_MARKET_DATA_RETRY_INTERVAL",
    "market_data_rest_instruments": "RISK_MARKET_DATA_SYMBOLS",
    "orders_channel_prefix": "RISK_ORDERS_CHANNEL_PREFIX",
    "orders_status_channel": "RISK_ORDERS_STATUS_CHANNEL",
    "orders_fill_channel": "RISK_ORDERS_FILL_CHANNEL",
    "orders_rest_base_url": "RISK_ORDERS_BASE_URL",
    "orders_rest_timeout": "RISK_ORDERS_TIMEOUT",
    "account_channel_prefix": "ACCOUNT_REDIS_CHANNEL_PREFIX",
    "account_positions_channel": "ACCOUNT_REDIS_POSITIONS_CHANNEL",
    "price_normalization_rules": "RISK_PRICE_NORMALIZATION_RULES",
}


def _stringify_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, dict):
        return ",".join(f"{key}={value}" for key, value in value.items())
    return str(value)


def _stringify_overrides(key: str, value: object) -> str:
    if key == "market_data_rest_instruments":
        pairs = []
        for symbol, timeframe in value:  # type: ignore[misc]
            if timeframe:
                pairs.append(f"{symbol}:{timeframe}")
            else:
                pairs.append(str(symbol))
        return ",".join(pairs)
    if key == "price_normalization_rules" and isinstance(value, dict):
        return ",".join(f"{symbol}={scale}" for symbol, scale in value.items())
    return _stringify_env_value(value)


@pytest.fixture
def risk_settings_factory() -> Callable[..., RiskServiceSettings]:
    """Factory fixture producing ``RiskServiceSettings`` using env loaders."""

    def factory(**overrides: object) -> RiskServiceSettings:
        env = load_risk_example_defaults()
        for field, value in overrides.items():
            env_key = _FIELD_TO_ENV_KEY.get(field)
            if env_key is None:
                raise KeyError(f"Unsupported RiskServiceSettings override: {field}")
            env[env_key] = _stringify_overrides(field, value)
        return load_risk_service_settings(env)

    return factory
