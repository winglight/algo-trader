from __future__ import annotations

from strategy_spec_service.runtime_drift import classify_runtime_drift, requires_immediate_pause
from strategy_spec_service.runtime_evaluation_schemas import StrategySpecRuntimeDriftThresholds


def _thresholds() -> StrategySpecRuntimeDriftThresholds:
    return StrategySpecRuntimeDriftThresholds()


def test_frozen_spec_mismatch_pauses_before_minimum_sample() -> None:
    result = classify_runtime_drift(
        paper={"tradeCount": 0, "specHash": "paper-spec"},
        baseline={"tradeCount": 40, "specHash": "frozen-spec", "paperOnly": True},
        thresholds=_thresholds(),
        min_trades=30,
    )

    assert result["driftType"] == "logic_drift"
    assert result["details"]["reasonCode"] == "SPEC_HASH_MISMATCH"
    assert result["details"]["immediatePause"] is True


def test_paper_only_cohort_rejects_explicit_live_mode_before_minimum_sample() -> None:
    result = classify_runtime_drift(
        paper={"tradeCount": 0, "specHash": "same", "executionMode": "live"},
        baseline={"tradeCount": 40, "specHash": "same", "paperOnly": True},
        thresholds=_thresholds(),
        min_trades=30,
    )

    assert result["driftType"] == "logic_drift"
    assert result["details"]["reasonCode"] == "PAPER_MODE_MISMATCH"
    assert result["details"]["immediatePause"] is True


def test_matching_paper_cohort_without_trades_remains_insufficient_data() -> None:
    result = classify_runtime_drift(
        paper={"tradeCount": 0, "specHash": "same", "executionMode": "paper"},
        baseline={"tradeCount": 40, "specHash": "same", "paperOnly": True},
        thresholds=_thresholds(),
        min_trades=30,
    )

    assert result["driftType"] == "insufficient_data"
    assert result["details"]["baselineConfigured"] is True


def test_structural_drift_recommends_pause_even_before_minimum_sample() -> None:
    assert requires_immediate_pause("logic_drift") is True
    assert requires_immediate_pause("insufficient_data") is False
