"""Shared deterministic strategy semantics.

This package contains pure calculation helpers that must behave identically
across Studio simulation, Studio backtest, workflow runtime, and local runners.
"""

from .indicators import (
    adx_series,
    atr_series,
    hma_series,
    infer_interval_seconds_from_timestamps,
    percentile_linear,
    rsi_series,
    wma_series,
)
from .trend_context import (
    TrendBiasContext,
    TrendBiasPoint,
    compute_trend_bias_series,
    latest_trend_at_or_before,
    trend_bias_context_at,
)
from .trendtracker import emit_trendtracker_state_machine_signals

__all__ = [
    "TrendBiasContext",
    "TrendBiasPoint",
    "adx_series",
    "atr_series",
    "compute_trend_bias_series",
    "emit_trendtracker_state_machine_signals",
    "hma_series",
    "infer_interval_seconds_from_timestamps",
    "latest_trend_at_or_before",
    "percentile_linear",
    "rsi_series",
    "trend_bias_context_at",
    "wma_series",
]
