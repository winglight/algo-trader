"""Strategy module public exports."""

from __future__ import annotations

from typing import Any

_LAZY_EXPORTS = {
    "BaseStrategy": (".base", "BaseStrategy"),
    "StrategyManager": (".base", "StrategyManager"),
    "StrategyRegistrationError": (".base", "StrategyRegistrationError"),
    "StrategyError": (".base", "StrategyError"),
    "TimeWindow": (".schedule", "TimeWindow"),
    "StrategySchedule": (".schedule", "StrategySchedule"),
    "StrategyRuntimeConfig": (".schedule", "StrategyRuntimeConfig"),
    "StrategyRegistry": (".registry", "StrategyRegistry"),
    "StrategyConfigModel": (".registry", "StrategyConfigModel"),
    "StrategyScheduleModel": (".registry", "StrategyScheduleModel"),
    "TimeWindowModel": (".registry", "TimeWindowModel"),
    "StrategyRunner": (".runner", "StrategyRunner"),
    "PlaybackEvent": (".playback", "PlaybackEvent"),
    "StrategyPlaybackEngine": (".playback", "StrategyPlaybackEngine"),
    "StrategyPlaybackReport": (".playback", "StrategyPlaybackReport"),
    "FillEvent": (".metrics", "FillEvent"),
    "InMemoryMetricsStore": (".metrics", "InMemoryMetricsStore"),
    "StrategyMetricsScheduler": (".metrics", "StrategyMetricsScheduler"),
    "StrategyPerformanceService": (".metrics", "StrategyPerformanceService"),
    "StrategyPerformanceRepository": (".performance_repository", "StrategyPerformanceRepository"),
    "RedisMetricsStore": (".metrics_store", "RedisMetricsStore"),
    "DomRuntimeTelemetryService": (".runtime", "DomRuntimeTelemetryService"),
    "DomMomentumStrategy": (".templates", "DomMomentumStrategy"),
    "MeanReversionStrategy": (".templates", "MeanReversionStrategy"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module_name, attr = target
    from importlib import import_module
    mod = import_module(module_name, package=__name__)
    value = getattr(mod, attr)
    globals()[name] = value
    return value
