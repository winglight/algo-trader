"""Shared helpers for Redis pub/sub channel configuration across services."""

from __future__ import annotations

import os
from typing import Mapping

from _env_shared import load_shared_env_values
from src.market_data.config import (
    load_market_data_example_defaults,
    load_market_data_settings,
)

__all__ = [
    "MARKET_CHANNEL_ENV_VARS",
    "resolve_market_data_channels",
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

