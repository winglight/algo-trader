from datetime import UTC, datetime

from ati_shared_sdk.common.simulation_model import build_asset_execution_calibration, estimate_asset_execution


def test_asset_execution_estimate_matches_normal_urgency_contract() -> None:
    estimate = estimate_asset_execution(
        trade_candidate={"quantity": 1, "entry_price": 100.0, "mark_price": 100.0},
        payoff_spec={"horizon_s": 30},
        timeout_ms=2500,
        default_timeout_ms=2500,
        evaluated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert estimate.summary == {
        "ev_pnl": -1.0,
        "p_loss": 0.11,
        "var_95": -7.0,
        "es_95": -9.0,
        "expected_slippage": 1.0,
        "fill_prob_30s": 0.95,
    }
    assert estimate.recommendations["exit_urgency"] == "normal"
    assert estimate.recommendations["suggested_exec_plan"]["order_type"] == "LIMIT"
    assert estimate.diagnostics["latency_ms"] == 20
    assert estimate.diagnostics["evaluated_at"] == "2026-01-01T00:00:00+00:00"


def test_asset_execution_estimate_marks_high_urgency() -> None:
    estimate = estimate_asset_execution(
        trade_candidate={
            "quantity": 10,
            "entry_price": 100.0,
            "mark_price": 102.0,
            "time_in_position_s": 120,
        },
        payoff_spec={"horizon_s": 30},
        timeout_ms=10,
        default_timeout_ms=2500,
        evaluated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert estimate.summary["p_loss"] == 0.4
    assert estimate.summary["expected_slippage"] == 7.25
    assert estimate.recommendations["exit_urgency"] == "high"
    assert estimate.recommendations["suggested_exec_plan"]["order_type"] == "MARKET"
    assert estimate.recommendations["suggested_exec_plan"]["slices"] == 1
    assert estimate.diagnostics["latency_ms"] == 10


def test_asset_execution_uses_empirical_calibration_profile_when_sample_count_is_sufficient() -> None:
    profile = build_asset_execution_calibration(
        [
            {
                "requestedPrice": 100,
                "fillPrice": 100.25,
                "filledQuantity": 1,
                "orderedQuantity": 1,
                "realizedPnl": -2 if index % 2 == 0 else 3,
            }
            for index in range(20)
        ],
        min_samples=20,
    )

    estimate = estimate_asset_execution(
        trade_candidate={"quantity": 1, "entry_price": 100.0, "mark_price": 100.0},
        payoff_spec={"horizon_s": 30, "calibrationProfile": profile},
        evaluated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert profile["calibrated"] is True
    assert estimate.summary["expected_slippage"] == 0.25
    assert estimate.summary["fill_prob_30s"] == 1.0
    assert estimate.summary["p_loss"] == 0.5
    assert estimate.diagnostics["calibrated"] is True
    assert estimate.diagnostics["calibrationSampleCount"] == 20


def test_asset_execution_ignores_insufficient_calibration_without_fabricating_metrics() -> None:
    profile = build_asset_execution_calibration(
        [{"requestedPrice": 100, "fillPrice": 101, "filledQuantity": 1, "orderedQuantity": 1}],
        min_samples=20,
    )

    estimate = estimate_asset_execution(
        trade_candidate={"quantity": 1, "entry_price": 100.0, "mark_price": 100.0},
        payoff_spec={"horizon_s": 30, "calibrationProfile": profile},
        evaluated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert profile["calibrated"] is False
    assert estimate.summary["p_loss"] == 0.11
    assert estimate.summary["fill_prob_30s"] == 0.95
    assert estimate.diagnostics["calibrated"] is False
    assert "calibration profile ignored" in estimate.diagnostics["warnings"][0]
