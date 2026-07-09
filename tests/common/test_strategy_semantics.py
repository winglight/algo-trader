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
    evaluate_ae_smf_liquidity_sweep,
    evaluate_basic_signal_rule,
    evaluate_combined_rsi_pivot_reversal,
    evaluate_volatility_range_gate,
    latest_trend_at_or_before,
    trend_bias_context_at,
)
from src.common.strategy_semantics.signal_rule_engine_dsl import SignalRuleEngineDslError
from src.common.strategy_semantics.signal_rule_engine_dsl import evaluate_signal_rule_engine_vectorized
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


def _ae_smf_bars() -> list[dict[str, object]]:
    import math

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars: list[dict[str, object]] = []
    for index in range(100):
        close = 100.0 + (math.sin(index / 4) * 4.0) + (index * 0.02)
        high = close + 1.0
        low = close - 1.0
        if index == 55:
            low = 92.0
            close = 96.0
            high = 99.0
        if index == 70:
            high = 108.0
            close = 104.0
            low = 101.0
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp,
                "time": timestamp,
                "open": close,
                "high": high,
                "low": low,
                "close": close,
                "volume": 1000,
            }
        )
    return bars


def _ae_smf_indicator_config() -> dict[str, object]:
    return {
        "features": [
            {"type": "ATR", "length": 14},
            {"type": "pivot_high_low", "pivLen": 4},
            {"type": "confirmed_pivot_pools", "maxPools": 8, "removeTakenPools": False},
            {"type": "liquidity_sweep"},
            {"type": "online_draw_on_liquidity_feature_set", "warmupBars": 10},
            {"type": "ucb_threshold_by_trend_strength_regime", "thrBase": 0.55, "thrStep": 0.04, "thresholdArms": 5},
        ]
    }


def _ae_smf_signal_config(**thresholds: float) -> dict[str, object]:
    config: dict[str, object] = {
        "evaluation": {"warmupBars": 10, "direction": "long_short"},
        "rules": [
            {
                "signal": "long",
                "all": [
                    "bullishSellsideSweep == true",
                    "pBuy >= adaptiveThreshold",
                    "pdPos < 0.5",
                    "nearestBuysidePool.exists == true",
                    "barIndex >= warmupBars",
                ],
            },
            {
                "signal": "short",
                "all": [
                    "bearishBuysideSweep == true",
                    "pBuy <= 1 - adaptiveThreshold",
                    "pdPos > 0.5",
                    "nearestSellsidePool.exists == true",
                    "barIndex >= warmupBars",
                ],
            },
        ],
    }
    if thresholds:
        config["thresholds"] = thresholds
    return config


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


def test_trendtracker_signal_emission_stays_in_shared_semantics_not_runner_adapters() -> None:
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
    common = emit_trendtracker_state_machine_signals(
        bars,
        config,
        symbol="MNQ",
        replay_source="test",
    )

    assert [item["action"] for item in common] == ["SELL"]
    assert all(int(item["barIndex"]) >= 79 for item in common)
    assert not hasattr(StudioSimulationRunner, "_compute_trendtracker_2_pro_signals")
    assert not hasattr(StudioBacktestRunner, "_compute_trendtracker_2_pro_signals")


def test_signal_rule_engine_backtest_requires_workflow_dsl_path() -> None:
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

    with pytest.raises(ValueError, match="workflow-backed decision.signal_rule_engine DSL path"):
        object.__new__(StudioBacktestRunner)._compute_signal_rule_engine_signals(
            bars,
            request,
            config,
            config,
        )


def test_combined_rsi_pivot_signal_emission_stays_in_shared_semantics_not_backtest_adapter() -> None:
    bars = _trend_reversal_bars(
        120,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {"strategyType": "combined_rsi_pivot_reversal", "direction": "long_short", "rsiLen": 6}
    common = emit_combined_rsi_pivot_reversal_signals(
        bars,
        config,
        symbol="MNQ",
        direction="long_short",
        replay_source="test",
    )

    assert isinstance(common, list)
    assert not hasattr(StudioBacktestRunner, "_compute_combined_rsi_pivot_reversal_signals")


def test_ae_smf_shared_semantics_supports_configurable_pbuy_thresholds() -> None:
    bars = _ae_smf_bars()
    indicator_config = _ae_smf_indicator_config()
    base = evaluate_ae_smf_liquidity_sweep(
        bars,
        indicator_config,
        _ae_smf_signal_config(pBuyLong=0.55),
        symbol="MNQ",
    )
    strict = evaluate_ae_smf_liquidity_sweep(
        bars,
        indicator_config,
        _ae_smf_signal_config(pBuyLong=0.9),
        symbol="MNQ",
    )

    assert any(item["action"] == "BUY" and item["barIndex"] == 55 for item in base.signals)
    assert not any(item["action"] == "BUY" and item["barIndex"] == 55 for item in strict.signals)
    assert all(item["trace"]["thresholds"]["pBuyLong"] == 0.9 for item in strict.signals if item["action"] == "BUY")


@pytest.mark.asyncio
async def test_signal_rule_engine_rejects_legacy_strategy_type_config() -> None:
    bars = _ae_smf_bars()
    signal_config = _ae_smf_signal_config(pBuyLong=0.55)
    feature_rows = [
        {"timestamp": bar["timestamp"], "symbol": "MNQ", "timeframe": "5m", "close": bar["close"]}
        for bar in bars
    ]

    with pytest.raises(SignalRuleEngineDslError) as exc:
        await object.__new__(StrategyStudioWorkflowEngine)._execute_signal_rule_engine(
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="decision.signal_rule_engine",
                title="Signals",
                config=signal_config,
            ),
            {"features": {"data": {"latest": feature_rows[-1], "featureRows": feature_rows}, "artifacts": {"bars": bars}}},
            WorkflowExecutionContext(
                workflow=StrategyStudioWorkflowDefinition(workflowId="wf-legacy", name="Legacy"),
                inputs={},
                variables={"runtimeMode": "backtest", "symbol": "MNQ"},
            ),
        )
    assert exc.value.code == "signal_rule_dsl_missing_version"


@pytest.mark.asyncio
async def test_workflow_signal_rule_engine_uses_vectorized_dsl() -> None:
    bars = [
        {"timestamp": "2026-03-11T14:35:00+00:00", "symbol": "MNQ", "timeframe": "5m", "close": 99.0},
        {"timestamp": "2026-03-11T14:40:00+00:00", "symbol": "MNQ", "timeframe": "5m", "close": 101.0},
    ]
    feature_rows = [
        {"timestamp": bars[0]["timestamp"], "symbol": "MNQ", "timeframe": "5m", "rmo": -1.0, "close": 99.0},
        {"timestamp": bars[1]["timestamp"], "symbol": "MNQ", "timeframe": "5m", "rmo": 1.0, "close": 101.0},
    ]
    signal_config = {
        "version": "signal_rule_engine.dsl.v1",
        "direction": "long_only",
        "combine": "all",
        "entryRules": [
            {
                "id": "rmo_cross_above_zero",
                "left": {"type": "feature", "ref": "rmo"},
                "operator": "crosses_above",
                "right": {"type": "constant", "value": 0},
                "lookback": 1,
            }
        ],
        "exitRules": [],
    }
    engine = object.__new__(StrategyStudioWorkflowEngine)

    output = await engine._execute_signal_rule_engine(
        StrategyStudioWorkflowNode(
            nodeId="signals",
            type="decision.signal_rule_engine",
            title="Signals",
            config=signal_config,
        ),
        {
            "features": {
                "data": {"latest": feature_rows[-1], "featureRows": feature_rows},
                "artifacts": {"bars": bars},
            }
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-ae-smf", name="AE-SMF"),
            inputs={},
            variables={"runtimeMode": "backtest", "symbol": "MNQ"},
        ),
    )

    assert [(item["barIndex"], item["action"], item["matchedRuleIds"]) for item in output["signals"]] == [
        (1, "BUY", ["rmo_cross_above_zero"])
    ]
    assert output["meta"]["engine"] == "signal_rule_engine_dsl_v1"


def test_signal_rule_engine_dsl_emits_exit_rows_and_precise_parameter_errors() -> None:
    bars = [
        {"timestamp": "2026-03-11T14:35:00+00:00", "symbol": "MNQ", "timeframe": "5m", "close": 100.0},
        {"timestamp": "2026-03-11T14:40:00+00:00", "symbol": "MNQ", "timeframe": "5m", "close": 96.0},
    ]
    feature_rows = [
        {"timestamp": bars[0]["timestamp"], "momentum": 2.0},
        {"timestamp": bars[1]["timestamp"], "momentum": -2.0},
    ]
    config = {
        "version": "signal_rule_engine.dsl.v1",
        "direction": "long_only",
        "combine": "all",
        "entryRules": [
            {
                "id": "momentum_positive",
                "left": {"type": "feature", "ref": "momentum"},
                "operator": "gt",
                "right": {"type": "constant", "value": 0},
            }
        ],
        "exitRules": [
            {
                "id": "close_below_stop",
                "side": "long",
                "left": {"type": "bar", "field": "close"},
                "operator": "lt",
                "right": {"type": "parameter", "ref": "risk.stop"},
            }
        ],
    }

    evaluation = evaluate_signal_rule_engine_vectorized(
        bars,
        feature_rows,
        config,
        symbol="MNQ",
        timeframe="5m",
        parameters={"risk": {"stop": 98.0}},
    )

    assert [(row["barIndex"], row["action"], row["matchedRuleIds"]) for row in evaluation.signals] == [
        (0, "BUY", ["momentum_positive"]),
        (1, "EXIT_LONG", ["close_below_stop"]),
    ]

    with pytest.raises(SignalRuleEngineDslError) as exc:
        evaluate_signal_rule_engine_vectorized(
            bars,
            feature_rows,
            config,
            symbol="MNQ",
            timeframe="5m",
            parameters={"risk": {}},
            node_id="signals",
        )
    assert exc.value.code == "signal_rule_dsl_unknown_parameter"
    assert exc.value.node_id == "signals"
    assert exc.value.rule_id == "close_below_stop"
    assert exc.value.path == "config.exitRules[0].right.ref"


def test_signal_rule_engine_dsl_combine_any_and_optional_rules() -> None:
    bars = [
        {"timestamp": "2026-03-11T14:35:00+00:00", "open": 100.0, "close": 99.0},
        {"timestamp": "2026-03-11T14:40:00+00:00", "open": 100.0, "close": 101.0},
    ]
    rows = [
        {"hma": 100.0, "adx": 12.0},
        {"hma": 100.0, "adx": 18.0},
    ]

    evaluation = evaluate_signal_rule_engine_vectorized(
        bars,
        rows,
        {
            "version": "signal_rule_engine.dsl.v1",
            "direction": "long_only",
            "combine": "any",
            "entryRules": [
                {
                    "id": "close_below_hma",
                    "left": {"type": "bar", "field": "close"},
                    "operator": "lt",
                    "right": {"type": "feature", "ref": "hma"},
                },
                {
                    "id": "adx_over_threshold",
                    "left": {"type": "feature", "ref": "adx"},
                    "operator": "gte",
                    "right": {"type": "parameter", "ref": "thresholds.adx"},
                },
                {
                    "id": "close_above_optional",
                    "required": False,
                    "left": {"type": "bar", "field": "close"},
                    "operator": "gt",
                    "right": {"type": "feature", "ref": "hma"},
                },
            ],
            "exitRules": [],
        },
        symbol="MNQ",
        timeframe="5m",
        parameters={"thresholds": {"adx": 15.0}},
    )

    assert [signal["barIndex"] for signal in evaluation.signals] == [0, 1]
    assert evaluation.signals[0]["matchedRuleIds"] == ["close_below_hma"]
    assert evaluation.signals[0]["failedOptionalRuleIds"] == ["close_above_optional"]
    assert evaluation.signals[1]["matchedRuleIds"] == ["adx_over_threshold", "close_above_optional"]


def test_signal_rule_engine_dsl_short_cross_rising_falling_and_boolean_operators() -> None:
    bars = [
        {"timestamp": "2026-03-11T14:35:00+00:00", "open": 101.0, "close": 101.0},
        {"timestamp": "2026-03-11T14:40:00+00:00", "open": 100.0, "close": 99.0},
        {"timestamp": "2026-03-11T14:45:00+00:00", "open": 99.0, "close": 98.0},
    ]
    rows = [
        {"signal": 1.0, "zero": 0.0, "fallingLine": 3.0, "flag": False},
        {"signal": -1.0, "zero": 0.0, "fallingLine": 2.0, "flag": False},
        {"signal": -2.0, "zero": 0.0, "fallingLine": 1.0, "flag": False},
    ]

    falling = evaluate_signal_rule_engine_vectorized(
        bars,
        rows,
        {
            "version": "signal_rule_engine.dsl.v1",
            "direction": "short_only",
            "combine": "all",
            "entryRules": [
                {
                    "id": "cross_below_zero",
                    "side": "short",
                    "left": {"type": "feature", "ref": "signal"},
                    "operator": "crosses_below",
                    "right": {"type": "feature", "ref": "zero"},
                },
                {
                    "id": "line_falling",
                    "side": "short",
                    "left": {"type": "feature", "ref": "fallingLine"},
                    "operator": "falling",
                },
                {
                    "id": "flag_false",
                    "side": "short",
                    "left": {"type": "feature", "ref": "flag"},
                    "operator": "is_false",
                },
            ],
            "exitRules": [
                {
                    "id": "exit_when_close_eq",
                    "side": "short",
                    "left": {"type": "bar", "field": "close"},
                    "operator": "eq",
                    "right": {"type": "constant", "value": 98.0},
                },
                {
                    "id": "not_open_100",
                    "side": "short",
                    "left": {"type": "bar", "field": "open"},
                    "operator": "neq",
                    "right": {"type": "constant", "value": 100.0},
                },
            ],
        },
        symbol="MNQ",
        timeframe="5m",
    )

    assert [(signal["barIndex"], signal["action"], signal["side"]) for signal in falling.signals] == [
        (1, "SELL", "short"),
        (2, "EXIT_SHORT", "short"),
    ]


def test_signal_rule_engine_dsl_rejects_non_object_rules() -> None:
    with pytest.raises(SignalRuleEngineDslError) as exc:
        evaluate_signal_rule_engine_vectorized(
            [{"timestamp": "2026-03-11T14:35:00+00:00", "close": 100.0}],
            [{"timestamp": "2026-03-11T14:35:00+00:00", "close": 100.0}],
            {
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "combine": "all",
                "entryRules": ["close > open"],
                "exitRules": [],
            },
            symbol="MNQ",
            timeframe="5m",
            node_id="signals",
        )
    assert exc.value.code == "signal_rule_dsl_invalid_rule"
    assert exc.value.node_id == "signals"
    assert exc.value.path == "config.entryRules[0]"


def test_combined_rsi_pivot_decision_stays_out_of_signal_rule_engine_workflow_adapter() -> None:
    bars = _trend_reversal_bars(
        120,
        start=datetime(2026, 4, 13, tzinfo=timezone.utc),
        step=timedelta(minutes=5),
    )
    config = {"strategyType": "combined_rsi_pivot_reversal", "rsiLen": 6}
    latest = {"symbol": "MNQ"}

    shared = evaluate_combined_rsi_pivot_reversal(bars, config, latest=latest)

    assert "action" in shared
    assert not hasattr(StrategyStudioWorkflowEngine, "_evaluate_combined_rsi_pivot_reversal_rule")


@pytest.mark.asyncio
async def test_basic_signal_rule_legacy_config_fails_without_dsl() -> None:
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
    with pytest.raises(SignalRuleEngineDslError) as exc:
        await object.__new__(StrategyStudioWorkflowEngine)._execute_signal_rule_engine(
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=config,
            ),
            {"features": {"data": {"latest": latest, "featureRows": [latest]}, "artifacts": {"bars": [latest]}}},
            WorkflowExecutionContext(
                workflow=StrategyStudioWorkflowDefinition(workflowId="wf-basic-signal", name="Basic Signal"),
                inputs={},
                variables={},
            ),
        )
    assert exc.value.code == "signal_rule_dsl_missing_version"
