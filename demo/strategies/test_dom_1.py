"""Auto-generated strategy created from DOM optimizer results."""

from __future__ import annotations

from typing import Any, Dict

from src.strategies.dom_strategy import DOMStrategy

BASE_PARAMETERS: Dict[str, Any] = {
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
    "mid_price_offset_ticks": 0.5
}
FEATURE_PARAMETERS: Dict[str, Any] = {
    "stacking": {
        "intensity": 0.4,
        "min_depth": 80
    },
    "pulling": {
        "intensity": 0.3,
        "min_depth": 20
    },
    "wall": {
        "strength": 0.5,
        "min_size": 80
    },
    "cancel_rate": {
        "rate": 1
    },
    "absorption": {
        "index": 0.6
    },
    "sweep": {
        "intensity": 0.7
    },
    "fake_breakout": {
        "prob": 0.55
    },
    "wall_pull_no_follow": {
        "score": 0.6
    },
    "obi_ofi_reversal": {
        "score": 0.85
    },
    "spread": {
        "delta_ticks": 2
    }
}


class TestDom1(DOMStrategy):
    """Auto-generated on 2025-09-24T08:16:50.494158Z via DOM optimizer."""

    source_plan_id: str | None = 'c7651348-2512-4e72-803b-0eb2ebd02322'
    source_task_id: str | None = '72488e35-fd10-4d1a-85c4-dd78d0d851cf'

    def __init__(self, name: str = 'TEST DOM 1') -> None:
        super().__init__(name=name, description="Auto generated DOM optimizer strategy")
        self.base_parameters = dict(BASE_PARAMETERS)
        self.feature_parameters = dict(FEATURE_PARAMETERS)

    def get_configuration(self) -> Dict[str, Any]:
        """Return a copy of the optimization parameters."""

        return {
            "base": dict(self.base_parameters),
            "features": dict(self.feature_parameters),
        }
