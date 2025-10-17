"""Shared helpers for Redis pub/sub channel configuration across services."""

from __future__ import annotations

import os
from typing import Mapping

from _env_shared import load_shared_env_values
from src.account.config import (
    load_account_example_defaults,
    load_account_settings,
)
from src.market_data.config import (
    load_market_data_example_defaults,
    load_market_data_settings,
)
from src.orders.config import (
    load_orders_example_defaults,
    load_orders_settings,
)

__all__ = [
    "MARKET_CHANNEL_ENV_VARS",
    "resolve_market_data_channels",
    "resolve_orders_channels",
    "resolve_account_channels",
]


# Environment variable names that control market data publication channels.
MARKET_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "MARKET_DATA_REDIS_CHANNEL_PREFIX",
    "MARKET_DATA_REDIS_DOM_CHANNEL",
    "MARKET_DATA_REDIS_TICKER_CHANNEL",
    "MARKET_DATA_REDIS_BAR_CHANNEL",
)


def resolve_market_data_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the effective market data channel configuration.

    The helper inspects the active process environment *and* values defined in
    the project level ``.env`` file. This ensures that when services rely on the
    generated ``config/*_service.env`` files they inherit the same Redis channel
    names that were configured for the Market Data service.
    """

    baseline = load_market_data_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    shared_overrides = load_shared_env_values(MARKET_CHANNEL_ENV_VARS, prefer_env=False)
    for key, value in shared_overrides.items():
        if value and not merged_env.get(key):
            merged_env[key] = value

    settings = load_market_data_settings(merged_env)
    return {
        "MARKET_DATA_REDIS_CHANNEL_PREFIX": settings.redis_channel_prefix,
        "MARKET_DATA_REDIS_DOM_CHANNEL": settings.redis_dom_channel,
        "MARKET_DATA_REDIS_TICKER_CHANNEL": settings.redis_ticker_channel,
        "MARKET_DATA_REDIS_BAR_CHANNEL": settings.redis_bar_channel,
    }


ORDERS_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "ORDERS_REDIS_CHANNEL_PREFIX",
    "ORDERS_REDIS_STATUS_CHANNEL",
    "ORDERS_REDIS_FILL_CHANNEL",
)


def resolve_orders_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the effective Orders service channel configuration."""

    baseline = load_orders_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    settings = load_orders_settings(merged_env)
    return {
        "ORDERS_REDIS_CHANNEL_PREFIX": settings.redis_channel_prefix,
        "ORDERS_REDIS_STATUS_CHANNEL": settings.redis_status_channel,
        "ORDERS_REDIS_FILL_CHANNEL": settings.redis_fill_channel,
    }


ACCOUNT_CHANNEL_ENV_VARS: tuple[str, ...] = (
    "ACCOUNT_REDIS_CHANNEL_PREFIX",
    "ACCOUNT_REDIS_ACCOUNT_CHANNEL",
    "ACCOUNT_REDIS_POSITIONS_CHANNEL",
)


def resolve_account_channels(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the effective Account service channel configuration."""

    baseline = load_account_example_defaults()
    merged_env: dict[str, str] = dict(baseline)
    merged_env.update(os.environ)
    if env:
        merged_env.update(env)

    settings = load_account_settings(merged_env)
    return {
        "ACCOUNT_REDIS_CHANNEL_PREFIX": settings.redis_channel_prefix,
        "ACCOUNT_REDIS_ACCOUNT_CHANNEL": settings.redis_account_channel,
        "ACCOUNT_REDIS_POSITIONS_CHANNEL": settings.redis_positions_channel,
    }

