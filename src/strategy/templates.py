"""Backward compatible re-exports for built-in strategy templates."""

from __future__ import annotations

from src.strategies.templates import (  # noqa: F401
    DomMomentumStrategy,
    MeanReversionStrategy,
    StrategySignal,
    StrategyTemplate,
)

__all__ = [
    "StrategySignal",
    "StrategyTemplate",
    "DomMomentumStrategy",
    "MeanReversionStrategy",
]
