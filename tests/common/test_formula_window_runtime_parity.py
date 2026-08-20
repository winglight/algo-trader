from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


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
