from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.common.risk_semantics import evaluate_mtf_alignment
from src.common.strategy_semantics import (
    atr_series,
    compute_trend_bias_series,
    emit_combined_rsi_pivot_reversal_signals,
    emit_trendtracker_state_machine_signals,
    evaluate_basic_signal_rule,
    evaluate_combined_rsi_pivot_reversal,
    evaluate_volatility_range_gate,
    latest_trend_at_or_before,
    trend_bias_context_at,
)
from src.strategy_studio_service.backtest_runner import StudioBacktestRunner
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowNode
from src.strategy_studio_service.simulation_runner import StudioSimulationRunner
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine, WorkflowExecutionContext


def _convex_up_bars(count: int, *, start: datetime, step: timedelta) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    for index in range(count):
        close = 100.0 + float(index * index)
        timestamp = start + (step * index)
        bars.append(
            {
                "timestamp": timestamp,
                "time": timestamp,
                "open": close - 0.5,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 1000 + index,
            }
        )
    return bars


def _trend_reversal_bars(count: int, *, start: datetime, step: timedelta) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    midpoint = max(count // 2, 1)
    for index in range(count):
        if index < midpoint:
            close = 100.0 + (index * 0.75)
        else:
            close = 100.0 + (midpoint * 0.75) - ((index - midpoint) * 0.75)
        timestamp = start + (step * index)
        bars.append(
            {
                "timestamp": timestamp,
                "time": timestamp,
                "open": close - 0.25,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": 1000 + index,
            }
        )
    return bars


def test_trend_bias_context_matches_backtest_and_simulation_adapters() -> None:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    bars = _convex_up_bars(20, start=start, step=timedelta(hours=1))
    timestamp = start + timedelta(hours=19)
    config = {"hmaLen": 8}
    shared = trend_bias_context_at(bars, timestamp.isoformat(), config)
    series = compute_trend_bias_series(bars, config)

    backtest = object.__new__(StudioBacktestRunner)
    simulation = object.__new__(StudioSimulationRunner)

    backtest_series = backtest._compute_trend_bias_series(bars, config)
    backtest_bias = backtest._latest_trend_at_or_before(backtest_series, timestamp)
    simulation_bias, simulation_status = simulation._trend_bias_context_at(bars, timestamp.isoformat(), config)

    assert shared.status == "ready"
    assert shared.bias == "long"
    assert latest_trend_at_or_before(series, timestamp) == "long"
    assert backtest_bias == shared.bias
    assert simulation_bias == shared.bias
    assert simulation_status == shared.status


def test_trend_bias_context_distinguishes_warmup_from_missing_bars() -> None:
    start = datetime(2026, 4, 13, tzinfo=timezone.utc)
    warmup = trend_bias_context_at(
        _convex_up_bars(3, start=start, step=timedelta(hours=1)),
        (start + timedelta(hours=2)).isoformat(),
        {"hmaLen": 8},
    )
    no_bars = trend_bias_context_at([], start.isoformat(), {"hmaLen": 8})

    assert warmup.status == "warmup"
    assert warmup.bias is None
    assert no_bars.status == "no_bars"
    assert no_bars.bias is None


def test_atr_series_emits_first_value_at_exact_period_and_ignores_intraday_gap() -> None:
    start = datetime(2026, 6, 12, 14, 0, tzinfo=timezone.utc)
    timestamps = [start + timedelta(minutes=5 * index) for index in range(13)]
    timestamps.append(start + timedelta(days=3))

    highs = [105.0] * 13 + [205.0]
    lows = [95.0] * 13 + [195.0]
    closes = [100.0] * 13 + [200.0]

    values = atr_series(highs, lows, closes, 14, timestamps=timestamps)

    assert values[-1] == 10.0


def test_volatility_range_gate_matches_backtest_adapter() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [
        {
            "timestamp": start + timedelta(minutes=5 * index),
            "time": start + timedelta(minutes=5 * index),
            "open": 100.0 + index * 0.02,
            "high": 100.2 + index * 0.02,
            "low": 99.9 + index * 0.02,
            "close": 100.05 + index * 0.02,
            "volume": 1000,
        }
        for index in range(30)
    ]
    config = {
        "atrLen": 14,
        "rangeLookback": 12,
        "minAtrPoints": 1,
        "minRangePoints": 5,
        "minRangeAtr": 2.2,
        "minBodyAtrRatio": 0.18,
        "minDirectionalEfficiency": 0.32,
    }
    signal = {
        "symbol": "MNQ",
        "action": "BUY",
        "side": "BUY",
        "timestamp": bars[-1]["timestamp"],
        "price": bars[-1]["close"],
    }
    workflow = SimpleNamespace(
        nodes=[
            SimpleNamespace(
                node_id="volatility_gate",
                type="risk.volatility_range_gate",
                config=config,
            )
        ]
    )

    shared = evaluate_volatility_range_gate(bars, config, signal_timestamp=signal["timestamp"])
    backtest = object.__new__(StudioBacktestRunner)._apply_volatility_range_gate_to_signals(
        [None] * (len(bars) - 1) + [signal],
        bars=bars,
        workflow=workflow,
    )[-1]

    assert shared["decision"] == "block"
    assert backtest["preEntryRisk"]["reasons"] == shared["reasons"]
    assert backtest["preEntryRisk"]["diagnostics"] == shared["diagnostics"]


def test_shared_mtf_alignment_blocks_missing_htf_only_when_configured() -> None:
    neutral = evaluate_mtf_alignment(
        direction="long",
        primary_bias="long",
        higher_bias=None,
        require_alignment=True,
        block_on_misalignment=True,
        block_on_missing_htf=False,
    )
    blocked = evaluate_mtf_alignment(
        direction="long",
        primary_bias="long",
        higher_bias=None,
        require_alignment=True,
        block_on_misalignment=True,
        block_on_missing_htf=True,
    )

    assert neutral.state == "pass"
    assert neutral.hard_failures == ()
    assert blocked.state == "missing"
    assert blocked.hard_failures == ("MTF higher-timeframe trend input missing.",)


def test_trendtracker_signal_emission_matches_simulation_and_backtest_adapters() -> None:
    bars = _trend_reversal_bars(
        220,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {
        "hmaLen": 10,
        "rsiLen": 6,
        "adxLen": 6,
        "adxSmooth": 6,
        "useAdxFilter": False,
        "autoLen": 20,
        "capFloor": 0.01,
        "minBarsConfirm": 1,
        "slopeLookback": 2,
    }
    request = SimpleNamespace(symbols=["MNQ"])
    common = emit_trendtracker_state_machine_signals(
        bars,
        config,
        symbol="MNQ",
        replay_source="test",
    )
    simulation = object.__new__(StudioSimulationRunner)._compute_trendtracker_2_pro_signals(
        bars,
        request,
        config,
        "baseline",
    )
    backtest = object.__new__(StudioBacktestRunner)._compute_trendtracker_2_pro_signals(
        bars,
        request,
        config,
        "long_short",
    )
    backtest_compact = [dict(item) for item in backtest if item is not None]

    assert [item["action"] for item in common] == ["SELL"]
    assert all(int(item["barIndex"]) >= 79 for item in common)
    assert [item["action"] for item in simulation] == [item["action"] for item in common]
    assert [item["barIndex"] for item in simulation] == [item["barIndex"] for item in common]
    assert [item["action"] for item in backtest_compact] == [item["action"] for item in common]
    assert [item["barIndex"] for item in backtest_compact] == [item["barIndex"] for item in common]


def test_mnq_trendtracker_alias_matches_backtest_adapter() -> None:
    bars = _trend_reversal_bars(
        220,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {
        "strategyType": "mnq_trend_tracker_pro",
        "hmaLen": 10,
        "rsiLen": 6,
        "adxLen": 6,
        "adxSmooth": 6,
        "useAdxFilter": False,
        "autoLen": 20,
        "capFloor": 0.01,
        "minBarsConfirm": 1,
        "slopeLookback": 2,
    }
    request = SimpleNamespace(symbols=["MNQ"])

    common = emit_trendtracker_state_machine_signals(
        bars,
        config,
        symbol="MNQ",
        replay_source="test",
    )
    backtest = object.__new__(StudioBacktestRunner)._compute_signal_rule_engine_signals(
        bars,
        request,
        config,
        config,
    )
    backtest_compact = [dict(item) for item in backtest if item is not None]

    assert [item["action"] for item in backtest_compact] == [item["action"] for item in common]
    assert [item["barIndex"] for item in backtest_compact] == [item["barIndex"] for item in common]


def test_combined_rsi_pivot_signal_emission_matches_backtest_adapter() -> None:
    bars = _trend_reversal_bars(
        120,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {"strategyType": "combined_rsi_pivot_reversal", "direction": "long_short", "rsiLen": 6}
    request = SimpleNamespace(symbols=["MNQ"])

    common = emit_combined_rsi_pivot_reversal_signals(
        bars,
        config,
        symbol="MNQ",
        direction="long_short",
        replay_source="test",
    )
    backtest = object.__new__(StudioBacktestRunner)._compute_combined_rsi_pivot_reversal_signals(
        bars,
        request,
        config,
    )
    backtest_compact = [dict(item) for item in backtest if item is not None]

    assert [item["action"] for item in backtest_compact] == [item["action"] for item in common]
    assert [item["barIndex"] for item in backtest_compact] == [item["barIndex"] for item in common]
    assert [item["reason"] for item in backtest_compact] == [item["reason"] for item in common]


def test_combined_rsi_pivot_decision_matches_workflow_adapter() -> None:
    bars = _trend_reversal_bars(
        120,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {"strategyType": "combined_rsi_pivot_reversal", "rsiLen": 6}
    latest = {"symbol": "MNQ"}

    shared = evaluate_combined_rsi_pivot_reversal(bars, config, latest=latest)
    workflow = object.__new__(StrategyStudioWorkflowEngine)._evaluate_combined_rsi_pivot_reversal_rule(
        node=SimpleNamespace(config=config),
        bars=bars,
        latest=latest,
    )

    assert workflow["action"] == shared["action"]
    assert workflow["reason"] == shared["reason"]
    assert workflow["trace"] == shared["trace"]


@pytest.mark.asyncio
async def test_basic_signal_rule_decision_matches_workflow_adapter() -> None:
    latest = {
        "symbol": "SPY",
        "close": 105.0,
        "hma": 100.0,
        "rsi": 60.0,
        "adx": 20.0,
        "atr": 1.5,
        "timestamp": "2026-03-11T14:40:00+00:00",
    }
    config = {"strategyType": "stock_swing_trend_breakout_research", "direction": "long_only"}
    shared = evaluate_basic_signal_rule(
        strategy_type="stock_swing_trend_breakout_research",
        close=105.0,
        hma=100.0,
        rsi=60.0,
        adx=20.0,
        atr=1.5,
        direction="long_only",
    )
    workflow = await object.__new__(StrategyStudioWorkflowEngine)._execute_signal_rule_engine(
        StrategyStudioWorkflowNode(
            nodeId="decision",
            type="decision.signal_rule_engine",
            title="Decision",
            config=config,
        ),
        {"features": {"data": {"latest": latest}}},
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-basic-signal", name="Basic Signal"),
            inputs={},
            variables={},
        ),
    )

    assert workflow["data"]["action"] == shared["action"]
    assert workflow["data"]["reason"] == shared["reason"]
    assert workflow["data"]["confidence"] == shared["confidence"]
    assert workflow["trace"] == shared["trace"]
