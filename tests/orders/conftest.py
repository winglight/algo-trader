from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from src.orders.config import (
    OrdersServiceSettings,
    load_orders_example_defaults,
    load_orders_settings,
)


@pytest.fixture
def orders_settings_factory() -> Callable[[dict[str, Any] | None], OrdersServiceSettings]:
    """Return a factory for :class:`OrdersServiceSettings` loaded from defaults."""

    def factory(overrides: dict[str, Any] | None = None) -> OrdersServiceSettings:
        env = load_orders_example_defaults()
        if overrides:
            env.update({key: str(value) for key, value in overrides.items()})
        return load_orders_settings(env)

    return factory
