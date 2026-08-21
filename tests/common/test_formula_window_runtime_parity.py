from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.strategy_semantics.multi_asset import compute_rolling_statistics
from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine


def test_local_trading_runtime_uses_shared_rolling_formula_and_indicator_semantics() -> None:
    """The local StrategySpec service imports this same engine for replay/live runs."""
    bars = [
        {
            "timestamp": f"2026-08-03T00:{index:02d}:00Z",
            "symbol": "LOCAL",
            "open": 100.0 + index,
            "high": 101.0 + index,
            "low": 99.0 + index,
            "close": 100.0 + index,
            "volume": 1000.0,
        }
        for index in range(10)
    ]
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack",
            config={
                "version": "indicator_pack.v2",
                "features": [
                    {"type": "wma", "inputs": {"source": "close"}, "params": {"length": 3}, "outputs": ["wma3"]},
                    {"type": "linear_regression", "inputs": {"source": "wma3"}, "params": {"length": 4}, "outputs": ["trend", "slope", "intercept", "r2", "correlation"]},
                ],
                "derivedFeatures": {
                    "sum5": "rolling_sum(close, 5)",
                    "mean5": "rolling_mean(close, 5)",
                    "std5": "rolling_std(close, 5)",
                },
            },
            resolved_inputs={"bars": bars},
        )
    )

    assert run.status == "completed", run.error
    latest = run.output["data"]["latest"]
    assert latest["wma3"] == pytest.approx((107.0 + 2 * 108.0 + 3 * 109.0) / 6.0)
    assert latest["slope"] == pytest.approx(1.0)
    assert latest["sum5"] == pytest.approx(535.0)
    assert latest["mean5"] == pytest.approx(107.0)
    assert latest["std5"] == pytest.approx(2.0**0.5)


def test_local_trading_runtime_accepts_indicator_float_and_null_warmup_in_rolling_statistics() -> None:
    rows = compute_rolling_statistics(
        [{"ratio": None}, {"ratio": 1.0}, {"ratio": 2.0}, {"ratio": 3.0}],
        config={
            "version": "feature_rolling_statistics.v1",
            "valueField": "ratio",
            "window": 3,
            "minimumPeriods": 2,
        },
    )

    assert rows[0]["rollingWindowCount"] == 0
    assert rows[0]["zScoreDecimal"] is None
    assert rows[2]["rollingMeanDecimal"] == "1.5"
    assert rows[2]["zScoreDecimal"] == "1"


def test_local_trading_runtime_state_machine_consumes_decimal_string_features() -> None:
    result = scan_state_machine(
        [
            {
                "symbol": "SPY",
                "timestamp": "2026-08-21T00:00:00Z",
                "timeframe": "15m",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000.0,
                "rollingStdDevDecimal": "0.25",
                "zScoreDecimal": "1.5",
            }
        ],
        {
            "version": "feature_state_machine.v1",
            "partitionBy": ["symbol"],
            "orderBy": "timestamp",
            "evaluation": {
                "trigger": "bar_close",
                "transitionPolicy": "first_match",
                "assignments": "simultaneous",
                "nullConditionPolicy": "false",
            },
            "parameters": {"alpha": 0.5},
            "machines": [
                {
                    "id": "smoother",
                    "initialState": "ready",
                    "variables": {"value": {"type": "number", "initial": None}},
                    "transitions": [
                        {
                            "id": "update",
                            "from": "ready",
                            "to": "ready",
                            "when": "rollingStdDevDecimal > 0",
                            "set": {"value": "parameters.alpha * zScoreDecimal"},
                        }
                    ],
                }
            ],
            "exports": {"value": "machine.smoother.variables.value"},
        },
    )

    assert result.feature_rows[0]["value"] == pytest.approx(0.75)
