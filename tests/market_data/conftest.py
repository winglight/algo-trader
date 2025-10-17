from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Callable

import pytest

from src.market_data import MarketDataApiSettings, MarketDataServiceSettings
from src.market_data.config import (
    load_market_data_api_settings,
    load_market_data_example_defaults,
    load_market_data_settings,
)


def _stringify_env_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    if isinstance(value, Mapping):
        return ",".join(f"{key}={value}" for key, value in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return ",".join(str(item) for item in value)
    return str(value)


def _build_env(overrides: Mapping[str, Any] | None) -> dict[str, str]:
    env = load_market_data_example_defaults()
    if overrides:
        env.update({key: _stringify_env_value(value) for key, value in overrides.items()})
    return env


@pytest.fixture
def market_data_service_settings_factory() -> Callable[
    [Mapping[str, Any] | None], MarketDataServiceSettings
]:
    def factory(
        overrides: Mapping[str, Any] | None = None,
    ) -> MarketDataServiceSettings:
        env = _build_env(overrides)
        return load_market_data_settings(env)

    return factory


@pytest.fixture
def market_data_api_settings_factory() -> Callable[
    [Mapping[str, Any] | None], MarketDataApiSettings
]:
    def factory(
        overrides: Mapping[str, Any] | None = None,
    ) -> MarketDataApiSettings:
        env = _build_env(overrides)
        return load_market_data_api_settings(env)

    return factory
