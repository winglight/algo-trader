from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.strategy_semantics.asof_join import causal_asof_join
from ati_shared_sdk.common.strategy_semantics.feature_frame import FeatureFrameError, normalize_feature_frame
from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import evaluate_signal_rule_engine_vectorized
from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config, scan_state_machine
from ati_shared_sdk.common.strategy_semantics.window_dsl import WindowDslError, compile_expression, compile_window_program, evaluate_window_program
from ati_shared_sdk.common.workflow_runtime import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEngine,
)
from ati_shared_sdk.common.runtime_plan import RuntimePlanCompilationError, compile_strategy_runtime_plan


def _bars(count: int = 8, *, timeframe: str = "5m") -> list[dict]:
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    closes = [100, 99, 98, 97, 98, 99, 101, 102]
    return [
        {
            "symbol": "MNQ", "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "end": (start + timedelta(minutes=5 * (index + 1))).isoformat(), "timeframe": timeframe,
            "open": close - 0.25, "high": close + 1, "low": close - 1, "close": close, "volume": 100 + index,
            "is_closed": True,
        }
        for index, close in enumerate(closes[:count])
    ]


def _config() -> dict:
    return {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
        "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
        "parameters": {},
        "windows": {"priorClose": "shift(close, 1)", "threeBarLow": "rolling_min(low, 3, 3)"},
        "machines": [{
            "id": "setup", "initialState": "IDLE",
            "variables": {"structureExtreme": {"type": "float", "initial": None}},
            "transitions": [
                {"id": "sweep", "from": ["IDLE"], "to": "SWEPT", "priority": 100, "when": "threeBarLow != None and low == threeBarLow", "set": {"structureExtreme": "low"}},
                {"id": "reclaim", "from": ["SWEPT"], "to": "READY", "priority": 100, "when": "close > priorClose", "set": {}},
            ],
        }],
        "exports": {
            "setupState": "machine.setup.state", "setupSequence": "machine.setup.sequence",
            "structureExtreme": "machine.setup.variables.structureExtreme", "entryCandidateReady": "machine.setup.state == 'READY'",
        },
    }


def test_feature_frame_rejects_duplicate_and_open_rows() -> None:
    rows = _bars(2)
    duplicate = deepcopy(rows)
    duplicate[1]["timestamp"] = duplicate[0]["timestamp"]
    with pytest.raises(FeatureFrameError, match="duplicate"):
        normalize_feature_frame(duplicate)
    rows[1]["is_closed"] = False
    with pytest.raises(FeatureFrameError, match="Open bars"):
        normalize_feature_frame(rows)


def test_window_dsl_is_causal_and_rejects_future_shift() -> None:
    rows = _bars()
    program = compile_window_program({"previous": "shift(close, 1)", "low3": "rolling_min(low, 3, 3)"})
    full = evaluate_window_program(rows, program)
    truncated = evaluate_window_program(rows[:6], program)
    assert [row["previous"] for row in full[:6]] == [row["previous"] for row in truncated]
    assert [row["low3"] for row in full[:6]] == [row["low3"] for row in truncated]
    with pytest.raises(WindowDslError, match="Negative shift"):
        compile_expression("shift(close, -1)")


def test_window_dsl_accepts_json_style_literals_in_state_machine_expressions() -> None:
    rows = _bars(1)

    assert evaluate_window_program(rows, compile_window_program({"value": "true"}))[0]["value"] is True
    assert evaluate_window_program(rows, compile_window_program({"value": "false"}))[0]["value"] is False
    assert evaluate_window_program(rows, compile_window_program({"value": "null"}))[0]["value"] is None


def test_state_machine_json_boolean_assignments_remain_boolean() -> None:
    config = _config()
    machine = config["machines"][0]
    machine["variables"]["triggered"] = {"type": "boolean", "initial": False}
    machine["transitions"][0]["set"]["triggered"] = "true"
    machine["transitions"][1]["set"]["triggered"] = "false"
    config["exports"]["triggered"] = "machine.setup.variables.triggered"

    result = scan_state_machine(_bars(), config)

    assert any(row["triggered"] is True for row in result.feature_rows)
    assert all(isinstance(row["triggered"], bool) for row in result.feature_rows)


def test_state_machine_batch_chunk_and_incremental_are_equal() -> None:
    rows = _bars()
    compiled = compile_state_machine_config(_config())
    full = scan_state_machine(rows, compiled)
    first = scan_state_machine(rows[:4], compiled)
    second = scan_state_machine(rows[4:], compiled, checkpoints=first.checkpoints)
    combined = first.feature_rows + second.feature_rows
    for key in ("setupState", "setupSequence", "structureExtreme", "entryCandidateReady"):
        assert [row[key] for row in combined] == [row[key] for row in full.feature_rows]
    assert second.checkpoints["MNQ"]["machines"] == full.checkpoints["MNQ"]["machines"]
    assert sum(row["entryCandidateReady"] for row in full.feature_rows) > 0


def test_state_machine_bounded_store_deduplicates_expires_and_checkpoints() -> None:
    config = _config()
    machine = config["machines"][0]
    machine["stores"] = {"levels": {"type": "level_set", "maxItems": 2, "maxAgeBars": 2, "deduplicateBy": "value", "overflowPolicy": "drop_oldest"}}
    machine["transitions"][0]["storeOps"] = [{"store": "levels", "op": "insert", "value": "low"}]
    compiled = compile_state_machine_config(config)
    first = scan_state_machine(_bars(4), compiled)
    levels = first.checkpoints["MNQ"]["machines"]["setup"]["stores"]["levels"]
    assert len(levels) == 1
    second = scan_state_machine(_bars()[4:], compiled, checkpoints=first.checkpoints)
    assert second.checkpoints["MNQ"]["machines"]["setup"]["stores"]["levels"] == []


def test_asof_join_never_reads_future_context() -> None:
    primary = _bars(5)
    context = [
        {**primary[0], "timeframe": "1h", "end": primary[1]["end"], "trend": "old"},
        {**primary[0], "timeframe": "1h", "end": primary[4]["end"], "trend": "future"},
    ]
    config = {"version": "feature_asof_join.v1", "leftTime": "end", "rightTime": "end", "direction": "backward", "allowExactMatches": True, "requireClosed": True, "partitionBy": ["symbol"], "prefixByTimeframe": True}
    joined = causal_asof_join(primary, [context], config=config)
    assert joined[0].get("1h.trend") is None
    assert joined[1]["1h.trend"] == "old"
    assert joined[3]["1h.trend"] == "old"
    assert joined[4]["1h.trend"] == "future"


def test_signal_dsl_v2_maps_reference_fields() -> None:
    bars = _bars(3)
    features = [{**row, "ready": index == 2, "entry": row["close"] - 0.5, "stopRef": row["low"]} for index, row in enumerate(bars)]
    result = evaluate_signal_rule_engine_vectorized(
        bars, features,
        {"version": "signal_rule_engine.dsl.v2", "direction": "long_only", "combine": "all", "entryRules": [{"id": "ready", "left": {"type": "feature", "ref": "ready"}, "operator": "is_true"}], "exitRules": [], "signalTemplate": {"entryPrice": {"type": "feature", "ref": "entry"}, "referenceLevels": {"structureExtreme": {"type": "feature", "ref": "stopRef"}}, "metadata": {"setupSequence": {"type": "constant", "value": 7}}}},
        symbol="MNQ", timeframe="5m",
    )
    assert len(result.signals) == 1
    assert result.signals[0]["entryPrice"] == features[2]["entry"]
    assert result.signals[0]["referenceLevels"]["structureExtreme"] == features[2]["stopRef"]
    assert result.signals[0]["metadata"]["setupSequence"] == 7


@pytest.mark.asyncio
async def test_publishable_state_machine_workflow_runs_to_trade_signal_batch() -> None:
    bars = _bars()
    workflow = StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "smc-generic-state-machine", "name": "SMC Generic State Machine",
        "executionProfile": {"mode": "backtest", "symbol": "MNQ", "timeframe": "5m", "timezone": "America/New_York"},
        "universeSpec": {"symbols": ["MNQ"], "instrumentType": "futures", "primaryTimeframe": "5m"},
        "dataSubscriptionSpec": {"subscriptions": [{"subscriptionId": "MNQ|bar_5m", "symbol": "MNQ", "stream": "bars", "timeframe": "5m"}]},
        "outputContract": {"type": "trade_signal_batch", "publishable": True},
        "runtimeSemanticsSpec": {"schemaVersion": "runtime_semantics.v1", "featureOwner": "stage_graph", "signalOwner": "stage_graph", "riskOwner": "risk_management_spec", "exitOwner": "exit_engine_spec", "orderOwner": "order_spec", "statefulFeatureRuntime": {"checkpointScope": "deployment_node_partition", "outOfOrderPolicy": "fail", "gapPolicy": "require_replay", "versionMismatchPolicy": "require_replay"}},
        "runtimeSpecs": {"riskSpec": {"schemaVersion": "risk.v2", "enabled": True}, "eeSpec": {"schemaVersion": "ee.v2", "enabled": True}, "orderSpec": {"schemaVersion": "order.v1", "defaultQuantity": 1}},
        "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": True, "mode": "historical_replay"},
        "nodes": [
            {"nodeId": "bars", "type": "source.market_bars", "title": "5m Bars", "config": {"symbol": "MNQ", "timeframe": "5m", "bars": bars}},
            {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {"indicators": []}},
            {"nodeId": "setup", "type": "feature.state_machine", "title": "Generic Setup", "config": _config()},
            {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Signal", "config": {"version": "signal_rule_engine.dsl.v2", "direction": "long_only", "combine": "all", "entryRules": [{"id": "ready", "left": {"type": "feature", "ref": "entryCandidateReady"}, "operator": "is_true"}], "exitRules": [], "signalTemplate": {"entryPrice": {"type": "bar", "field": "close"}, "referenceLevels": {"structureExtreme": {"type": "feature", "ref": "structureExtreme"}}, "metadata": {"setupSequence": {"type": "feature", "ref": "setupSequence"}}}}},
            {"nodeId": "output", "type": "execution.trade_signal_batch", "title": "Output", "config": {}},
        ],
        "edges": [
            {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
            {"fromNodeId": "features", "toNodeId": "setup", "toInputKey": "features", "fromPath": "$"},
            {"fromNodeId": "setup", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            {"fromNodeId": "decision", "toNodeId": "output", "toInputKey": "decision", "fromPath": "$"},
        ],
        "outputNodeId": "output",
    })
    engine = StrategyStudioWorkflowEngine()
    issues = engine.validate(workflow)
    assert not [issue for issue in issues if issue.severity == "error"], [issue.model_dump(by_alias=True) for issue in issues]
    response = await engine.run(workflow, variables={"runtimeMode": "backtest"})
    assert response.status == "completed", response.error
    signals = response.output["signals"]
    assert signals
    assert signals[0]["referenceLevels"]["structureExtreme"] is not None
    assert signals[0]["metadata"]["setupSequence"] >= 2


def test_runtime_plan_compiles_ownership_and_capabilities() -> None:
    spec = {
        "metadata": {"workflowId": "smc-generic-state-machine", "name": "SMC Generic State Machine"},
        "dataSubscriptionSpec": {"subscriptions": [{"subscriptionId": "MNQ|bar_5m", "symbol": "MNQ", "stream": "bars", "timeframe": "5m"}]},
        "stageGraphSpec": {
            "nodes": [
                {"nodeId": "setup", "type": "feature.state_machine", "title": "Setup", "outputObjectType": "feature_set", "config": _config()},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "outputObjectType": "decision_result", "config": {"version": "signal_rule_engine.dsl.v2", "direction": "long_only", "combine": "all", "entryRules": [{"id": "ready", "left": {"type": "feature", "ref": "entryCandidateReady"}, "operator": "is_true"}], "exitRules": [], "signalTemplate": {"entryPrice": {"type": "bar", "field": "close"}, "referenceLevels": {"structureExtreme": {"type": "feature", "ref": "structureExtreme"}}}}},
            ],
            "edges": [], "outputNodeId": "decision",
        },
        "riskManagementSpec": {"schemaVersion": "risk.v2", "enabled": True},
        "exitEngineSpec": {"schemaVersion": "ee.v2", "enabled": True, "mode": "strategy_first", "strategyEESpec": {"scope": "strategy_position", "target": {}, "runtime": {"evaluationFrequency": "on_bar_close", "priceSource": "close"}, "layers": {"risk": [{"ruleId": "hard", "layer": "risk", "type": "hardStop", "params": {}}], "profit": [], "state": []}, "arbitration": {}}},
        "runtimeSemanticsSpec": {"schemaVersion": "runtime_semantics.v1", "featureOwner": "stage_graph", "signalOwner": "stage_graph", "riskOwner": "risk_management_spec", "exitOwner": "exit_engine_spec", "orderOwner": "order_spec", "statefulFeatureRuntime": {"checkpointScope": "deployment_node_partition", "outOfOrderPolicy": "fail", "gapPolicy": "require_replay", "versionMismatchPolicy": "require_replay"}},
    }
    capabilities = {"feature.state_machine@feature_state_machine.v1", "decision.signal_rule_engine@signal_rule_engine.dsl.v2", "order.lifecycle@order_lifecycle.v1"}
    plan = compile_strategy_runtime_plan(spec, capabilities)
    assert "entryCandidateReady" in plan.feature_catalog
    assert plan.spec_hash == plan.normalized_spec.spec_hash
    with pytest.raises(RuntimePlanCompilationError, match="missing"):
        compile_strategy_runtime_plan(spec, set())
