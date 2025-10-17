from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable, Dict

import pytest

from src.account.config import (
    AccountServiceSettings,
    load_account_example_defaults,
    load_account_settings,
)


def _stringify_override_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)
    if isinstance(value, Mapping):
        return ",".join(f"{key}={value}" for key, value in value.items())
    return str(value)


@pytest.fixture
def account_settings_factory() -> Callable[[Dict[str, Any] | Mapping[str, Any] | None], AccountServiceSettings]:
    def factory(overrides: Dict[str, Any] | Mapping[str, Any] | None = None) -> AccountServiceSettings:
        env = dict(load_account_example_defaults())
        if overrides:
            env.update({key: _stringify_override_value(value) for key, value in overrides.items()})
        return load_account_settings(env)

    return factory
