from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from src.optimizer_service.config import (
    OptimizerServiceSettings,
    load_optimizer_example_defaults,
    load_optimizer_service_settings,
)

_FIELD_TO_ENV: dict[str, str] = {
    "market_data_dom_subdirectory": "OPTIMIZER_MARKET_DATA_DOM_SUBDIR",
    "queue_name": "OPTIMIZER_QUEUE_NAME",
    "queue_max_size": "OPTIMIZER_QUEUE_MAX_SIZE",
    "queue_visibility_timeout": "OPTIMIZER_QUEUE_VISIBILITY_TIMEOUT",
    "queue_max_attempts": "OPTIMIZER_QUEUE_MAX_ATTEMPTS",
    "queue_base_delay": "OPTIMIZER_QUEUE_BASE_DELAY",
    "queue_backoff_multiplier": "OPTIMIZER_QUEUE_BACKOFF_MULTIPLIER",
    "queue_max_delay": "OPTIMIZER_QUEUE_MAX_DELAY",
}


def _stringify_env_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, dict):
        return ",".join(f"{key}={val}" for key, val in value.items())
    return str(value)


@pytest.fixture
def optimizer_settings_factory() -> Callable[..., OptimizerServiceSettings]:
    """Return a factory that loads ``OptimizerServiceSettings`` with overrides."""

    def factory(**overrides: Any) -> OptimizerServiceSettings:
        env_overrides = overrides.pop("env_overrides", None)

        env_map: dict[str, str] = dict(load_optimizer_example_defaults())
        if env_overrides:
            for key, value in env_overrides.items():
                env_map[key] = _stringify_env_value(value)

        for field, value in overrides.items():
            env_key = _FIELD_TO_ENV.get(field)
            if env_key is None:
                env_key = f"OPTIMIZER_{field.upper()}"
            env_map[env_key] = _stringify_env_value(value)

        return load_optimizer_service_settings(env_map)

    return factory
