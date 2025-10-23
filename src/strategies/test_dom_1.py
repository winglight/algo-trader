"""Auto-generated DOM optimiser strategy migrated from the demo package."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping
from src.strategy.types import StrategyIdentifier
from .dom_strategy import DomStrategy

__all__ = ["TestDom1"]


_BASE_PARAMETERS: Dict[str, Any] = {
    "long_thresholds": 0.85,
    "short_thresholds": -0.8,
    "persistence_seconds": 4,
    "cooldown_threshold": 0.1,
    "window": 8000,
    "max_levels": 20,
    "depth_rows": 15,
    "obi5_threshold": 0.6,
    "obi5_window_seconds": 10,
    "ofi_threshold": 0,
    "ofi_window_seconds": 20,
    "trend_score_long": 0.9,
    "trend_score_short": -0.7,
    "trend_smoothing_window": 30,
    "cvd_delta": 800,
    "cvd_window_seconds": 45,
    "mid_price_offset_ticks": 0.5,
}

_FEATURE_PARAMETERS: Dict[str, Any] = {
    "stacking": {"intensity": 0.4, "min_depth": 80},
    "pulling": {"intensity": 0.3, "min_depth": 20},
    "wall": {"strength": 0.5, "min_size": 80},
    "cancel_rate": {"rate": 1},
    "absorption": {"index": 0.6},
    "sweep": {"intensity": 0.7},
    "fake_breakout": {"prob": 0.55},
    "wall_pull_no_follow": {"score": 0.6},
    "obi_ofi_reversal": {"score": 0.85},
    "spread": {"delta_ticks": 2},
}


def _copy_nested(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Create a shallow copy ensuring nested mappings are duplicated."""

    cloned: Dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, Mapping):
            cloned[key] = dict(value)
        else:
            cloned[key] = value
    return cloned


@dataclass
class TestDom1(DomStrategy):
    """Optimiser-generated DOM strategy leveraging :class:`DomStrategy`."""

    name: str = "Test DOM 1"
    identifier: StrategyIdentifier = "test_dom_1"
    strategy_type: str = "test_dom_1"
    description: str = "Auto generated DOM optimizer strategy"
    file_path: str = "src/strategies/test_dom_1.py"

    optimizer_base_parameters: Dict[str, Any] = field(
        default_factory=lambda: dict(_BASE_PARAMETERS)
    )
    optimizer_feature_parameters: Dict[str, Any] = field(
        default_factory=lambda: _copy_nested(_FEATURE_PARAMETERS)
    )

    def get_configuration(self) -> Dict[str, Any]:
        """Expose the optimiser configuration for downstream tooling."""

        return {
            "base": dict(self.optimizer_base_parameters),
            "features": _copy_nested(self.optimizer_feature_parameters),
        }
