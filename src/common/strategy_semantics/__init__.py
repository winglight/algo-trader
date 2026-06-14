"""Shared deterministic strategy semantics.

This package contains pure calculation helpers that must behave identically
across Studio simulation, Studio backtest, workflow runtime, and local runners.
"""

from .indicators import hma_series, wma_series
from .trend_context import (
    TrendBiasContext,
    TrendBiasPoint,
    compute_trend_bias_series,
    latest_trend_at_or_before,
    trend_bias_context_at,
)

__all__ = [
    "TrendBiasContext",
    "TrendBiasPoint",
    "compute_trend_bias_series",
    "hma_series",
    "latest_trend_at_or_before",
    "trend_bias_context_at",
    "wma_series",
]
