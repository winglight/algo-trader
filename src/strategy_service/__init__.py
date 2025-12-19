"""Strategy service package exports."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import-time conveniences
    from .application import create_app
    from .config import StrategyServiceSettings, load_strategy_service_settings
    from .monitoring import StrategyServiceMonitor

__all__ = [
    "StrategyServiceSettings",
    "load_strategy_service_settings",
    "create_app",
    "StrategyServiceMonitor",
]


def __getattr__(name: str) -> Any:
    if name == "create_app":
        from .application import create_app as _create_app
        return _create_app
    if name == "StrategyServiceSettings":
        from .config import StrategyServiceSettings as _settings
        return _settings
    if name == "load_strategy_service_settings":
        from .config import load_strategy_service_settings as _loader
        return _loader
    if name == "StrategyServiceMonitor":
        from .monitoring import StrategyServiceMonitor as _monitor
        return _monitor
    raise AttributeError(name)
