"""Strategy module public exports."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from .base import BaseStrategy, StrategyManager, StrategyRegistrationError, StrategyError
from .schedule import TimeWindow, StrategySchedule, StrategyRuntimeConfig
from .registry import StrategyRegistry, StrategyConfigModel, StrategyScheduleModel, TimeWindowModel
from .runner import StrategyRunner
from .metrics import (
    FillEvent,
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from .metrics_store import RedisMetricsStore
from .performance_repository import StrategyPerformanceRepository
from .runtime import DomRuntimeTelemetryService
from .playback import PlaybackEvent, StrategyPlaybackEngine, StrategyPlaybackReport

if TYPE_CHECKING:  # pragma: no cover - import only for typing to avoid circular deps
    from .templates import DomMomentumStrategy, MeanReversionStrategy  # noqa: F401

__all__ = [
    "TimeWindow",
    "StrategySchedule",
    "StrategyRuntimeConfig",
    "BaseStrategy",
    "StrategyManager",
    "StrategyRegistrationError",
    "StrategyError",
    "StrategyRegistry",
    "StrategyConfigModel",
    "StrategyScheduleModel",
    "TimeWindowModel",
    "StrategyRunner",
    "PlaybackEvent",
    "StrategyPlaybackEngine",
    "StrategyPlaybackReport",
    "DomMomentumStrategy",
    "MeanReversionStrategy",
    "FillEvent",
    "InMemoryMetricsStore",
    "StrategyMetricsScheduler",
    "StrategyPerformanceService",
    "StrategyPerformanceRepository",
    "RedisMetricsStore",
    "DomRuntimeTelemetryService",
]


def __getattr__(name: str) -> Any:  # pragma: no cover - thin import proxy
    if name in {"DomMomentumStrategy", "MeanReversionStrategy"}:
        module = import_module("src.strategy.templates")
        return getattr(module, name)
    raise AttributeError(f"module 'src.strategy' has no attribute {name!r}")
