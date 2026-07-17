from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.common.market_data.api import MarketDataServiceClient
from src.common.node_semantics_registry import BUSINESS_NODE_SEMANTICS, WORKFLOW_NODE_TYPES
from src.common.schemas import StrategySpecDocument
from src.common.strategy_semantics import emit_trendtracker_state_machine_signals
from src.common.workflow_runtime.workflow_engine import (
    _compile_derived_features,
    _evaluate_derived_feature_expression,
    _timestamp_to_iso,
)
from src.strategy_studio_service.repository import (
    StrategyStudioBindingStore,
    StrategyStudioWorkflowDefinitionRepository,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowRunRepository,
    StrategyStudioWorkflowRunStore,
)
from src.strategy_studio_service.schemas import (
    _NODE_OUTPUT_CONTRACT_BY_TYPE,
    StrategyStudioBinding,
    StrategyStudioCompatibilityCheckRequest,
    StrategyStudioNodeDebugRunRequest,
    StrategyStudioStrategySpecDeployRequest,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowSummary,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowOutputContract,
    StrategyStudioRuntimeSpecs,
    StrategyStudioRuntimeDefaultsApplyRequest,
    StrategyStudioSignalRuleEngineValidateRequest,
    StrategyStudioSpecTemplateApplyRequest,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowRunState,
    StrategyStudioSpecDeploymentRecord,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowContext,
)
from src.strategy_studio_service.service import StrategyStudioService
from src.strategy_studio_service.workflow_engine import (
    StrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
    _atr_series,
    _bars_are_current_for_realtime,
    _coded_signal_import,
    _extract_runtime_signal_rows,
)


def _minimal_signal_rule_dsl_config(direction: str = "long_only", lookback: int | None = None) -> dict[str, object]:
    entry_rule: dict[str, object] = {
        "id": "close_above_open",
        "left": {"type": "bar", "field": "close"},
        "operator": "gt",
        "right": {"type": "bar", "field": "open"},
    }
    if lookback is not None:
        entry_rule["lookback"] = lookback
    return {
        "version": "signal_rule_engine.dsl.v1",
        "direction": direction,
        "combine": "all",
        "entryRules": [entry_rule],
        "exitRules": [],
    }


def test_timestamp_to_iso_preserves_historical_datetime() -> None:
    value = datetime(2020, 7, 10, 4, 0, tzinfo=UTC)

    assert _timestamp_to_iso(value) == "2020-07-10T04:00:00+00:00"


def test_derived_feature_expression_supports_market_time_bar_prefix_and_history() -> None:
    values = {"time": "09:30:00", "high": 12.0, "close": 11.0}
    series = {
        "time": ["09:29:00", "09:30:00", "09:31:00"],
        "high": [10.0, 12.0, 11.0],
        "close": [9.0, 11.0, 10.0],
    }

    assert _evaluate_derived_feature_expression(
        "bar.time >= '09:30:00' and time <= '11:30:00'",
        values,
        series=series,
        index=1,
    ) is True
    assert _evaluate_derived_feature_expression(
        "highest(bar.high, 2)[-1]",
        values,
        series=series,
        index=2,
    ) == 12.0


@pytest.mark.asyncio
async def test_indicator_pack_materializes_market_time_for_derived_features() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-derived-market-time",
        name="Derived Market Time",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MES", "timeframe": "1m", "bars": _build_bars(4)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"derivedFeatures": {"opening_reversal_window": "bar.time >= '00:00:00'"}},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"
            )
        ],
        outputNodeId="features",
    )

    run = await StrategyStudioWorkflowEngine().run(workflow)

    assert run.status == "completed"
    feature_run = next(item for item in run.node_runs if item.node_id == "features")
    assert feature_run.output["data"]["featureRows"][-1]["opening_reversal_window"] is True
    assert feature_run.output["data"]["featureRows"][-1]["time"]


@pytest.mark.asyncio
async def test_indicator_pack_topologically_orders_forward_derived_feature_references() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-derived-forward-reference",
        name="Derived Forward Reference",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MES", "timeframe": "1m", "bars": _build_bars(4)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={
                    "derivedFeatures": {
                        "resistanceRetestLower": "resistanceLevel - resistanceTolerance",
                        "resistanceRetestUpper": "resistanceLevel + resistanceTolerance",
                        "resistanceTolerance": "max(close * 0.001, 0.01)",
                        "resistanceLevel": "close + 1",
                    }
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"
            )
        ],
        outputNodeId="features",
    )

    compiled = _compile_derived_features(workflow.nodes[1].config)
    assert [item.name for item in compiled] == [
        "resistanceTolerance",
        "resistanceLevel",
        "resistanceRetestLower",
        "resistanceRetestUpper",
    ]

    run = await StrategyStudioWorkflowEngine().run(workflow)

    assert run.status == "completed"
    feature_run = next(item for item in run.node_runs if item.node_id == "features")
    latest = feature_run.output["data"]["latest"]
    assert latest["resistanceRetestLower"] == pytest.approx(
        latest["resistanceLevel"] - latest["resistanceTolerance"]
    )
    assert latest["resistanceRetestUpper"] == pytest.approx(
        latest["resistanceLevel"] + latest["resistanceTolerance"]
    )


def test_validate_workflow_rejects_circular_derived_feature_dependencies() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-derived-cycle",
        name="Derived Cycle",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"derivedFeatures": {"a": "b + 1", "b": "a + 1"}},
            ),
        ],
        edges=[],
        outputNodeId="features",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    cycle_issue = next(item for item in issues if item.code == "derived_feature_dependency_cycle")
    assert cycle_issue.path == "nodes[0].config.derivedFeatures.a"
    assert "a -> b -> a" in cycle_issue.message


def test_validate_workflow_rejects_unknown_derived_feature_dependency() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-derived-unknown-dependency",
        name="Derived Unknown Dependency",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={
                    "derivedFeatures": {
                        "retestLower": "resistanceLevel - missingTolerance",
                        "resistanceLevel": "close",
                    }
                },
            ),
        ],
        edges=[],
        outputNodeId="features",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    issue = next(item for item in issues if item.code == "derived_feature_expression_invalid")
    assert issue.path == "nodes[0].config.derivedFeatures.retestLower"
    assert "Unknown feature `missingTolerance`" in issue.message


def test_normalize_workflow_definition_rewrites_signal_rule_engine_bars_edge() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-bad-signal-rule-edge",
            "name": "Bad Signal Rule Edge",
            "nodes": [
                {
                    "nodeId": "market_bars",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "liquidity_signal_rules",
                    "type": "decision.signal_rule_engine",
                    "title": "Liquidity Signal Rules",
                    "enabled": True,
                    "config": _minimal_signal_rule_dsl_config(),
                },
            ],
            "edges": [
                {
                    "fromNodeId": "market_bars",
                    "toNodeId": "liquidity_signal_rules",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                }
            ],
        }
    )

    normalized = StrategyStudioService._normalize_workflow_definition(workflow)  # noqa: SLF001

    assert any(node.node_id == "market_bars_features" and node.type == "feature.indicator_pack" for node in normalized.nodes)
    assert [(edge.from_node_id, edge.to_node_id, edge.to_input_key, edge.from_path) for edge in normalized.edges] == [
        ("market_bars", "market_bars_features", "bars", "$.data.bars"),
        ("market_bars_features", "liquidity_signal_rules", "features", "$"),
    ]
    issues = StrategyStudioWorkflowEngine().validate(normalized)
    assert not [issue for issue in issues if issue.severity == "error"]
    assert not [issue for issue in issues if "unsupported input" in issue.message]


def test_validate_workflow_rejects_signal_rule_engine_without_dsl() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-missing-strategy-type",
            "name": "Missing Strategy Type",
            "nodes": [
                {
                    "nodeId": "market_bars",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "signal_rules",
                    "type": "decision.signal_rule_engine",
                    "title": "Signal Rules",
                    "enabled": True,
                    "config": {"rules": {"long": {"all": ["close > open"]}}},
                },
            ],
            "edges": [],
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(issue.severity == "error" and issue.path == "nodes[1].config.version" for issue in issues)
    assert any(issue.severity == "error" and issue.path == "nodes[1].config.entryRules" for issue in issues)


def test_signal_rule_engine_contract_endpoints_use_shared_dsl_semantics() -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    schema = service.get_signal_rule_engine_schema()
    operators = service.get_signal_rule_engine_operators()
    validation = service.validate_signal_rule_engine_config(
        StrategyStudioSignalRuleEngineValidateRequest(
            config={
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "close_above_hma",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "gt",
                        "right": {"type": "feature", "ref": "hma"},
                    }
                ],
                "exitRules": [],
            },
            availableFeatures=["hma"],
        )
    )

    assert schema.version == "signal_rule_engine.dsl.v1"
    assert schema.config_schema["required"] == ["version", "entryRules"]
    assert {item.operator for item in operators.items} == set(schema.operators)
    assert validation.ok is True
    assert validation.entry_rule_count == 1


def test_signal_rule_engine_contract_validation_returns_precise_error_path() -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    validation = service.validate_signal_rule_engine_config(
        StrategyStudioSignalRuleEngineValidateRequest(
            config={
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "entryRules": [
                    {
                        "id": "unknown_feature_rule",
                        "left": {"type": "feature", "ref": "missing_feature"},
                        "operator": "gt",
                        "right": {"type": "constant", "value": 0},
                    }
                ],
            },
            availableFeatures=["hma"],
            nodeId="decision",
        )
    )

    assert validation.ok is False
    assert validation.issues[0].path == "config.entryRules[0].left.ref"
    assert "Unknown feature" in validation.issues[0].message


def test_validate_workflow_rejects_signal_rule_engine_unknown_feature_ref() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-unknown-feature-ref",
            "name": "Unknown Feature Ref",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {"hmaLen": 21}},
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "direction": "long_only",
                        "entryRules": [
                            {
                                "id": "missing_feature",
                                "left": {"type": "feature", "ref": "rmo_histogram"},
                                "operator": "gt",
                                "right": {"type": "constant", "value": 0},
                            }
                        ],
                        "exitRules": [],
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            ],
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    issue = next(item for item in issues if item.code == "signal_rule_dsl_unknown_feature")
    assert issue.node_id == "decision"
    assert issue.rule_id == "missing_feature"
    assert issue.path == "nodes[2].config.entryRules[0].left.ref"


def test_validate_workflow_allows_signal_rule_engine_supported_indicator_outputs() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-declared-feature-ref",
            "name": "Declared Feature Ref",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {
                        "indicators": [
                            {
                                "id": "projection",
                                "name": "weighted_quadratic_regression",
                                "outputs": ["projectedFinal", "projectionSlope", "regressionRSquared"],
                            }
                        ],
                    },
                },
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "direction": "long_only",
                        "entryRules": [
                            {
                                "id": "projection_positive",
                                "left": {"type": "feature", "ref": "projectedFinal"},
                                "operator": "gt",
                                "right": {"type": "constant", "value": 0},
                            },
                        ],
                        "exitRules": [],
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            ],
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert not [item for item in issues if item.code == "signal_rule_dsl_unknown_feature"]


def test_validate_workflow_rejects_unmaterialized_indicator_output_claims() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-unmaterialized-feature",
            "name": "Unmaterialized Feature",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {}},
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {
                        "featureOutputs": ["inventedFeature"],
                        "indicators": [{"name": "invented_indicator", "outputs": ["inventedFeature"]}],
                    },
                },
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "entryRules": [{
                            "id": "invented",
                            "left": {"type": "feature", "ref": "inventedFeature"},
                            "operator": "gt",
                            "right": {"type": "constant", "value": 0},
                        }],
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            ],
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(item.code == "indicator_pack_unsupported_indicator" for item in issues)
    assert any(item.code == "signal_rule_dsl_unknown_feature" for item in issues)


@pytest.mark.asyncio
async def test_indicator_pack_materializes_quadratic_projection_and_derived_features() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-quadratic-materialized",
            "name": "Quadratic Materialized",
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "bars": _build_bars(120)},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {
                        "indicators": [
                            {
                                "name": "weighted_quadratic_regression",
                                "lookback": 50,
                                "forecastHorizon": 20,
                                "weighting": "recent_linear",
                                "outputs": ["projectedFinal", "projectionSlope", "regressionRSquared"],
                            },
                            {"name": "ema", "period": 50, "outputs": ["ema50"]},
                            {"name": "bullish_bearish_candle_volume_ratio", "lookback": 10, "outputs": ["volumeRatio"]},
                            {"name": "atr", "period": 14, "outputs": ["atr14"]},
                            {"name": "atr", "period": 50, "outputs": ["atr50"]},
                        ],
                        "derivedFeatures": {
                            "volatilityFactor": "clamp(atr14 / max(atr50, 0.000001), 0.5, 2.0)",
                            "projectionBandDistance": "atr14 * 1.5 * volatilityFactor",
                            "projectionUpperBand": "max(close + projectionBandDistance, projectedFinal + projectionBandDistance * 1.5)",
                            "projectionLowerBand": "min(close - projectionBandDistance, projectedFinal - projectionBandDistance * 1.5)",
                            "longExitSignal": "projectedFinal <= close or projectionSlope <= 0 or regressionRSquared < 0.50 or close < ema50 or close >= projectionUpperBand or close <= projectionLowerBand",
                        },
                    },
                },
                {
                    "nodeId": "decision",
                    "type": "decision.signal_rule_engine",
                    "title": "Decision",
                    "config": {
                        "version": "signal_rule_engine.dsl.v1",
                        "direction": "long_only",
                        "combine": "all",
                        "entryRules": [{
                            "id": "projected_price_above_close",
                            "left": {"type": "feature", "ref": "projectedFinal"},
                            "operator": "gt",
                            "right": {"type": "bar", "field": "close"},
                        }],
                        "exitRules": [{
                            "id": "projection_or_band_exit",
                            "left": {"type": "feature", "ref": "longExitSignal"},
                            "operator": "is_true",
                        }],
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            ],
            "outputNodeId": "decision",
        }
    )

    run = await StrategyStudioWorkflowEngine().run(workflow)

    assert run.status == "completed"
    feature_run = next(item for item in run.node_runs if item.node_id == "features")
    latest = feature_run.output["data"]["latest"]
    for feature_name in (
        "projectedFinal",
        "projectionSlope",
        "regressionRSquared",
        "ema50",
        "volumeRatio",
        "atr14",
        "atr50",
        "projectionUpperBand",
        "projectionLowerBand",
        "longExitSignal",
    ):
        assert feature_name in latest


def test_validate_workflow_allows_multi_timeframe_bar_subscriptions_and_nodes() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-multi-timeframe",
            "name": "Multi Timeframe",
            "executionProfile": {"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "5m"},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {"subscriptionId": "MNQ|bar_5m", "symbol": "MNQ", "stream": "bars", "timeframe": "5m"},
                    {"subscriptionId": "MNQ|bar_1h", "symbol": "MNQ", "stream": "bars", "timeframe": "1h"},
                    {"subscriptionId": "MNQ|bar_1d", "symbol": "MNQ", "stream": "bars", "timeframe": "1d"},
                ]
            },
            "nodes": [
                {
                    "nodeId": "bars_5m",
                    "type": "source.market_bars",
                    "title": "5m Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "bars_1h",
                    "type": "source.market_bars",
                    "title": "1h Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "1h"},
                },
                {
                    "nodeId": "bars_1d",
                    "type": "source.market_bars",
                    "title": "1d Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "1d"},
                },
            ],
            "edges": [],
        }
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    blocking = [issue for issue in issues if issue.severity == "error"]
    assert not any("timeframe" in issue.message and "executionProfile.timeframe" in issue.message for issue in blocking)


def test_normalize_workflow_definition_syncs_primary_timeframe_from_market_bars_nodes() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-timeframe-sync",
            "name": "Timeframe Sync",
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "chart_timeframe"},
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "chart_timeframe"},
            "nodes": [
                {
                    "nodeId": "bars_15m",
                    "type": "source.market_bars",
                    "title": "15M Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "15m"},
                },
                {
                    "nodeId": "bars_5m",
                    "type": "source.market_bars",
                    "title": "5M Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
            ],
            "edges": [],
        }
    )

    normalized = StrategyStudioService._normalize_workflow_definition(workflow)  # noqa: SLF001

    assert normalized.execution_profile.timeframe == "5m"
    assert normalized.universe_spec.primary_timeframe == "5m"
    assert {node.node_id: node.config["timeframe"] for node in normalized.nodes} == {
        "bars_15m": "15m",
        "bars_5m": "5m",
    }


def test_normalize_workflow_definition_syncs_primary_symbol_from_market_bars_node() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-symbol-sync",
            "name": "Symbol Sync",
            "executionProfile": {
                "mode": "research",
                "symbol": "NQ",
                "timeframe": "5m",
                "subscriptionTargets": [
                    {"subscriptionId": "NQ|bar_5m", "symbol": "NQ", "stream": "bars", "timeframe": "5m"}
                ],
            },
            "universeSpec": {"symbols": ["NQ"], "primaryTimeframe": "5m"},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {"subscriptionId": "NQ|bar_5m", "symbol": "NQ", "stream": "bars", "timeframe": "5m"}
                ]
            },
            "nodes": [
                {
                    "nodeId": "bars_mnq",
                    "type": "source.market_bars",
                    "title": "MNQ Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                }
            ],
            "edges": [],
        }
    )

    normalized = StrategyStudioService._normalize_workflow_definition(workflow)  # noqa: SLF001

    assert normalized.execution_profile.symbol == "MNQ"
    assert normalized.universe_spec.symbols == ["MNQ"]
    assert [(item.symbol, item.subscription_id) for item in normalized.execution_profile.subscription_targets] == [
        ("MNQ", "bars:MNQ:5m")
    ]
    assert [(item.symbol, item.subscription_id) for item in normalized.data_subscription_spec.subscriptions] == [
        ("MNQ", "bars:MNQ:5m")
    ]


def test_workflow_list_response_paginates_with_total_metadata() -> None:
    items = [
        StrategyStudioWorkflowSummary(
            workflowId=f"wf-{index}",
            name=f"Workflow {index}",
            tags=[],
        )
        for index in range(5)
    ]

    response = StrategyStudioService._workflow_list_response(items, page=2, page_size=2)

    assert response.total == 5
    assert response.page == 2
    assert response.page_size == 2
    assert [item.workflow_id for item in response.items] == ["wf-2", "wf-3"]


def test_workflow_list_defaults_to_updated_at_descending(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    older = StrategyStudioWorkflowDefinition(
        workflowId="wf-a-older",
        name="A Older",
        nodes=[],
        edges=[],
    )
    newer = StrategyStudioWorkflowDefinition(
        workflowId="wf-z-newer",
        name="Z Newer",
        nodes=[],
        edges=[],
    )
    workflow_store._items = {
        older.workflow_id: older,
        newer.workflow_id: newer,
    }
    workflow_store._item_updated_at = {
        older.workflow_id: "2026-06-20T12:00:00+00:00",
        newer.workflow_id: "2026-06-21T12:00:00+00:00",
    }

    response = service.list_workflows()

    assert [item.workflow_id for item in response.items] == ["wf-z-newer", "wf-a-older"]


def test_apply_runtime_defaults_replaces_invalid_risk_ee_specs(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-runtime-defaults",
        name="Runtime Defaults",
        executionProfile={"mode": "research", "symbol": "NQ", "timeframe": "1m", "timezone": "America/New_York"},
        universeSpec={"symbols": ["NQ", "MNQ"], "instrumentType": "futures", "primaryTimeframe": "1m"},
        dataSubscriptionSpec={
            "subscriptions": [
                {"subscriptionId": "NQ|bar_1m", "symbol": "NQ", "stream": "bars", "timeframe": "1m"}
            ]
        },
        runtimeSpecs={
            "riskSpec": {
                "schemaVersion": "risk.v2",
                "enabled": True,
                "mode": "strategy_first",
                "scope": "strategy",
                "target": {"workflowId": "wf-runtime-defaults", "symbols": ["NQ"]},
                "rules": {
                    "preEntry": [{"type": "environment_gate", "enabled": True, "params": {}}],
                    "position": [{"type": "pyramiding_disabled", "enabled": True, "params": {}}],
                    "signal": [{"type": "signal_cooldown", "enabled": True, "params": {}}],
                },
            },
            "eeSpec": {
                "schemaVersion": "ee.v2",
                "enabled": True,
                "mode": "strategy_first",
                "strategyEESpec": {
                    "scope": "strategy_position",
                    "target": {"workflowId": "wf-runtime-defaults", "symbols": ["NQ"]},
                    "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "1m", "priceSource": "last"},
                    "layers": {
                        "risk": [{"ruleId": "fixed_atr_hard_stop", "layer": "risk", "type": "hardStop"}],
                        "profit": [{"ruleId": "fixed_one_r_take_profit", "layer": "profit", "type": "takeProfit"}],
                        "state": [{"ruleId": "time_stop_not_specified", "layer": "state", "type": "timeStop"}],
                    },
                    "arbitration": {},
                },
            },
            "orderSpec": {},
        },
    )

    response = service.apply_runtime_defaults(
        StrategyStudioRuntimeDefaultsApplyRequest(
            workflow=workflow,
            workflowId=workflow.workflow_id,
            riskMode="minimal_guardrails",
            eeMode="intraday_trend_atr_trailing",
        )
    )

    assert response.validation.ok is True
    assert response.validation.issues == []
    risk_rules = response.workflow.runtime_specs.risk_spec["rules"]
    assert [rule["type"] for rule in risk_rules["preEntry"]] == ["daily_trade_limit"]
    ee_layers = response.workflow.runtime_specs.ee_spec["strategyEESpec"]["layers"]
    assert [rule["ruleId"] for rule in ee_layers["risk"]] == [
        "hard_stop.atr_multiple",
        "stale_data.freeze_or_exit",
    ]
    assert ee_layers["state"] == []


def test_apply_runtime_defaults_syncs_runtime_timeframes_from_market_bars(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-timeframe-sync",
        name="Timeframe Sync",
        executionProfile={
            "mode": "research",
            "symbol": "MNQ",
            "timeframe": "1m",
            "timezone": "America/New_York",
            "subscriptionTargets": [
                {"subscriptionId": "bars:MNQ:1m", "symbol": "MNQ", "stream": "bars", "timeframe": "1m"}
            ],
        },
        universeSpec={"symbols": ["MNQ"], "instrumentType": "futures", "primaryTimeframe": "1m"},
        dataSubscriptionSpec={
            "subscriptions": [
                {"subscriptionId": "bars:MNQ:1m", "symbol": "MNQ", "stream": "bars", "timeframe": "1m"}
            ]
        },
        runtimeSpecs={
            "riskSpec": {
                "schemaVersion": "risk.v2",
                "enabled": True,
                "mode": "strategy_first",
                "scope": "strategy",
                "target": {"workflowId": "wf-timeframe-sync", "symbols": ["MNQ"], "timeframe": "1m"},
                "rules": {"preEntry": [], "order": [], "position": [], "account": [], "global": []},
            },
            "eeSpec": {
                "schemaVersion": "ee.v2",
                "enabled": True,
                "mode": "strategy_first",
                "strategyEESpec": {
                    "scope": "strategy_position",
                    "target": {"workflowId": "wf-timeframe-sync", "symbols": ["MNQ"]},
                    "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "1m", "priceSource": "last"},
                    "layers": {
                        "risk": [],
                        "profit": [
                            {
                                "ruleId": "break_even.after_rr",
                                "layer": "profit",
                                "type": "breakEven",
                                "enabled": True,
                                "params": {"monitorTimeframe": "1m"},
                            }
                        ],
                        "state": [],
                    },
                    "arbitration": {"profitLayerMayOnlyTightenRisk": True},
                },
            },
            "orderSpec": {},
        },
        simulationSpec={
            "schemaVersion": "simulation.v2",
            "enabled": True,
            "profiles": [{"profileId": "default", "timeframe": "1m"}],
        },
        nodes=[
            {
                "nodeId": "market_bars_mnq",
                "type": "source.market_bars",
                "title": "MNQ bars",
                "config": {"symbol": "MNQ", "timeframe": "5m"},
            },
            {
                "nodeId": "features",
                "type": "feature.indicator_pack",
                "title": "Features",
                "config": {"timeframe": "5m", "indicators": []},
            },
        ],
    )

    response = service.apply_runtime_defaults(
        StrategyStudioRuntimeDefaultsApplyRequest(
            workflow=workflow,
            workflowId=workflow.workflow_id,
            riskMode="minimal_guardrails",
            eeMode="intraday_trend_atr_trailing",
        )
    )

    assert response.validation.ok is True
    assert response.workflow.execution_profile.timeframe == "5m"
    assert response.workflow.universe_spec.primary_timeframe == "5m"
    assert response.workflow.data_subscription_spec.subscriptions[0].timeframe == "5m"
    assert response.workflow.data_subscription_spec.subscriptions[0].subscription_id == "bars:MNQ:5m"
    assert response.workflow.runtime_specs.risk_spec["target"]["workflowId"] == "wf-timeframe-sync"
    ee_spec = response.workflow.runtime_specs.ee_spec["strategyEESpec"]
    assert ee_spec["runtime"]["timeframe"] == "5m"
    assert ee_spec["layers"]["profit"][1]["params"]["monitorTimeframe"] == "5m"
    assert response.workflow.simulation_spec["profiles"][0]["timeframe"] == "5m"


def test_validate_workflow_reports_inconsistent_node_timeframes(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-timeframe-conflict",
        name="Timeframe Conflict",
        executionProfile={"mode": "research", "symbol": "MNQ", "timeframe": "1m", "timezone": "America/New_York"},
        universeSpec={"symbols": ["MNQ"], "instrumentType": "futures", "primaryTimeframe": "1m"},
        nodes=[
            {
                "nodeId": "market_bars_mnq",
                "type": "source.market_bars",
                "title": "MNQ bars",
                "config": {"symbol": "MNQ", "timeframe": "5m"},
            },
            {
                "nodeId": "features",
                "type": "feature.indicator_pack",
                "title": "Features",
                "config": {"timeframe": "1m", "indicators": []},
            },
        ],
    )

    response = service.validate_workflow(StrategyStudioWorkflowValidateRequest(workflow=workflow))

    assert response.ok is False
    issue = next(item for item in response.issues if item.path == "nodes")
    assert "market data timeframe 5m" in issue.message
    assert "nodes[1].config.timeframe (features)=1m" in issue.message


def test_apply_spec_templates_uses_backend_builders_and_validates(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    old_workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-old-context-spec",
        name="Old Context Spec",
        executionProfile={"mode": "research", "symbol": "MNQ", "timeframe": "5m", "timezone": "America/New_York"},
        universeSpec={"symbols": ["MNQ"], "instrumentType": "futures", "primaryTimeframe": "5m"},
    )
    asyncio.run(workflow_store.save_workflow(old_workflow))

    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-template-apply",
        name="Template Apply",
        executionProfile={"mode": "research", "symbol": "NQ", "timeframe": "1m", "timezone": "America/New_York"},
        universeSpec={"symbols": ["NQ", "MNQ"], "instrumentType": "futures", "primaryTimeframe": "1m"},
    )

    risk_response = service.apply_spec_template(
        StrategyStudioSpecTemplateApplyRequest(
            kind="risk",
            templateId="risk_template.minimal_guardrails",
            workflow=workflow,
            workflowId=workflow.workflow_id,
        )
    )
    workflow.runtime_specs.risk_spec = risk_response.spec
    ee_response = service.apply_spec_template(
        StrategyStudioSpecTemplateApplyRequest(
            kind="ee",
            templateId="ee_template.intraday_trend_atr_trailing",
            workflow=workflow,
            workflowId=workflow.workflow_id,
        )
    )

    assert risk_response.validation is not None
    assert risk_response.validation.ok is True
    assert risk_response.validation.normalized_spec.metadata.workflow_id == workflow.workflow_id
    risk_template_rule_types: dict[str, set[str]] = {}
    for template_id in [
        "risk_template.minimal_guardrails",
        "risk_template.trend_guardrails",
        "risk_template.position_loss_controls",
    ]:
        response = service.apply_spec_template(
            StrategyStudioSpecTemplateApplyRequest(
                kind="risk",
                templateId=template_id,
                workflow=workflow,
                workflowId=workflow.workflow_id,
            )
        )
        risk_template_rule_types[template_id] = {
            str(rule["type"])
            for rules in response.spec["rules"].values()
            for rule in rules
        }
    assert risk_template_rule_types["risk_template.trend_guardrails"] > risk_template_rule_types["risk_template.minimal_guardrails"]
    assert risk_template_rule_types["risk_template.position_loss_controls"] > risk_template_rule_types["risk_template.minimal_guardrails"]
    assert "market_data_freshness_gate" in risk_template_rule_types["risk_template.trend_guardrails"]
    assert "max_unrealized_loss" in risk_template_rule_types["risk_template.position_loss_controls"]
    assert ee_response.validation is not None
    assert ee_response.validation.ok is True
    assert ee_response.validation.normalized_spec.metadata.workflow_id == workflow.workflow_id
    assert risk_response.spec["rules"]["preEntry"][0]["type"] == "daily_trade_limit"
    ee_layers = ee_response.spec["strategyEESpec"]["layers"]
    assert [rule["ruleId"] for rule in ee_layers["risk"]] == [
        "hard_stop.atr_multiple",
        "stale_data.freeze_or_exit",
    ]
    assert [rule["ruleId"] for rule in ee_layers["profit"]] == [
        "take_profit.rr",
        "break_even.after_rr",
        "trailing_stop.atr",
        "profit_giveback.percent",
    ]


def test_workflow_summary_filters_availability_and_name_query() -> None:
    items = [
        StrategyStudioWorkflowSummary(
            workflowId="wf-active-bollinger",
            name="Bollinger squeeze breakout",
            tags=[],
            status="active",
        ),
        StrategyStudioWorkflowSummary(
            workflowId="wf-archived-bollinger",
            name="Archived Bollinger idea",
            tags=[],
            status="archived",
        ),
        StrategyStudioWorkflowSummary(
            workflowId="wf-active-trend",
            name="Trend Tracker",
            tags=[],
            status="active",
        ),
    ]

    available = StrategyStudioService._filter_workflow_summaries(
        items,
        availability="available",
        query="bollinger",
    )
    all_matches = StrategyStudioService._filter_workflow_summaries(
        items,
        availability="all",
        query="bollinger",
    )

    assert [item.workflow_id for item in available] == ["wf-active-bollinger"]
    assert [item.workflow_id for item in all_matches] == ["wf-active-bollinger", "wf-archived-bollinger"]


@pytest.mark.asyncio
async def test_workflow_versions_mark_active_version_as_latest_for_cloud_consumers() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker",
        name="TrendTracker 2.1 Pro",
        nodes=[],
        edges=[],
    )

    class _WorkflowStore:
        async def list_workflow_versions(self, workflow_id: str, *, page: int, page_size: int):
            assert workflow_id == "wf-trendtracker"
            return (
                [
                    {"version": 36, "changeNote": "draft metadata update", "updatedAt": "2026-06-21T19:16:46+00:00"},
                    {"version": 32, "changeNote": "active metadata update", "updatedAt": "2026-06-20T19:16:46+00:00"},
                ],
                2,
            )

        async def get_current_version_state(self, workflow_id: str):
            assert workflow_id == "wf-trendtracker"
            return 32, "2026-06-20T19:16:46+00:00"

    service = StrategyStudioService.__new__(StrategyStudioService)
    service._workflow_store = _WorkflowStore()
    service._find_workflow = lambda workflow_id: (SimpleNamespace(context_id="guest"), workflow)

    response = await service.list_workflow_versions("wf-trendtracker")

    by_version = {item.version: item for item in response.items}
    assert response.items[0].version == 32
    assert by_version[32].is_active_version is True
    assert by_version[32].is_latest_version is True
    assert by_version[36].is_active_version is False
    assert by_version[36].is_latest_version is False


@pytest.mark.asyncio
async def test_node_config_projection_reads_database_workflow_not_process_cache() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-database-only",
        name="Database-only workflow",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="signal",
                type="signal.rule",
                title="Signal",
                config={"threshold": 42},
            )
        ],
        edges=[],
    )

    class _WorkflowStore:
        async def get_workflow_from_repository(self, workflow_id: str):
            assert workflow_id == "wf-database-only"
            return workflow, "user_1", "tenant_1", "2026-07-15T00:00:00+00:00"

    service = StrategyStudioService.__new__(StrategyStudioService)
    service._workflow_store = _WorkflowStore()
    service._get_workflow_draft = lambda _workflow_id: (_ for _ in ()).throw(AssertionError("cache read"))

    projection = await service.get_workflow_node_config_projection("wf-database-only")

    assert projection.workflow_id == "wf-database-only"
    assert projection.nodes[0].node_id == "signal"
    assert projection.nodes[0].config == {"threshold": 42}


@pytest.mark.asyncio
async def test_non_versioned_workflow_save_preserves_existing_change_note() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker",
        name="TrendTracker 2.1 Pro",
        description="Original release",
        nodes=[],
        edges=[],
    )

    class _Repository(StrategyStudioWorkflowDefinitionRepository):
        def __init__(self) -> None:
            super().__init__(lambda: None)  # type: ignore[arg-type]
            self.definition = {
                "id": 1,
                "current_version": 7,
                "workflow_json": json.dumps(workflow.model_dump(by_alias=True), separators=(",", ":")),
                "updated_at": "2026-06-22T10:00:00+00:00",
            }
            self.versions = {
                7: {
                    "id": 17,
                    "version": 7,
                    "parent_version": 6,
                    "workflow_json": self.definition["workflow_json"],
                    "change_note": "v7 release notes",
                    "updated_at": "2026-06-22T10:00:00+00:00",
                }
            }

        async def execute(self, sql, parameters=None, *, commit=True):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            params = tuple(parameters or ())
            if normalized_sql.startswith("ALTER TABLE studio_workflow_definitions"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("ALTER TABLE studio_workflow_versions"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_versions SET updated_at = created_at"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_definitions d"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("CREATE INDEX IF NOT EXISTS idx_studio_workflow_definitions_owner"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_definitions SET name ="):
                self.definition["current_version"] = int(params[5])
                self.definition["workflow_json"] = params[6]
                self.definition["updated_at"] = "2026-06-22T10:05:00+00:00"
                return SimpleNamespace(rowcount=1)
            if normalized_sql.startswith("UPDATE studio_workflow_versions SET workflow_json = ?"):
                version = int(params[7])
                self.versions[version]["workflow_json"] = params[0]
                self.versions[version]["updated_at"] = "2026-06-22T10:05:00+00:00"
                return SimpleNamespace(rowcount=1)
            raise AssertionError(f"Unexpected execute SQL: {normalized_sql}")

        async def fetch_one(self, sql, parameters=None):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            params = tuple(parameters or ())
            if normalized_sql.startswith("SELECT id, current_version, workflow_json"):
                return dict(self.definition)
            if normalized_sql.startswith("SELECT current_version FROM studio_workflow_definitions"):
                return {"current_version": self.definition["current_version"]}
            if normalized_sql.startswith("SELECT MAX(version) AS latest_version FROM studio_workflow_versions"):
                return {"latest_version": max(self.versions)}
            if normalized_sql.startswith("SELECT id FROM studio_workflow_versions WHERE workflow_id = ? AND version = ?"):
                version = int(params[1])
                row = self.versions.get(version)
                return {"id": row["id"]} if row else None
            if normalized_sql.startswith("SELECT updated_at FROM studio_workflow_definitions"):
                return {"updated_at": self.definition["updated_at"]}
            if normalized_sql.startswith("SELECT COUNT(*) AS total FROM studio_workflow_versions"):
                return {"total": len(self.versions)}
            raise AssertionError(f"Unexpected fetch_one SQL: {normalized_sql}")

        async def fetch_all(self, sql, parameters=None):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            if normalized_sql.startswith("SELECT version, parent_version, change_note, updated_at FROM studio_workflow_versions"):
                return [
                    {
                        "version": row["version"],
                        "parent_version": row.get("parent_version"),
                        "change_note": row["change_note"],
                        "updated_at": row["updated_at"],
                    }
                    for row in sorted(self.versions.values(), key=lambda item: int(item["version"]), reverse=True)
                ]
            raise AssertionError(f"Unexpected fetch_all SQL: {normalized_sql}")

    repository = _Repository()
    updated = workflow.model_copy(deep=True)
    updated.description = "Metadata refresh should not replace release notes"

    await repository.save_workflow(
        updated,
        record_version=False,
    )

    items, _ = await repository.list_workflow_versions("wf-trendtracker", page=1, page_size=10)
    saved_snapshot = json.loads(str(repository.versions[7]["workflow_json"]))
    assert items[0]["changeNote"] == "v7 release notes"
    assert items[0]["parentVersion"] == 6
    assert saved_snapshot["description"] == "Metadata refresh should not replace release notes"


@pytest.mark.asyncio
async def test_versioned_workflow_save_records_parent_version_from_active_version() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-branching",
        name="Branching Workflow",
        description="v2 active",
        nodes=[],
        edges=[],
    )

    class _Repository(StrategyStudioWorkflowDefinitionRepository):
        def __init__(self) -> None:
            super().__init__(lambda: None)  # type: ignore[arg-type]
            self.definition = {
                "id": 1,
                "current_version": 2,
                "workflow_json": json.dumps(workflow.model_dump(by_alias=True), separators=(",", ":")),
                "updated_at": "2026-06-22T10:00:00+00:00",
            }
            self.versions = {
                2: {
                    "id": 12,
                    "version": 2,
                    "parent_version": 1,
                    "workflow_json": self.definition["workflow_json"],
                    "change_note": "v2 active",
                    "updated_at": "2026-06-22T10:00:00+00:00",
                },
                4: {
                    "id": 14,
                    "version": 4,
                    "parent_version": 3,
                    "workflow_json": self.definition["workflow_json"],
                    "change_note": "v4 latest",
                    "updated_at": "2026-06-22T10:02:00+00:00",
                },
            }

        async def execute(self, sql, parameters=None, *, commit=True):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            params = tuple(parameters or ())
            if normalized_sql.startswith("ALTER TABLE studio_workflow_definitions"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("ALTER TABLE studio_workflow_versions"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_versions SET updated_at = created_at"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_definitions d"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("CREATE INDEX IF NOT EXISTS idx_studio_workflow_definitions_owner"):
                return SimpleNamespace(rowcount=0)
            if normalized_sql.startswith("UPDATE studio_workflow_definitions SET name ="):
                self.definition["current_version"] = int(params[5])
                self.definition["workflow_json"] = params[6]
                self.definition["updated_at"] = "2026-06-22T10:05:00+00:00"
                return SimpleNamespace(rowcount=1)
            if normalized_sql.startswith("INSERT INTO studio_workflow_versions"):
                version = int(params[1])
                self.versions[version] = {
                    "id": version,
                        "version": version,
                        "parent_version": params[2],
                        "workflow_json": params[3],
                        "change_note": params[9],
                        "updated_at": "2026-06-22T10:05:00+00:00",
                    }
                return SimpleNamespace(rowcount=1)
            raise AssertionError(f"Unexpected execute SQL: {normalized_sql}")

        async def fetch_one(self, sql, parameters=None):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            params = tuple(parameters or ())
            if normalized_sql.startswith("SELECT id, current_version, workflow_json"):
                return dict(self.definition)
            if normalized_sql.startswith("SELECT current_version FROM studio_workflow_definitions"):
                return {"current_version": self.definition["current_version"]}
            if normalized_sql.startswith("SELECT MAX(version) AS latest_version FROM studio_workflow_versions"):
                return {"latest_version": max(self.versions)}
            if normalized_sql.startswith("SELECT id FROM studio_workflow_versions WHERE workflow_id = ? AND version = ?"):
                version = int(params[1])
                row = self.versions.get(version)
                return {"id": row["id"]} if row else None
            if normalized_sql.startswith("SELECT updated_at FROM studio_workflow_definitions"):
                return {"updated_at": self.definition["updated_at"]}
            if normalized_sql.startswith("SELECT COUNT(*) AS total FROM studio_workflow_versions"):
                return {"total": len(self.versions)}
            raise AssertionError(f"Unexpected fetch_one SQL: {normalized_sql}")

        async def fetch_all(self, sql, parameters=None):  # type: ignore[override, no-untyped-def]
            normalized_sql = " ".join(str(sql).split())
            if normalized_sql.startswith("SELECT version, parent_version, change_note, updated_at FROM studio_workflow_versions"):
                return [
                    {
                        "version": row["version"],
                        "parent_version": row.get("parent_version"),
                        "change_note": row["change_note"],
                        "updated_at": row["updated_at"],
                    }
                    for row in sorted(self.versions.values(), key=lambda item: int(item["version"]), reverse=True)
                ]
            raise AssertionError(f"Unexpected fetch_all SQL: {normalized_sql}")

    repository = _Repository()
    updated = workflow.model_copy(deep=True)
    updated.description = "v5 based on v2"

    await repository.save_workflow(
        updated,
        record_version=True,
        change_note="branch from v2",
    )

    items, _ = await repository.list_workflow_versions("wf-branching", page=1, page_size=10)
    by_version = {item["version"]: item for item in items}
    assert by_version[5]["parentVersion"] == 2
    assert by_version[5]["changeNote"] == "branch from v2"


def test_publishable_workflow_must_output_trade_signal_batch() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-publishable-decision-only",
        name="Decision Only Publishable",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Coded Decision",
                config={"sourceCode": "def generate_signals(context):\n    return []\n"},
            )
        ],
        outputNodeId="decision",
        outputContract=StrategyStudioWorkflowOutputContract(type="trade_signal_batch", publishable=True),
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(
        item.severity == "error"
        and item.path == "outputNodeId"
        and "trade_signal_batch" in item.message
        and "decision.coded_signal" in item.message
        for item in issues
    )


def _build_bars(count: int = 720) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        if index < count - 120:
            price += 0.05
        else:
            price += 0.4
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price - 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + (index % 15) * 20,
            }
        )
    return bars


def _build_bars_from(start: datetime, count: int) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        price += 0.1
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price - 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + index,
            }
        )
    return bars


def test_daily_futures_bars_are_current_during_sunday_evening_session() -> None:
    assert _bars_are_current_for_realtime(
        [
            {
                "timestamp": "2026-06-26T21:00:00+00:00",
                "end": "2026-06-26T21:00:00+00:00",
                "open": 1.0,
                "high": 2.0,
                "low": 1.0,
                "close": 1.5,
            }
        ],
        symbol="MNQ",
        timeframe="1d",
        interval_seconds=86400,
        now=datetime(2026, 6, 29, 1, 20, tzinfo=UTC),
    )


def test_intraday_atr_ignores_cross_session_timestamp_gap() -> None:
    start = datetime(2026, 6, 10, 14, 0, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    for index in range(14):
        timestamp = start + timedelta(minutes=5 * index)
        close = 100.0 + index
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    gap_timestamp = datetime(2026, 6, 11, 14, 0, tzinfo=UTC)
    bars.append(
        {
            "timestamp": gap_timestamp.isoformat(),
            "high": 505.0,
            "low": 495.0,
            "close": 500.0,
        }
    )

    atr = _atr_series(
        [float(item["high"]) for item in bars],
        [float(item["low"]) for item in bars],
        [float(item["close"]) for item in bars],
        14,
        timestamps=[item["timestamp"] for item in bars],
    )

    assert atr[-1] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_indicator_pack_sorts_bars_before_calculating_atr() -> None:
    start = datetime(2026, 6, 10, 14, 0, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    for index in range(20):
        timestamp = start + timedelta(minutes=5 * index)
        close = 100.0 + index
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "symbol": "MNQ",
                "high": close + 5.0,
                "low": close - 5.0,
                "close": close,
            }
        )
    reversed_bars = list(reversed(bars))
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="features_5m",
        type="feature.indicator_pack",
        title="5m Features",
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="ATR Sort Test",
        nodes=[node],
    )

    output = await engine._execute_indicator_pack(  # noqa: SLF001
        node,
        {"bars": reversed_bars},
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    latest = output["data"]["latest"]
    assert latest["timestamp"] == bars[-1]["time"]
    assert latest["close"] == pytest.approx(119.0)
    assert latest["atr"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_indicator_pack_materializes_lorentzian_classifier_outputs() -> None:
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    bars = []
    for index in range(96):
        close = 100.0 + index * 0.15 + (1.2 if index % 7 < 3 else -0.8)
        bars.append({
            "timestamp": (start + timedelta(days=index)).isoformat(),
            "symbol": "SPY",
            "open": close - 0.2,
            "high": close + 0.8,
            "low": close - 0.8,
            "close": close,
            "volume": 1000 + index,
        })
    node = StrategyStudioWorkflowNode(
        nodeId="indicator_pack",
        type="feature.indicator_pack",
        title="Lorentzian Classification Feature Pack",
        config={
            "features": [
                {"id": "rsi_14", "type": "rsi", "inputs": {"source": "close"}, "params": {"length": 14}, "outputs": ["rsi_14"]},
                {"id": "cci_20", "type": "cci", "inputs": {"source": "hlc3"}, "params": {"length": 20}, "outputs": ["cci_20"]},
                {"id": "adx_14", "type": "adx", "params": {"length": 14}, "outputs": ["adx_14"]},
                {"id": "classifier", "type": "lorentzian_classification", "inputs": {"featureRefs": ["rsi_14", "cci_20", "adx_14"]}, "params": {"neighborsCount": 8, "maxBarsBack": 80, "predictionHorizonBars": 4, "chronologicalSpacingBars": 4}, "outputs": ["lorentzian_prediction", "lorentzian_signal"]},
            ],
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-lorentzian", name="Lorentzian", nodes=[node])

    output = await StrategyStudioWorkflowEngine()._execute_indicator_pack(  # noqa: SLF001
        node, {"bars": bars}, WorkflowExecutionContext(workflow=workflow, inputs={}, variables={})
    )

    feature_rows = output["data"]["featureRows"]
    assert "lorentzian_prediction" in output["data"]["latest"]
    assert "lorentzian_signal" in output["data"]["latest"]
    assert any(row["lorentzian_signal"] in {-1, 0, 1} for row in feature_rows)


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_blocks_decision_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="max_qty",
        type="risk.runtime_rule",
        title="Max Quantity",
        config={"scope": "order", "type": "max_order_quantity", "params": {"maxQuantity": 1}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 2, "timestamp": "2026-04-27T14:40:00+00:00"},
            }
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "HOLD"
    assert output["data"]["blockedAction"] == "BUY"
    assert output["data"]["preEntryRisk"]["decision"] == "block"
    assert output["data"]["preEntryRisk"]["metrics"]["quantity"] == pytest.approx(2)
    assert output["meta"]["runtimeRiskDecision"] == "block"


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_degrades_decision_quantity_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="risk_score",
        type="risk.runtime_rule",
        title="Risk Score",
        config={
            "scope": "position",
            "type": "reduce_on_risk_score",
            "params": {"degradeThreshold": 0.7, "blockThreshold": 0.95, "degradePositionMultiplier": 0.25},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 4},
            },
            "context": {"riskScore": 0.8},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "BUY"
    assert output["data"]["quantity"] == pytest.approx(1)
    assert output["data"]["effectiveQuantity"] == pytest.approx(1)
    assert output["data"]["quantityMultiplier"] == pytest.approx(0.25)
    assert output["data"]["preEntryRisk"]["decision"] == "degrade"
    assert output["meta"]["runtimeRiskDecision"] == "degrade"


@pytest.mark.asyncio
async def test_runtime_risk_rule_node_supports_order_execution_guard_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="slippage",
        type="risk.runtime_rule",
        title="Slippage",
        config={"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 2}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-runtime-risk", name="Runtime Risk", nodes=[node])

    output = await engine._execute_runtime_risk_rule(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {"symbol": "MNQ", "action": "BUY", "quantity": 1, "estimatedSlippageTicks": 3},
            }
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"] == "HOLD"
    assert output["data"]["preEntryRisk"]["decision"] == "block"
    assert output["data"]["preEntryRisk"]["metrics"]["slippageTicks"] == pytest.approx(3)


@pytest.mark.asyncio
async def test_exit_ee_rule_node_exits_on_hard_stop_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="hard_stop",
        type="exit.ee_rule",
        title="Hard Stop",
        config={
            "ruleId": "hard_stop.fixed_points",
            "layer": "risk",
            "type": "hardStop",
            "params": {"value": 5, "orderType": "STP"},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    output = await engine._execute_exit_ee_rule(  # noqa: SLF001
        node,
        {
            "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
            "market": {"price": 94, "timestamp": "2026-04-27T14:40:00+00:00"},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["type"] == "exit_decision"
    assert output["data"]["action"]["type"] == "EXIT_POSITION"
    assert output["data"]["action"]["targetPrice"] == pytest.approx(95)
    assert output["data"]["source"]["ruleId"] == "hard_stop.fixed_points"
    assert output["meta"]["ruleId"] == "hard_stop.fixed_points"


@pytest.mark.asyncio
async def test_exit_ee_rule_node_exits_on_take_profit_rr_from_node_config() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="take_profit",
        type="exit.ee_rule",
        title="Take Profit",
        config={
            "ruleId": "take_profit.rr",
            "layer": "profit",
            "type": "takeProfit",
            "params": {"rr": 2.0, "orderType": "LMT"},
        },
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    output = await engine._execute_exit_ee_rule(  # noqa: SLF001
        node,
        {
            "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
            "risk": {"initialRiskPoints": 5},
            "market": {"price": 111, "timestamp": "2026-04-27T14:40:00+00:00"},
        },
        WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
    )

    assert output["data"]["action"]["type"] == "EXIT_POSITION"
    assert output["data"]["action"]["targetPrice"] == pytest.approx(110)
    assert output["data"]["source"]["ruleId"] == "take_profit.rr"


@pytest.mark.asyncio
async def test_exit_ee_rule_node_requires_node_rule_identity() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="bad_exit",
        type="exit.ee_rule",
        title="Bad Exit",
        config={"ruleId": "hard_stop.fixed_points", "params": {"value": 5}},
    )
    workflow = StrategyStudioWorkflowDefinition(workflowId="wf-ee-rule", name="EE Rule", nodes=[node])

    with pytest.raises(RuntimeError, match="ruleId`, `layer`, and `type"):
        await engine._execute_exit_ee_rule(  # noqa: SLF001
            node,
            {
                "position": {"symbol": "MNQ", "side": "long", "quantity": 1, "entryPrice": 100},
                "market": {"price": 94},
            },
            WorkflowExecutionContext(workflow=workflow, inputs={}, variables={}),
        )


@pytest.mark.asyncio
async def test_market_bars_source_sorts_inline_bars_before_slicing_lookback() -> None:
    bars = _build_bars_from(datetime(2026, 6, 10, 14, 0, tzinfo=UTC), 60)
    reversed_bars = list(reversed(bars))
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="bars_5m",
        type="source.market_bars",
        title="5m Bars",
        config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Bars Sort Test",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(workflow=workflow, inputs={"bars": reversed_bars}, variables={}),
    )

    assert len(output["bars"]) == 50
    assert output["bars"][0]["timestamp"] == bars[10]["timestamp"]
    assert output["bars"][-1]["timestamp"] == bars[-1]["timestamp"]


@pytest.mark.asyncio
async def test_market_bars_node_timeframe_overrides_trigger_timeframe() -> None:
    bars = _build_bars_from(datetime(2026, 6, 10, 14, 0, tzinfo=UTC), 60)
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="bars_1h",
        type="source.market_bars",
        title="1h Bars",
        config={"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-multi-timeframe",
        name="Multi Timeframe Test",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(
            workflow=workflow,
            inputs={"bars_1h": bars},
            variables={"runtimeMode": "backtest", "timeframe": "5m"},
        ),
    )

    assert output["timeframe"] == "1h"


@pytest.mark.asyncio
async def test_market_bars_realtime_skips_stale_inline_bars() -> None:
    stale_bars = _build_bars_from(datetime(2026, 6, 10, 14, 0, tzinfo=UTC), 60)
    fresh_bars = _build_bars_from(datetime.now(UTC) - timedelta(minutes=60), 60)
    market_data_client = _WorkflowBulkMarketDataClient(fresh_bars)
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    node = StrategyStudioWorkflowNode(
        nodeId="bars_5m",
        type="source.market_bars",
        title="5m Bars",
        config={
            "symbol": "MNQ",
            "timeframe": "5m",
            "lookbackBars": 50,
            "bars": stale_bars,
        },
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Bars Realtime Test",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(
            workflow=workflow,
            inputs={},
            variables={"runtimeMode": "realtime"},
        ),
    )

    assert output["source"] == "market_data_service"
    assert market_data_client.calls
    assert output["bars"][-1]["timestamp"] == fresh_bars[-1]["timestamp"]


@pytest.mark.asyncio
async def test_market_bars_realtime_skips_stale_history_cache() -> None:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    stale_cache_bars = _build_bars_from(now - timedelta(days=3), 300)
    fresh_historical_bars = _build_bars_from(now - timedelta(minutes=300), 60)
    market_data_client = _WorkflowSourceAwareMarketDataClient(
        cache_bars=stale_cache_bars,
        historical_bars=fresh_historical_bars,
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: None  # type: ignore[method-assign]
    node = StrategyStudioWorkflowNode(
        nodeId="bars_5m",
        type="source.market_bars",
        title="5m Bars",
        config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-test",
        name="Bars Realtime Test",
        executionProfile={"symbol": "MNQ", "timeframe": "5m"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(
            workflow=workflow,
            inputs={},
            variables={"runtimeMode": "realtime"},
        ),
    )

    assert [call.get("source") for call in market_data_client.calls] == ["cache", "ib"]
    assert output["source"] == "market_data_service"
    assert output["bars"][-1]["timestamp"] == fresh_historical_bars[-1]["timestamp"]


@pytest.mark.asyncio
async def test_market_bars_backtest_inline_bars_keep_full_window() -> None:
    bars = _build_bars_from(datetime(2020, 6, 1, 8, 0, tzinfo=UTC), 120)
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="market_bars",
        type="input.market_bars",
        title="Market Bars",
        config={"symbol": "SPY", "timeframe": "1h", "lookbackBars": 50},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-backtest-bars",
        name="Backtest Bars",
        executionProfile={"symbol": "SPY", "timeframe": "1h"},
        nodes=[node],
    )

    output = await engine._execute_market_bars(  # noqa: SLF001
        node,
        {},
        WorkflowExecutionContext(workflow=workflow, inputs={"bars": bars}, variables={"runtimeMode": "backtest"}),
    )

    assert len(output["bars"]) == 120
    assert output["bars"][0]["timestamp"] == bars[0]["timestamp"]
    assert output["bars"][-1]["timestamp"] == bars[-1]["timestamp"]
    assert output["effectiveBars"] == 120


def _build_downtrend_bars(count: int = 720) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        if index < count - 120:
            price -= 0.05
        else:
            price -= 0.4
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price + 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + (index % 15) * 20,
            }
        )
    return bars


def _bars_through_latest_trendtracker_signal(
    bars: list[dict[str, object]],
    config: dict[str, object],
) -> list[dict[str, object]]:
    emitted = emit_trendtracker_state_machine_signals(bars, config, symbol="MNQ")
    assert emitted
    latest_index = int(emitted[-1]["barIndex"])
    return bars[: latest_index + 1]


class _WorkflowMarketDataClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        return type(
            "Response",
            (),
            {
                "items": [
                    type(
                        "Bar",
                        (),
                        {
                            "model_dump": lambda self, mode="json": {
                                "timestamp": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
                                "open": 1.0,
                                "high": 2.0,
                                "low": 1.0,
                                "close": 1.5,
                                "volume": 10.0,
                            }
                        },
                    )()
                ]
            },
        )()


class _WorkflowBulkMarketDataClient:
    def __init__(self, bars: list[dict[str, object]]) -> None:
        self.bars = list(bars)
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in self.bars]},
        )()


class _WorkflowSourceAwareMarketDataClient:
    def __init__(
        self,
        *,
        cache_bars: list[dict[str, object]],
        historical_bars: list[dict[str, object]],
    ) -> None:
        self.cache_bars = list(cache_bars)
        self.historical_bars = list(historical_bars)
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        rows = self.cache_bars if kwargs.get("source") == "cache" else self.historical_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


class _WorkflowPagedMarketDataClient:
    def __init__(
        self,
        *,
        current_session_bars: list[dict[str, object]],
        previous_session_bars: list[dict[str, object]],
        current_session_start: datetime,
    ) -> None:
        self.current_session_bars = list(current_session_bars)
        self.previous_session_bars = list(previous_session_bars)
        self.current_session_start = current_session_start
        self.calls: list[dict[str, object]] = []

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        end = kwargs.get("end")
        if kwargs.get("source") == "cache":
            rows = self.current_session_bars
        elif isinstance(end, datetime) and end < self.current_session_start:
            rows = self.previous_session_bars
        else:
            rows = self.current_session_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


class _WorkflowSparsePagedMarketDataClient:
    def __init__(
        self,
        *,
        current_session_bars: list[dict[str, object]],
        previous_session_bars: list[dict[str, object]],
        empty_pages_before_previous: int,
    ) -> None:
        self.current_session_bars = list(current_session_bars)
        self.previous_session_bars = list(previous_session_bars)
        self.empty_pages_before_previous = empty_pages_before_previous
        self.calls: list[dict[str, object]] = []
        self._historical_pages = 0

    async def fetch_historical(self, **kwargs):
        self.calls.append(dict(kwargs))
        if kwargs.get("source") == "cache":
            rows: list[dict[str, object]] = []
        else:
            self._historical_pages += 1
            if self._historical_pages == 1:
                rows = self.current_session_bars
            elif self._historical_pages <= self.empty_pages_before_previous + 1:
                rows = []
            else:
                rows = self.previous_session_bars

        class _Bar:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def model_dump(self, mode: str = "json") -> dict[str, object]:
                return dict(self._payload)

        return type(
            "Response",
            (),
            {"items": [_Bar(item) for item in rows]},
        )()


@pytest.mark.asyncio
async def test_market_bars_node_reads_market_data_history_cache() -> None:
    market_data_client = _WorkflowMarketDataClient()
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)

    await engine._load_bars_from_api(
        symbol="MNQ",
        timeframe="5m",
        start=datetime(2026, 1, 1, tzinfo=UTC),
        end=datetime(2026, 1, 1, 1, tzinfo=UTC),
    )

    assert market_data_client.calls
    assert market_data_client.calls[0]["source"] == "cache"
    assert market_data_client.calls[0]["schedule_backfill"] is False


@pytest.mark.asyncio
async def test_market_bars_node_reads_local_cache_when_market_data_endpoint_missing() -> None:
    class _LocalProvider:
        async def fetch_bars(self, symbol, timeframe, *, start=None, end=None):
            return _build_bars(80)

    market_data_client = MarketDataServiceClient("")
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: _LocalProvider()  # type: ignore[method-assign]
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-local-cache-no-market-data-url",
        name="Local Cache No Market Data URL",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
            ),
        ],
        edges=[],
        outputNodeId="bars",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert market_data_client.base_url == ""
    assert bars_run.output["source"] == "local_parquet"
    assert bars_run.output["stats"]["rows"] == 50


@pytest.mark.asyncio
async def test_research_market_bars_node_uses_latest_cached_history_when_recent_window_is_empty() -> None:
    class _LocalProvider:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def fetch_bars(self, symbol, timeframe, *, start=None, end=None):
            self.calls.append({"symbol": symbol, "timeframe": timeframe, "start": start, "end": end})
            if start is not None:
                from src.market_data.storage import DataUnavailableError

                raise DataUnavailableError("No bars in recent window", reason="window_empty")
            return _build_bars(80)

    provider = _LocalProvider()
    engine = StrategyStudioWorkflowEngine(market_data_client=MarketDataServiceClient(""))
    engine._get_local_bar_provider = lambda: provider  # type: ignore[method-assign]
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-local-cache-latest-research",
        name="Local Cache Latest Research",
        executionProfile=StrategyStudioWorkflowExecutionProfile(mode="research"),
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MES", "timeframe": "1m", "lookbackBars": 50},
            ),
        ],
        edges=[],
        outputNodeId="bars",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert bars_run.output["source"] == "local_parquet"
    assert bars_run.output["stats"]["rows"] == 50
    assert len(provider.calls) == 2
    assert provider.calls[0]["start"] is not None
    assert provider.calls[1]["start"] is None


@pytest.mark.asyncio
async def test_market_bars_node_refills_short_history_cache_from_historical_source() -> None:
    market_data_client = _WorkflowSourceAwareMarketDataClient(
        cache_bars=_build_bars(10),
        historical_bars=_build_bars(80),
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: None  # type: ignore[method-assign]
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-history-cache-refill",
        name="History Cache Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=_minimal_signal_rule_dsl_config(direction="long_short", lookback=62),
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert [call.get("source") for call in market_data_client.calls] == ["cache"]
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 10


@pytest.mark.asyncio
async def test_market_bars_node_pages_previous_sessions_until_required_bars() -> None:
    current_session_start = datetime(2026, 6, 7, 22, 0, tzinfo=UTC)
    market_data_client = _WorkflowPagedMarketDataClient(
        current_session_bars=_build_bars_from(current_session_start, 71),
        previous_session_bars=_build_bars_from(datetime(2026, 6, 5, 13, 30, tzinfo=UTC), 90),
        current_session_start=current_session_start,
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-previous-session-refill",
        name="Previous Session Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 75},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 50, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=_minimal_signal_rule_dsl_config(direction="long_short", lookback=149),
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow)

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    assert run.status == "completed"
    assert [call.get("source") for call in market_data_client.calls] == ["cache"]
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 71


@pytest.mark.asyncio
async def test_market_bars_node_keeps_paging_across_empty_historical_windows() -> None:
    market_data_client = _WorkflowSparsePagedMarketDataClient(
        current_session_bars=_build_bars_from(datetime(2026, 6, 7, 22, 0, tzinfo=UTC), 93),
        previous_session_bars=_build_bars_from(datetime(2026, 6, 5, 13, 30, tzinfo=UTC), 90),
        empty_pages_before_previous=6,
    )
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    engine._get_local_bar_provider = lambda: None  # type: ignore[method-assign]
    result = await engine._load_required_bars_from_api(
        symbol="MNQ",
        timeframe="5m",
        start=datetime(2026, 6, 7, 18, 0, tzinfo=UTC),
        end=datetime(2026, 6, 8, 5, 45, tzinfo=UTC),
        required_lookback=150,
        interval_seconds=300,
        source="ib",
    )

    assert len(result) == 183
    assert [call.get("source") for call in market_data_client.calls] == ["ib"] * 8


@pytest.mark.asyncio
async def test_market_bars_node_refills_insufficient_inline_bars_for_trendtracker() -> None:
    market_data_client = _WorkflowBulkMarketDataClient(_build_bars(100))
    engine = StrategyStudioWorkflowEngine(market_data_client=market_data_client)
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trendtracker-inline-refill",
        name="TrendTracker Inline Refill",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 50},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 30, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=_minimal_signal_rule_dsl_config(direction="long_short", lookback=89),
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars",
                toNodeId="features",
                toInputKey="bars",
                fromPath="$.data.bars",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="decision",
                toInputKey="features",
                fromPath="$",
            ),
        ],
        outputNodeId="decision",
    )

    run = await engine.run(workflow, inputs={"bars": _build_bars(13)})

    bars_run = next(item for item in run.node_runs if item.node_id == "bars")
    decision_run = next(item for item in run.node_runs if item.node_id == "decision")
    assert run.status == "completed"
    assert market_data_client.calls
    assert bars_run.output["source"] == "market_data_service"
    assert bars_run.output["stats"]["rows"] == 50
    assert decision_run.output["data"]["reason"] != "trendtracker_insufficient_bars"


@pytest.mark.asyncio
async def test_validate_default_trend_tracker_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context()

    response = service.validate_workflow(
        StrategyStudioWorkflowValidateRequest(
            context=context,
            workflowId="trend-tracker-v1",
        )
    )

    assert response.workflow_id == "trend-tracker-v1"
    assert response.ok is True
    assert not [item for item in response.issues if item.severity == "error"]
    bindings = service.resolve_workflow_bindings("trend-tracker-v1")
    assert bindings.items
    trend_binding = next(item for item in bindings.items if item["nodeId"] == "trend-tracker")
    assert trend_binding["inputs"][0]["sourceType"] == "edge"
    registry = service.get_node_registry()
    node_types = {item.node_type for item in registry.items}
    assert "source.market_bars" in node_types
    assert "feature.indicator_pack" in node_types
    assert "decision.signal_rule_engine" in node_types
    assert "execution.trade_signal_batch" in node_types
    assert "source.account_positions" in node_types
    assert "risk.trend_guardrails" in node_types
    assert "risk.runtime_rule" in node_types
    assert "risk.volatility_range_gate" in node_types
    assert "exit.ee_rule" in node_types
    bars_definition = next(item for item in registry.items if item.node_type == "source.market_bars")
    assert bars_definition.output_contract["primaryFromPath"] == "$.data.bars"
    assert "$.data.bars" in bars_definition.output_contract["compatibleFromPaths"]
    trade_plan_definition = next(item for item in registry.items if item.node_type == "signal.trade_plan")
    assert trade_plan_definition.input_contracts["strategy"]["preferredFromPaths"] == ["$"]
    assert "$.data" in trade_plan_definition.input_contracts["strategy"]["acceptedFromPaths"]
    runtime_rule_definition = next(item for item in registry.items if item.node_type == "risk.runtime_rule")
    assert runtime_rule_definition.output_contract["objectType"] == "decision_result"
    assert runtime_rule_definition.input_contracts["decision"]["preferredFromPaths"] == ["$"]
    assert runtime_rule_definition.input_contracts["context"]["acceptedFromPaths"] == ["$.data", "$"]
    exit_rule_definition = next(item for item in registry.items if item.node_type == "exit.ee_rule")
    assert exit_rule_definition.output_contract["objectType"] == "exit_decision"
    assert exit_rule_definition.input_contracts["position"]["acceptedFromPaths"] == ["$.data", "$"]
    assert exit_rule_definition.input_contracts["signal"]["expectedObjectTypes"] == ["decision_result", "trade_signal"]
    trend_guardrails_definition = next(item for item in registry.items if item.node_type == "risk.trend_guardrails")
    assert "trendFeatures" in trend_guardrails_definition.optional_input_keys
    assert trend_guardrails_definition.input_contracts["trendFeatures"]["allowMultiple"] is True
    assert trend_guardrails_definition.input_contracts["trendFeaturesList"]["allowMultiple"] is True


def test_runtime_and_exit_rule_nodes_validate_with_backend_registry_contracts() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-runtime-exit-nodes",
        name="Runtime And Exit Nodes",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 100},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={"hmaLen": 21, "rsiLen": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=_minimal_signal_rule_dsl_config(direction="long_short"),
            ),
            StrategyStudioWorkflowNode(
                nodeId="runtime_risk",
                type="risk.runtime_rule",
                title="Runtime Risk",
                config={"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 1}},
            ),
            StrategyStudioWorkflowNode(
                nodeId="position",
                type="source.account_positions",
                title="Position",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="quote",
                type="source.market_quote",
                title="Quote",
                config={"symbol": "MNQ"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="exit_rule",
                type="exit.ee_rule",
                title="Exit Rule",
                config={
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "params": {"value": 5},
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="runtime_risk", toInputKey="decision", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="position", toNodeId="exit_rule", toInputKey="position", fromPath="$.data"),
            StrategyStudioWorkflowEdge(fromNodeId="quote", toNodeId="exit_rule", toInputKey="market", fromPath="$.data"),
            StrategyStudioWorkflowEdge(fromNodeId="runtime_risk", toNodeId="exit_rule", toInputKey="signal", fromPath="$.data"),
        ],
        outputNodeId="exit_rule",
    )

    issues = engine.validate(workflow)

    assert not [item for item in issues if item.severity == "error"]


def test_workflow_validation_rejects_unknown_and_duplicate_disallowed_inputs() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-invalid-input-contract",
        name="Invalid Input Contract",
        nodes=[
            StrategyStudioWorkflowNode(nodeId="bars", type="source.market_bars", title="Bars", config={"symbol": "MNQ", "timeframe": "5m"}),
            StrategyStudioWorkflowNode(nodeId="features_a", type="feature.indicator_pack", title="Features A", config={}),
            StrategyStudioWorkflowNode(nodeId="features_b", type="feature.indicator_pack", title="Features B", config={}),
            StrategyStudioWorkflowNode(nodeId="decision", type="decision.signal_rule_engine", title="Decision", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features_a", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features_b", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features_a", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="features_b", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="decision", toInputKey="unknown", fromPath="$.data.bars"),
        ],
        outputNodeId="decision",
    )

    issues = engine.validate(workflow)

    assert any(item.path == "edges[4].toInputKey" and "unsupported input `unknown`" in item.message for item in issues)
    assert any(item.path == "nodes[3].inputs.features" and "does not allow multiple" in item.message for item in issues)


def test_workflow_node_semantics_registry_matches_backend_node_registry() -> None:
    engine = StrategyStudioWorkflowEngine()
    backend_node_types = {item.node_type for item in engine.list_node_definitions()}
    contract_node_types = set(_NODE_OUTPUT_CONTRACT_BY_TYPE)
    executor_node_types = set(engine._executors)  # noqa: SLF001

    assert WORKFLOW_NODE_TYPES <= backend_node_types
    assert WORKFLOW_NODE_TYPES <= contract_node_types
    assert WORKFLOW_NODE_TYPES <= executor_node_types


def test_service_node_registry_exposes_all_business_nodes_for_studio_palette(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    registry = service.get_node_registry()
    definitions = {item.node_type: item for item in registry.items}

    assert set(BUSINESS_NODE_SEMANTICS) <= set(definitions)
    assert definitions["source.market_bars"].status != "disabled"
    assert definitions["input.market_bars"].status == "disabled"
    for disabled_node_type in {
        "analysis.news_sentiment",
        "analysis.market_regime",
        "decision.ee_signal_engine",
        "exit.ee_rule",
        "risk.runtime_rule",
        "strategy.trend_tracker",
    }:
        assert definitions[disabled_node_type].status == "disabled"
    assert definitions["decision.coded_signal"].status == "not_recommended"
    assert definitions["workflow.subflow"].status == "not_recommended"
    for node_type in BUSINESS_NODE_SEMANTICS:
        definition = definitions[node_type]
        assert definition.config_schema is not None
        assert definition.input_contracts is not None
        assert definition.output_contract is not None
        assert definition.output_contract["objectType"] == _NODE_OUTPUT_CONTRACT_BY_TYPE[node_type]


@pytest.mark.asyncio
async def test_strategy_spec_draft_and_summary_preserve_business_node_graph(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-business-node-spec",
            "name": "Business Node Spec",
            "executionProfile": {"symbol": "MNQ", "timeframe": "5m", "duration": "1d"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                },
                {
                    "nodeId": "features",
                    "type": "feature.indicator_pack",
                    "title": "Features",
                    "config": {"hmaLen": 21, "rsiLen": 14},
                },
                {
                        "nodeId": "decision",
                        "type": "decision.signal_rule_engine",
                        "title": "Decision",
                        "config": _minimal_signal_rule_dsl_config(direction="long_only"),
                    },
                {
                    "nodeId": "volatility_gate",
                    "type": "risk.volatility_range_gate",
                    "title": "Volatility Gate",
                    "config": {"atrLen": 14, "rangeLookback": 12, "minAtrPoints": 1.25},
                },
                {
                    "nodeId": "runtime_risk",
                    "type": "risk.runtime_rule",
                    "title": "Runtime Risk",
                    "config": {"scope": "order", "type": "slippage_guard", "params": {"maxSlippageTicks": 1}},
                },
                {"nodeId": "position", "type": "source.account_positions", "title": "Position", "config": {}},
                {"nodeId": "quote", "type": "source.market_quote", "title": "Quote", "config": {"symbol": "MNQ"}},
                {
                    "nodeId": "exit_rule",
                    "type": "exit.ee_rule",
                    "title": "Exit Rule",
                    "config": {
                        "ruleId": "hard_stop.fixed_points",
                        "layer": "risk",
                        "type": "hardStop",
                        "params": {"value": 5},
                    },
                },
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "volatility_gate", "toInputKey": "decision", "fromPath": "$"},
                {"fromNodeId": "features", "toNodeId": "volatility_gate", "toInputKey": "features", "fromPath": "$"},
                {
                    "fromNodeId": "volatility_gate",
                    "toNodeId": "runtime_risk",
                    "toInputKey": "decision",
                    "fromPath": "$",
                },
                {"fromNodeId": "position", "toNodeId": "exit_rule", "toInputKey": "position", "fromPath": "$.data"},
                {"fromNodeId": "quote", "toNodeId": "exit_rule", "toInputKey": "market", "fromPath": "$.data"},
                {"fromNodeId": "runtime_risk", "toNodeId": "exit_rule", "toInputKey": "signal", "fromPath": "$.data"},
            ],
            "outputNodeId": "exit_rule",
        }
    )
    context = store.get_context()
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id
    store._contexts[context.context_id] = context  # noqa: SLF001

    draft = service.build_strategy_draft()
    strategy_spec = next(
        item["value"]
        for item in draft.strategy_payload["parameters"]
        if item["name"] == "strategy_spec"
    )
    stage_graph = strategy_spec["stageGraphSpec"]
    nodes = {item["nodeId"]: item for item in stage_graph["nodes"]}
    edges = {
        (item["fromNodeId"], item["toNodeId"], item["toInputKey"], item.get("fromPath"))
        for item in stage_graph["edges"]
    }

    assert nodes["volatility_gate"]["type"] == "risk.volatility_range_gate"
    assert nodes["volatility_gate"]["config"]["minAtrPoints"] == 1.25
    assert nodes["runtime_risk"]["type"] == "risk.runtime_rule"
    assert nodes["runtime_risk"]["config"]["params"]["maxSlippageTicks"] == 1
    assert nodes["exit_rule"]["type"] == "exit.ee_rule"
    assert nodes["exit_rule"]["config"]["ruleId"] == "hard_stop.fixed_points"
    assert ("volatility_gate", "runtime_risk", "decision", "$") in edges
    assert ("runtime_risk", "exit_rule", "signal", "$.data") in edges
    assert stage_graph["outputNodeId"] == "exit_rule"

    summary = service.get_strategy_spec_summary(workflow_id=workflow.workflow_id)
    summary_nodes = {item.node_id: item for item in summary.nodes}
    assert summary.mappings["specNodeCount"] == len(workflow.nodes)
    assert summary_nodes["volatility_gate"].node_type == "risk.volatility_range_gate"
    assert summary_nodes["runtime_risk"].output_object_type == "decision_result"
    assert summary_nodes["exit_rule"].output_object_type == "exit_decision"


@pytest.mark.asyncio
async def test_volatility_range_gate_blocks_low_volatility_compression() -> None:
    engine = StrategyStudioWorkflowEngine()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = [
        {
            "timestamp": start + timedelta(minutes=5 * index),
            "open": 100.0 + index * 0.02,
            "high": 100.2 + index * 0.02,
            "low": 99.9 + index * 0.02,
            "close": 100.05 + index * 0.02,
            "volume": 1000,
        }
        for index in range(30)
    ]
    node = StrategyStudioWorkflowNode(
        nodeId="volatility_gate",
        type="risk.volatility_range_gate",
        title="Volatility Gate",
        config={
            "atrLen": 14,
            "rangeLookback": 12,
            "minAtrPoints": 1,
            "minRangePoints": 5,
            "minRangeAtr": 2.2,
            "minBodyAtrRatio": 0.18,
            "minDirectionalEfficiency": 0.32,
        },
    )

    result = await engine._execute_volatility_range_gate(  # type: ignore[arg-type]
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {
                    "action": "BUY",
                    "symbol": "MNQ",
                    "timestamp": bars[-1]["timestamp"],
                    "confidence": 0.8,
                },
            },
            "bars": bars,
        },
        None,
    )

    data = result["data"]
    assert data["action"] == "HOLD"
    assert data["reason"] == "volatility_range_gate blocked entry"
    assert data["preEntryRisk"]["reason"] == "low_volatility_compression"
    assert "range_below_min" in data["preEntryRisk"]["reasons"]


def test_workflow_edge_paths_preserve_compatible_node_contract_paths() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-contract-canonicalization",
            "name": "Contract Canonicalization",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
                {"nodeId": "plan", "type": "signal.trade_plan", "title": "Plan", "config": {}},
                {"nodeId": "quote", "type": "source.market_quote", "title": "Quote", "config": {"symbol": "MNQ"}},
                {"nodeId": "guardrails", "type": "risk.signal_guardrails", "title": "Guardrails", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data"},
                {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$.data"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$.data"},
                {"fromNodeId": "signals", "toNodeId": "plan", "toInputKey": "strategy", "fromPath": "$.data"},
                {"fromNodeId": "quote", "toNodeId": "guardrails", "toInputKey": "market", "fromPath": "$"},
            ],
            "outputNodeId": "plan",
        }
    )

    edges = {(edge.from_node_id, edge.to_node_id, edge.to_input_key): edge.from_path for edge in workflow.edges}
    assert edges[("bars", "features", "bars")] == "$.data.bars"
    assert edges[("features", "decision", "features")] == "$.data"
    assert edges[("decision", "signals", "decision")] == "$.data"
    assert edges[("signals", "plan", "strategy")] == "$.data"
    assert edges[("quote", "guardrails", "market")] == "$"


@pytest.mark.asyncio
async def test_spec_deployments_are_versioned_per_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context().model_copy(deep=True)
    primary_workflow = context.workflow_definitions[0].model_copy(deep=True)
    secondary_workflow = primary_workflow.model_copy(deep=True)
    secondary_workflow.workflow_id = "wf-secondary"
    secondary_workflow.name = "Secondary Workflow"
    context.workflow_definitions = [primary_workflow, secondary_workflow]
    context.selected_workflow_id = primary_workflow.workflow_id
    await store.save_context(context)

    first_primary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=primary_workflow.workflow_id)
    )
    first_secondary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=secondary_workflow.workflow_id)
    )
    second_primary = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(workflowId=primary_workflow.workflow_id)
    )

    assert first_primary.deployment.deploy_version == 1
    assert first_secondary.deployment.deploy_version == 1
    assert second_primary.deployment.deploy_version == 2

    primary_deployments = service.list_spec_deployments(
        workflow_id=primary_workflow.workflow_id
    ).items
    secondary_deployments = service.list_spec_deployments(
        workflow_id=secondary_workflow.workflow_id
    ).items

    assert [item.deploy_version for item in primary_deployments] == [2, 1]
    assert all(item.workflow_id == primary_workflow.workflow_id for item in primary_deployments)
    assert [item.deploy_version for item in secondary_deployments] == [1]
    assert all(item.workflow_id == secondary_workflow.workflow_id for item in secondary_deployments)

    runtime_primary = service.get_runtime_summary(workflow_id=primary_workflow.workflow_id)
    runtime_secondary = service.get_runtime_summary(workflow_id=secondary_workflow.workflow_id)

    assert runtime_primary.latest_deployment is not None
    assert runtime_primary.latest_deployment.workflow_id == primary_workflow.workflow_id
    assert runtime_primary.latest_deployment.deploy_version == 2
    assert runtime_secondary.latest_deployment is not None
    assert runtime_secondary.latest_deployment.workflow_id == secondary_workflow.workflow_id
    assert runtime_secondary.latest_deployment.deploy_version == 1


def test_list_spec_deployments_filters_by_context_and_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context().model_copy(deep=True)
    context.spec_deployments = [
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-old",
            deployVersion=12,
            packageKey="guest-default-context__wf-trend-v12",
            versionLabel="v12",
            contextId=context.context_id,
            workflowId="wf-trend",
            workflowName="TrendTracker 2.1 Pro",
            schemaVersion="strategy-spec/v1",
            specHash="hash-v12",
            deployedAt="2026-06-10T01:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-new",
            deployVersion=13,
            packageKey="guest-default-context__wf-trend-v13",
            versionLabel="v13",
            contextId=context.context_id,
            workflowId="wf-trend",
            workflowName="TrendTracker 2.1 Pro",
            schemaVersion="strategy-spec/v1",
            specHash="hash-v13",
            deployedAt="2026-06-10T02:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
        StrategyStudioSpecDeploymentRecord(
            deploymentId="dep-other",
            deployVersion=1,
            packageKey="guest-default-context__wf-other",
            versionLabel="v1",
            contextId=context.context_id,
            workflowId="wf-other",
            workflowName="Other Workflow",
            schemaVersion="strategy-spec/v1",
            specHash="hash-other",
            deployedAt="2026-06-10T03:00:00+00:00",
            specDeployTopic="strategy.spec.deploy",
        ),
    ]
    store._contexts[context.context_id] = context

    response = service.list_spec_deployments(
        context_id=context.context_id,
        workflow_id="wf-trend",
    )

    assert [item.deployment_id for item in response.items] == ["dep-new", "dep-old"]
    assert {item.workflow_id for item in response.items} == {"wf-trend"}


@pytest.mark.asyncio
async def test_spec_deploy_keeps_only_explicit_workflow_bar_subscriptions(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-explicit-5m-only",
            "name": "Explicit 5m Only",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "5m",
                "duration": "30d",
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id

    response = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(context=context, workflowId=workflow.workflow_id)
    )

    subscriptions = response.normalized_spec.data_subscription_spec.subscriptions
    timeframes = sorted(
        {
            str(item.timeframe)
            for item in subscriptions
            if str(item.stream).strip().lower() == "bars"
        }
    )

    assert timeframes == ["5m"]


@pytest.mark.asyncio
async def test_spec_deploy_ignores_legacy_subscription_targets_when_explicit_nodes_exist(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-explicit-nodes-only",
            "name": "Explicit Nodes Only",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "1h",
                "duration": "30d",
                "subscriptionTargets": [
                    {
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    },
                    {
                        "symbol": "MNQ",
                        "stream": "ticker",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    },
                ],
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id

    response = await service.deploy_strategy_spec(
        StrategyStudioStrategySpecDeployRequest(context=context, workflowId=workflow.workflow_id)
    )

    subscriptions = response.normalized_spec.data_subscription_spec.subscriptions
    assert len(subscriptions) == 1
    assert subscriptions[0].stream == "bars"
    assert subscriptions[0].timeframe == "5m"


@pytest.mark.asyncio
async def test_prepare_context_refreshes_stale_subscription_spec_from_explicit_nodes(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context().model_copy(deep=True)
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-refresh-subscriptions",
            "name": "Refresh Subscriptions",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": "1h",
                "duration": "30d",
                "subscriptionTargets": [
                    {
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                        "metadata": {"source": "execution_profile"},
                    }
                ],
            },
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "historyLookback": "10d"},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
        }
    )
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id
    context.strategy_spec = StrategySpecDocument.model_validate(
        {
            "metadata": {
                "workflowId": workflow.workflow_id,
                "name": workflow.name,
            },
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": "bars:MNQ:1h",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                        "historyLookback": "30d",
                        "realtimeRequired": True,
                    }
                ]
            },
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "bars-source",
                        "type": "source.market_bars",
                        "title": "Market Bars",
                        "enabled": True,
                        "config": {"symbol": "MNQ", "timeframe": "5m", "historyLookback": "10d"},
                    }
                ],
                "edges": [],
                "outputNodeId": "bars-source",
            },
        }
    )

    prepared = service._prepare_context_for_strategy_spec(context=context, workflow_id=workflow.workflow_id)

    subscriptions = prepared.strategy_spec.data_subscription_spec.subscriptions
    assert len(subscriptions) == 1
    assert subscriptions[0].stream == "bars"
    assert subscriptions[0].timeframe == "5m"
    assert subscriptions[0].history_lookback == "10d"


@pytest.mark.asyncio
async def test_default_runtime_profile_accepts_legacy_trend_tracker_node(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = service.check_runtime_compatibility(
        StrategyStudioCompatibilityCheckRequest(
            context=store.get_context(),
            workflowId="trend-tracker-v1",
        )
    )

    assert response.compatible is True
    assert "strategy.trend_tracker" in response.runtime_profile.supported_node_types
    assert not any("Unsupported node types" in issue for issue in response.issues)


@pytest.mark.asyncio
async def test_default_runtime_profile_accepts_trend_guardrails_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = service.check_runtime_compatibility(
        StrategyStudioCompatibilityCheckRequest(
            context=store.get_context(),
            workflowId="wf-bdfcce0fb3",
        )
    )

    assert response.compatible is True
    assert "decision.signal_rule_engine" in response.runtime_profile.supported_node_types
    assert "risk.trend_guardrails" in response.runtime_profile.supported_node_types
    assert not any("Unsupported node types" in issue for issue in response.issues)


@pytest.mark.asyncio
async def test_delete_last_workflow_removes_it_from_context(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context()
    workflow_id = context.workflow_definitions[0].workflow_id

    deleted = await service.delete_workflow(workflow_id)

    assert deleted is True
    refreshed = store.get_context()
    assert refreshed.workflow_definitions == []
    assert refreshed.selected_workflow_id is None


@pytest.mark.asyncio
async def test_delete_workflow_runs_with_database_repository_does_not_rewrite_remaining_runs() -> None:
    class RecordingRunRepository(StrategyStudioWorkflowRunRepository):
        def __init__(self) -> None:
            self.deleted_workflow_ids: list[str] = []
            self.saved_run_ids: list[str] = []

        async def delete_workflow_runs(self, workflow_id: str) -> None:
            self.deleted_workflow_ids.append(workflow_id)

        async def save_run(self, run: StrategyStudioWorkflowRunState) -> str:
            self.saved_run_ids.append(run.run_id)
            return datetime.now(UTC).isoformat()

    repository = RecordingRunRepository()
    store = StrategyStudioWorkflowRunStore(repository=repository)
    store._runs = {
        "run_delete": StrategyStudioWorkflowRunState(
            runId="run_delete",
            workflowId="wf_delete",
            status="completed",
            startedAt=datetime.now(UTC).isoformat(),
        ),
        "run_keep": StrategyStudioWorkflowRunState(
            runId="run_keep",
            workflowId="wf_keep",
            status="completed",
            startedAt=datetime.now(UTC).isoformat(),
        ),
    }

    await store.delete_workflow_runs("wf_delete")

    assert repository.deleted_workflow_ids == ["wf_delete"]
    assert repository.saved_run_ids == []
    assert list(store.list_runs()) == ["run_keep"]


@pytest.mark.asyncio
async def test_delete_missing_workflow_does_not_touch_run_store(tmp_path) -> None:
    class RecordingRunStore(StrategyStudioWorkflowRunStore):
        def __init__(self) -> None:
            super().__init__()
            self.deleted_workflow_ids: list[str] = []

        async def delete_workflow_runs(self, workflow_id: str) -> None:
            self.deleted_workflow_ids.append(workflow_id)

    run_store = RecordingRunStore()
    service = StrategyStudioService(
        run_store=run_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    deleted = await service.delete_workflow("wf_missing")

    assert deleted is False
    assert run_store.deleted_workflow_ids == []


@pytest.mark.asyncio
async def test_workflow_store_does_not_create_file_before_first_write(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )

    await workflow_store.initialize()

    assert not (tmp_path / "workflows.json").exists()


@pytest.mark.asyncio
async def test_run_trend_tracker_workflow_with_inline_bars(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    context = store.get_context()
    workflow = context.workflow_definitions[0].model_copy(deep=True)
    for node in workflow.nodes:
        if node.node_id == "trend-tracker":
            node.config.update(
                {
                    "useAdxFilter": False,
                    "autoSlopeThresh": False,
                    "capFloor": 1.0,
                }
            )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            context=context,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert len(response.run.node_runs) == 3
    bars_output = next(node.output for node in response.run.node_runs if node.node_id == "bars-source")
    assert bars_output["type"] == "market_bars"
    assert isinstance(bars_output["data"]["bars"], list)
    assert response.run.output is not None
    assert response.run.output["status"] == "ready"
    assert response.run.output["latestSignal"]["action"] == "BUY"
    trend_output = next(node.output for node in response.run.node_runs if node.node_id == "trend-tracker")
    assert trend_output["summary"]["trades"] == 0
    assert trend_output["summary"]["position"] == "flat"
    assert trend_output["summary"]["entryPrice"] is None

    persisted = service.get_workflow_run(response.run.run_id)
    assert persisted.run_id == response.run.run_id
    node_runs = service.list_workflow_run_nodes(response.run.run_id)
    assert len(node_runs.items) == 3
    trend_tracker_node = service.get_workflow_run_node(response.run.run_id, "trend-tracker")
    assert trend_tracker_node.node_id == "trend-tracker"
    bars_preview = service.get_artifact_preview(f"{response.run.run_id}:bars-source:output")
    assert bars_preview.type == "bars"
    assert bars_preview.preview["type"] == "bars_preview"
    bars_page = service.get_artifact_page(f"{response.run.run_id}:bars-source:output", page=1, page_size=25)
    assert bars_page.total >= 25
    assert len(bars_page.rows) == 25
    signals_chart = service.get_artifact_chart(f"{response.run.run_id}:trade-plan:output")
    assert signals_chart.chart["chartType"] == "candles_with_markers"
    events = service.list_workflow_run_events(response.run.run_id)
    assert events["items"]

    second_response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            context=context,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )
    second_node = service.get_workflow_run_node(second_response.run.run_id, "trend-tracker")
    assert second_node.metrics["cacheEnabled"] is True
    assert second_node.metrics["cacheHit"] is True

    debug_run = await service.debug_run_node(
        "signal.trade_plan",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "strategy": {
                    "latestSignal": {"symbol": "MNQ", "action": "BUY", "price": 123.0, "timestamp": "2026-01-01T00:00:00Z"},
                    "summary": {"signals": 1},
                    "signals": [],
                }
            },
        ),
    )
    assert debug_run.status == "completed"
    assert debug_run.output["status"] == "ready"

    async_response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            context=context,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
            asyncMode=True,
        )
    )
    assert async_response.run.status == "queued"
    for _ in range(40):
        refreshed_async_run = service.get_workflow_run(async_response.run.run_id)
        if refreshed_async_run.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("async workflow run did not finish in time")
    assert refreshed_async_run.status == "completed"


@pytest.mark.asyncio
async def test_debug_run_trend_guardrails_returns_degraded_decision(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "risk.trend_guardrails",
        StrategyStudioNodeDebugRunRequest(
            config={
                "allowThreshold": 0.8,
                "degradeThreshold": 0.55,
                "maxDistanceToVwapAtr": 1.2,
                "degradePositionMultiplier": 0.5,
            },
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "symbol": "MNQ",
                        "action": "BUY",
                        "quantity": 2.0,
                        "timestamp": "2026-03-11T14:42:00+00:00",
                    },
                },
                "features": {
                    "data": {
                        "latest": {
                            "close": 103.4,
                            "vwap": 100.0,
                            "atr": 2.0,
                            "adx": 24.0,
                            "hma": 102.9,
                        }
                    }
                },
                "trendFeatures": {
                    "data": {
                        "latest": {
                            "close": 204.0,
                            "hma": 200.0,
                        }
                    }
                },
                "execution": {
                    "data": {
                        "spreadTicks": 1.0,
                        "estimatedSlippageTicks": 1.2,
                        "liquidityScore": 0.7,
                    }
                },
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["preEntryRisk"]["decision"] == "degrade"
    assert debug_run.output["data"]["executionTarget"] == "limit"
    assert debug_run.output["data"]["effectiveQuantity"] == 1.0


@pytest.mark.asyncio
async def test_trend_guardrails_block_preserves_original_entry_action() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="trend_guardrails",
        type="risk.trend_guardrails",
        title="Trend Guardrails",
        config={"requireMtfAlignment": True},
    )

    output = await engine._execute_trend_guardrails(  # noqa: SLF001
        node,
        {
            "decision": {
                "type": "decision_result",
                "data": {
                    "symbol": "MNQ",
                    "action": "SELL",
                    "side": "SELL",
                    "quantity": 1.0,
                    "timestamp": "2026-06-15T10:00:00+00:00",
                },
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "SELL",
                        "timestamp": "2026-06-15T10:00:00+00:00",
                        "entryPrice": 30547.0,
                    }
                ],
            },
            "features": {"data": {"latest": {"close": 30547.0, "hma": 30647.0, "adx": 28.94}}},
            "trendFeatures": {"data": {"latest": {"close": 30680.0, "hma": 30600.0}}},
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-test", name="Guardrail Test"),
            inputs={},
            variables={},
        ),
    )

    data = output["data"]
    assert data["action"] == "HOLD"
    assert data["blockedAction"] == "SELL"
    assert data["blockedSide"] == "SELL"
    assert data["preEntryRisk"]["decision"] == "block"
    assert data["preEntryRisk"]["direction"] == "short"
    assert output["signals"][0]["action"] == "SELL"

    batch = await engine._execute_trade_signal_batch(  # noqa: SLF001
        StrategyStudioWorkflowNode(
            nodeId="signal_batch",
            type="execution.trade_signal_batch",
            title="Trade Signal Batch",
            config={},
        ),
        {"decision": output},
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-test", name="Guardrail Test"),
            inputs={},
            variables={"runtimeMode": "backtest"},
        ),
    )
    assert batch["data"]["signals"][0]["action"] == "SELL"


@pytest.mark.asyncio
async def test_trend_guardrails_evaluates_all_duplicate_trend_feature_edges(tmp_path) -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-mtf-guardrail",
        name="MTF Guardrail",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="primary_bars",
                type="source.market_bars",
                title="Primary Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 100, "bars": _build_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="primary_features",
                type="feature.indicator_pack",
                title="Primary Features",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config={"strategyType": "stock_swing_trend_breakout_research"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_1h",
                type="source.market_bars",
                title="1h Bars",
                config={"symbol": "MNQ", "timeframe": "1h", "lookbackBars": 100, "bars": _build_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend_1h",
                type="feature.indicator_pack",
                title="1h Trend",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="bars_1d",
                type="source.market_bars",
                title="1d Bars",
                config={"symbol": "MNQ", "timeframe": "1d", "lookbackBars": 100, "bars": _build_downtrend_bars(120)},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend_1d",
                type="feature.indicator_pack",
                title="1d Trend",
                config={"hmaLen": 21, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.trend_guardrails",
                title="Trend Guardrails",
                config={"requireMtfAlignment": True, "blockOnMtfMisalignment": True, "minAdx": 20},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="primary_bars", toNodeId="primary_features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="primary_features", toNodeId="decision", toInputKey="features"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="guardrails", toInputKey="decision"),
            StrategyStudioWorkflowEdge(fromNodeId="primary_features", toNodeId="guardrails", toInputKey="features"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_1h", toNodeId="trend_1h", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="trend_1h", toNodeId="guardrails", toInputKey="trendFeatures"),
            StrategyStudioWorkflowEdge(fromNodeId="bars_1d", toNodeId="trend_1d", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="trend_1d", toNodeId="guardrails", toInputKey="trendFeatures"),
        ],
        outputNodeId="guardrails",
    )

    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    bindings = service.resolve_workflow_bindings("wf-mtf-guardrail", inline_workflow=workflow)
    guardrail_bindings = next(item for item in bindings.items if item["nodeId"] == "guardrails")
    trend_features_binding = next(item for item in guardrail_bindings["inputs"] if item["inputKey"] == "trendFeatures")
    assert trend_features_binding["sourceType"] == "edges"
    assert trend_features_binding["sourceValue"] == ["trend_1h.$", "trend_1d.$"]
    assert trend_features_binding["edgeCount"] == 2

    response = await engine.run(workflow)
    guardrail_run = next(item for item in response.node_runs if item.node_id == "guardrails")

    assert response.output["data"]["action"] == "HOLD"
    assert response.output["data"]["blockedAction"] == "BUY"
    assert response.output["data"]["preEntryRisk"]["decision"] == "block"
    assert response.output["data"]["preEntryRisk"]["diagnostics"]["higherTimeframeBiases"] == ["long", "short"]


@pytest.mark.asyncio
async def test_mnq_trend_tracker_uses_trendtracker_state_machine_not_generic_rule() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={"strategyType": "mnq_trend_tracker_pro", "minStarRating": 4},
    )

    output = await engine._execute_signal_rule_engine(  # noqa: SLF001
        node,
        {
            "features": {
                "data": {
                    "latest": {
                        "symbol": "MNQ",
                        "close": 105.0,
                        "hma": 100.0,
                        "rsi": 60.0,
                        "adx": 30.0,
                    },
                    "bars": _build_bars(20),
                }
            }
        },
        WorkflowExecutionContext(
            workflow=StrategyStudioWorkflowDefinition(workflowId="wf-test", name="MNQ TrendTracker"),
            inputs={},
            variables={},
        ),
    )

    assert output["type"] == "decision_result"
    assert output["data"]["action"] == "HOLD"
    assert output["meta"]["engine"] == "workflow_engine_trendtracker"


@pytest.mark.asyncio
async def test_signal_rule_engine_uses_bar_timestamp_in_decision_output(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "close_above_hma",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "gt",
                        "right": {"type": "feature", "ref": "hma"},
                    }
                ],
                "exitRules": [],
            },
            resolvedInputs={
                "features": {
                    "data": {
                        "latest": {
                            "symbol": "SPY",
                            "close": 105.0,
                            "hma": 100.0,
                            "rsi": 60.0,
                            "adx": 20.0,
                            "timestamp": "2026-03-11T14:40:00+00:00",
                        },
                        "bars": [
                            {
                                "symbol": "SPY",
                                "open": 104.0,
                                "high": 106.0,
                                "low": 103.0,
                                "close": 105.0,
                                "timestamp": "2026-03-11T14:40:00+00:00",
                            }
                        ],
                        "featureRows": [
                            {
                                "symbol": "SPY",
                                "close": 105.0,
                                "hma": 100.0,
                                "rsi": 60.0,
                                "adx": 20.0,
                                "timestamp": "2026-03-11T14:40:00+00:00",
                            }
                        ],
                    },
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["timestamp"] == "2026-03-11T14:40:00+00:00"


@pytest.mark.asyncio
async def test_signal_rule_engine_hold_exposes_rule_trace(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "close_above_hma",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "gt",
                        "right": {"type": "feature", "ref": "hma"},
                    }
                ],
                "exitRules": [],
            },
            resolvedInputs={
                "features": {
                    "data": {
                        "latest": {
                            "symbol": "SPY",
                            "close": 99.0,
                            "hma": 100.0,
                            "rsi": 49.0,
                            "adx": 12.0,
                            "timestamp": "2026-03-11T14:40:00+00:00",
                        },
                        "bars": [
                            {
                                "symbol": "SPY",
                                "open": 100.0,
                                "high": 101.0,
                                "low": 98.0,
                                "close": 99.0,
                                "timestamp": "2026-03-11T14:40:00+00:00",
                            }
                        ],
                        "featureRows": [
                            {
                                "symbol": "SPY",
                                "close": 99.0,
                                "hma": 100.0,
                                "rsi": 49.0,
                                "adx": 12.0,
                                "timestamp": "2026-03-11T14:40:00+00:00",
                            }
                        ],
                    },
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["data"]["action"] == "HOLD"
    assert debug_run.output["data"]["reason"] == "signal_rule_engine_no_signal"
    assert debug_run.output["trace"]["dslVersion"] == "signal_rule_engine.dsl.v1"
    assert debug_run.output["trace"]["ruleResults"]["close_above_hma"]["fails"] == 1


@pytest.mark.asyncio
async def test_trade_signal_batch_carries_hold_rule_trace_in_summary(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    rule_trace = {
        "rule": "trendtracker_2_pro",
        "reasons": ["stars_below_minimum"],
        "latest": {"longStars": 2, "shortStars": 1, "minStars": 4},
    }

    debug_run = await service.debug_run_node(
        "execution.trade_signal_batch",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "symbol": "MNQ",
                        "action": "HOLD",
                        "confidence": 0.32,
                        "price": 19000.0,
                        "entryPrice": 19000.0,
                        "timestamp": "2026-03-11T14:40:00+00:00",
                        "reason": "trendtracker_spacing_or_threshold_blocked",
                    },
                    "trace": rule_trace,
                    "meta": {"engine": "rules"},
                }
            },
        ),
    )

    assert debug_run.status == "completed"
    assert debug_run.output["summary"]["signals"] == 0
    assert debug_run.output["summary"]["reason"] == "trendtracker_spacing_or_threshold_blocked"
    assert debug_run.output["summary"]["ruleTrace"] == rule_trace
    assert debug_run.output["trace"] == rule_trace


@pytest.mark.asyncio
async def test_trade_signal_batch_preserves_decision_signal_rows(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    debug_run = await service.debug_run_node(
        "execution.trade_signal_batch",
        StrategyStudioNodeDebugRunRequest(
            config={},
            resolvedInputs={
                "decision": {
                    "type": "decision_result",
                    "data": {
                        "action": "BUY",
                        "signals": [
                            {
                                "timestamp": "2026-03-11T14:40:00+00:00",
                                "symbol": "MNQ",
                                "side": "BUY",
                                "price": 19000.0,
                                "reason": "coded_signal_long",
                            },
                            {
                                "timestamp": "2026-03-11T15:10:00+00:00",
                                "symbol": "MNQ",
                                "side": "SELL",
                                "price": 19025.0,
                                "reason": "coded_signal_short",
                            },
                        ],
                    },
                }
            },
        ),
    )

    signals = debug_run.output["data"]["signals"]
    assert debug_run.status == "completed"
    assert len(signals) == 2
    assert signals[0]["action"] == "BUY"
    assert signals[0]["entryPrice"] == 19000.0
    assert signals[1]["action"] == "SELL"
    assert debug_run.output["data"]["latestSignal"]["reason"] == "coded_signal_short"


@pytest.mark.asyncio
async def test_workflow_first_crud_uses_workflow_endpoints(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    catalog = service.list_workflows()
    assert catalog.items

    created = await service.create_workflow(name="Momentum Flow")
    assert created.workflow.name == "Momentum Flow"
    assert created.workflow.workflow_id.startswith("wf-")
    catalog_after_create = service.list_workflows()
    catalog_ids_after_create = {item.workflow_id for item in catalog_after_create.items}
    assert "trend-tracker-v1" in catalog_ids_after_create
    assert created.workflow.workflow_id in catalog_ids_after_create

    loaded = service.get_workflow(created.workflow.workflow_id)
    assert loaded.workflow.workflow_id == created.workflow.workflow_id
    assert loaded.binding.strategy_id is None

    updated_workflow = loaded.workflow.model_copy(deep=True)
    updated_workflow.description = "Workflow-first phase 1"
    updated = await service.save_workflow(updated_workflow)
    assert updated.workflow.description == "Workflow-first phase 1"

    cloned = await service.create_workflow(
        name="Momentum Flow Copy",
        clone_from_workflow_id=updated.workflow.workflow_id,
    )
    assert cloned.workflow.name == "Momentum Flow Copy"
    assert cloned.workflow.workflow_id != updated.workflow.workflow_id
    assert cloned.workflow.nodes == updated.workflow.nodes

    deleted = await service.delete_workflow(created.workflow.workflow_id)
    assert deleted is True
    with pytest.raises(KeyError):
        service.get_workflow(created.workflow.workflow_id)


@pytest.mark.asyncio
async def test_versioned_strategy_spec_export_uses_workflow_id_without_context(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    await workflow_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    created = await service.create_workflow(name="Versioned Export")
    updated_workflow = created.workflow.model_copy(deep=True)
    updated_workflow.name = "Versioned Export v2"
    updated = await service.save_workflow(updated_workflow)

    spec = await service.get_strategy_spec_document_for_version(
        workflow_id=updated.workflow.workflow_id,
        version=1,
    )

    assert spec.metadata.workflow_id == updated.workflow.workflow_id
    assert spec.metadata.name == "Versioned Export v2"


@pytest.mark.asyncio
async def test_create_workflow_does_not_inherit_invalid_runtime_specs_from_template(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    await workflow_store.initialize()
    invalid_template = StrategyStudioWorkflowDefinition(
        workflowId="wf-invalid-template",
        name="Invalid Template",
        runtimeSpecs=StrategyStudioRuntimeSpecs(
            riskSpec={
                "schemaVersion": "risk.v2",
                "enabled": True,
                "mode": "research",
                "strategyRisk": {"declaredFromIntent": {"session": {"start": "09:29", "end": "11:00"}}},
                "guards": [{"guardId": "closed_bar_only"}],
            }
        ),
    )
    await workflow_store.save_workflow(invalid_template)
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    created = await service.create_workflow(name="Clean Manual Workflow")

    assert created.workflow.name == "Clean Manual Workflow"
    assert created.workflow.runtime_specs.risk_spec == {}
    assert created.workflow.runtime_specs.ee_spec == {}
    assert created.workflow.runtime_specs.order_spec == {}
    assert await service.delete_workflow(created.workflow.workflow_id) is True


@pytest.mark.asyncio
async def test_create_workflow_from_empty_source_creates_blank_workflow(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    await workflow_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    created = await service.create_workflow_from_source(
        source_text="   ",
        name="Blank Workflow",
        change_note="Create empty workflow",
    )

    assert created.workflow.name == "Blank Workflow"
    assert created.workflow.workflow_id.startswith("wf-")
    assert created.workflow.nodes == []
    assert created.workflow.edges == []
    assert created.workflow.output_node_id is None


@pytest.mark.asyncio
async def test_save_workflow_source_accepts_patch_payload(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    await workflow_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    created = await service.create_workflow(name="Patch Target")

    response = await service.save_workflow_source(
        created.workflow.workflow_id,
        source_text=json.dumps(
            {
                "patch": {
                    "nodes": [
                        {
                            "nodeId": "bars",
                            "type": "source.market_bars",
                            "title": "Bars",
                            "enabled": True,
                            "config": {"symbol": "MNQ", "timeframe": "5m"},
                        }
                    ],
                    "edges": [],
                    "outputNodeId": "bars",
                    "outputContract": {"type": "market_bars", "publishable": False},
                }
            }
        ),
        change_note="Patch workflow source",
    )

    assert response.normalized_workflow.workflow_id == created.workflow.workflow_id
    assert response.normalized_workflow.nodes[0].node_id == "bars"
    assert response.normalized_workflow.output_node_id == "bars"

    merged = await service.save_workflow_source(
        created.workflow.workflow_id,
        source_text=json.dumps({"patch": {"nodes": [{"nodeId": "bars", "config": {"lookbackBars": 240}}]}}),
        change_note="Merge node config patch",
    )

    assert len(merged.normalized_workflow.nodes) == 1
    assert merged.normalized_workflow.nodes[0].type == "source.market_bars"
    assert merged.normalized_workflow.nodes[0].config == {
        "symbol": "MNQ",
        "timeframe": "5m",
        "lookbackBars": 240,
    }



@pytest.mark.asyncio
async def test_build_strategy_draft_prefers_selected_workflow_symbol(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    context = store.get_context()
    context.watchlist_symbols = ["NQ", "ES"]
    workflow = context.workflow_definitions[0].model_copy(deep=True)
    workflow.execution_profile.symbol = "MES"
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id
    await store.save_context(context)

    draft = service.build_strategy_draft()

    assert draft.strategy_payload["symbol"] == "MES"
    assert draft.strategy_payload["templateId"] == "stage_graph_spec"
    assert draft.strategy_payload["strategyType"] == "stage_graph_spec"
    assert draft.strategy_payload["strategy_type"] == "stage_graph_spec"
    params = {
        item["name"]: item["value"]
        for item in draft.strategy_payload["parameters"]
    }
    assert params["workflow_id"] == workflow.workflow_id
    assert params["strategy_spec"]["stageGraphSpec"]["nodes"]


@pytest.mark.asyncio
async def test_update_workflow_binding_requires_workflow_symbol(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    context = store.get_context()
    workflow = context.workflow_definitions[0].model_copy(deep=True)
    workflow.execution_profile.symbol = None
    workflow.execution_profile.subscription_targets = []
    context.workflow_definitions = [workflow]
    context.selected_workflow_id = workflow.workflow_id
    await store.save_context(context)

    with pytest.raises(ValueError, match="workflow symbol is not configured"):
        await service.update_workflow_binding(
            workflow.workflow_id,
            StrategyStudioBinding(strategyId="strategy-1", strategyName="Strategy 1", online=False),
        )


@pytest.mark.asyncio
async def test_update_workflow_binding_migrates_legacy_strategy_template(tmp_path) -> None:
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
    )
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    service = StrategyStudioService(
        workflow_store=workflow_store,
        binding_store=binding_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    workflow = store.get_context().workflow_definitions[0]

    response = await service.update_workflow_binding(
        workflow.workflow_id,
        StrategyStudioBinding(
            strategyId="strategy-1",
            strategyName="Strategy 1",
            templateId="strategy_studio_signal",
            online=False,
        ),
    )

    assert response.binding.template_id == "stage_graph_spec"
    assert binding_store.get_binding(workflow.workflow_id).template_id == "stage_graph_spec"


@pytest.mark.asyncio
async def test_subflow_node_executes_child_workflow_and_persists_child_run(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    child = service.get_workflow("trend-tracker-v1").workflow.model_copy(deep=True)
    for node in child.nodes:
        if node.node_id == "trend-tracker":
            node.config.update(
                {
                    "useAdxFilter": False,
                    "autoSlopeThresh": False,
                    "capFloor": 1.0,
                }
            )
    await service.save_workflow(child)

    created = await service.create_workflow(name="Parent Subflow Flow")
    parent = StrategyStudioWorkflowDefinition(
        workflowId=created.workflow.workflow_id,
        name="Parent Subflow Flow",
        category="signal",
        description="Parent workflow that delegates to Trend Tracker.",
        executionProfile=StrategyStudioWorkflowExecutionProfile(
            mode="research",
            symbol="MNQ",
            timeframe="5m",
            duration="10d",
            timezone="America/New_York",
        ),
        outputContract=StrategyStudioWorkflowOutputContract(type="trade_signal_batch", publishable=True),
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars-source",
                type="input.market_bars",
                title="Market Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(
                nodeId="trend-subflow",
                type="workflow.subflow",
                title="TrendTracker Subflow",
                config={
                    "workflowId": "trend-tracker-v1",
                    "inputMapping": {"bars": "$.bars"},
                    "outputPath": "$",
                },
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="bars-source",
                toNodeId="trend-subflow",
                toInputKey="bars",
                fromPath="$.bars",
            )
        ],
        outputNodeId="trend-subflow",
    )
    await service.save_workflow(parent)

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflowId=parent.workflow_id,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output is not None
    assert response.run.output["subflowWorkflowId"] == "trend-tracker-v1"
    assert response.run.output["result"]["status"] == "ready"
    child_run_id = response.run.output["subflowRunId"]
    child_run = service.get_workflow_run(child_run_id)
    assert child_run.workflow_id == "trend-tracker-v1"
    assert child_run.status == "completed"


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_signal_pipeline(tmp_path) -> None:
    workflow_store = StrategyStudioWorkflowDefinitionStore(
        tmp_path / "workflows.json",
    )
    binding_store = StrategyStudioBindingStore(
        tmp_path / "bindings.json",
    )
    run_store = StrategyStudioWorkflowRunStore(
        tmp_path / "runs.json",
    )
    await workflow_store.initialize()
    await binding_store.initialize(workflow_store)
    await run_store.initialize()
    service = StrategyStudioService(
        workflow_store=workflow_store,
        binding_store=binding_store,
        run_store=run_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    created = await service.create_workflow(name="Phase2 Signal Pipeline")
    workflow = StrategyStudioWorkflowDefinition(
        workflowId=created.workflow.workflow_id,
        name="Phase2 Signal Pipeline",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.signal_rule_engine",
                title="Decision",
                config=_minimal_signal_rule_dsl_config(direction="long_only"),
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="decision", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="decision", toNodeId="signals", toInputKey="decision", fromPath="$"),
        ],
        outputNodeId="signals",
    )
    await service.save_workflow(workflow)

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflowId=workflow.workflow_id,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "trade_signal_batch"
    assert len(response.run.node_runs) == 4


def test_coded_signal_validation_enforces_entrypoint_contract() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-bad-coded-entry",
        name="Bad Coded Entry",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "entryFunction": "generate",
                    "sourceCode": "def generate(inputs):\n    return {'signals': []}\n",
                },
            )
        ],
        outputNodeId="decision",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(
        item.severity == "error"
        and item.path == "nodes[0].config.sourceCode"
        and "inputs, config, helpers" in item.message
        for item in issues
    )


def test_coded_signal_validation_rejects_disallowed_imports() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-bad-coded-import",
        name="Bad Coded Import",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "entryFunction": "generate_signal",
                    "sourceCode": (
                        "import os\n\n"
                        "def generate_signal(inputs, config, helpers):\n"
                        "    return {'action': 'HOLD'}\n"
                    ),
                },
            )
        ],
        outputNodeId="decision",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert any(
        item.severity == "error"
        and item.path == "nodes[0].config.sourceCode"
        and "module `os` is not allowed" in item.message
        for item in issues
    )


def test_coded_signal_validation_accepts_generate_signal_contract() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-good-coded-entry",
        name="Good Coded Entry",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "entryFunction": "generate_signal",
                    "sourceCode": (
                        "from datetime import datetime\n\n"
                        "def generate_signal(inputs, config, helpers):\n"
                        "    return {'action': 'HOLD', 'timestamp': datetime.utcnow().isoformat()}\n"
                    ),
                },
            )
        ],
        outputNodeId="decision",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    assert not [
        item
        for item in issues
        if item.severity == "error" and item.path == "nodes[0].config.sourceCode"
    ]


def test_coded_signal_validation_rejects_when_execution_mode_disabled() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-coded-disabled",
        name="Coded Disabled",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "entryFunction": "generate_signal",
                    "sourceCode": (
                        "def generate_signal(inputs, config, helpers):\n"
                        "    return {'action': 'HOLD'}\n"
                    ),
                },
            )
        ],
        outputNodeId="decision",
    )

    issues = StrategyStudioWorkflowEngine(coded_signal_execution_mode="disabled").validate(workflow)

    assert any(
        item.severity == "error"
        and item.path == "nodes[0].config.sourceCode"
        and "isolated coded signal runner" in item.message
        for item in issues
    )


@pytest.mark.asyncio
async def test_coded_signal_run_rejects_when_execution_mode_disabled() -> None:
    engine = StrategyStudioWorkflowEngine(coded_signal_execution_mode="disabled")
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.coded_signal",
        title="Decision",
        config={
            "entryFunction": "generate_signal",
            "sourceCode": (
                "def generate_signal(inputs, config, helpers):\n"
                "    return {'action': 'HOLD'}\n"
            ),
        },
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-coded-disabled-run",
        name="Coded Disabled Run",
        nodes=[node],
        outputNodeId="decision",
    )

    with pytest.raises(RuntimeError, match="isolated coded signal runner"):
        await engine._execute_coded_signal(node, {}, WorkflowExecutionContext(workflow, {}, {}))  # noqa: SLF001


def test_coded_signal_import_accepts_default_fromlist_none() -> None:
    module = _coded_signal_import("math", {}, {}, None, 0)

    assert module.sqrt(9) == 3


def test_coded_signal_import_supports_import_statement_in_exec_scope() -> None:
    safe_globals = {"__builtins__": {"__import__": _coded_signal_import}}
    local_scope: dict[str, object] = {}

    exec("def run():\n    import math\n    return math.sqrt(16)\n", safe_globals, local_scope)

    assert local_scope["run"]() == 4


@pytest.mark.asyncio
async def test_trade_signal_batch_preserves_option_contract(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-option-contract",
        name="Option Contract Signal",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "SPY",
        "confidence": 0.75,
        "contract": {
            "symbol": "SPY",
            "lastTradeDateOrContractMonth": "20260424",
            "strike": 520,
            "right": "CALL",
            "localSymbol": "SPY   260424C00520000",
        },
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$",
            ),
        ],
        outputNodeId="signals",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(workflow=workflow)
    )

    signals = response.run.output["data"]["signals"]
    assert response.run.status == "completed"
    assert signals[0]["contract"]["lastTradeDateOrContractMonth"] == "20260424"
    assert signals[0]["contract"]["localSymbol"] == "SPY   260424C00520000"
    assert response.run.output["data"]["latestSignal"]["action"] == "BUY"


@pytest.mark.asyncio
async def test_coded_signal_allows_time_module_imports(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-coded-imports",
        name="Coded Imports",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
from datetime import datetime
from zoneinfo import ZoneInfo


def generate_signal(inputs, config, helpers):
    rows = [{"value": 1}, {"value": 2}]
    assert any(getattr(item, "missing", None) is None for item in rows)
    assert list(zip([1], [2])) == [(1, 2)]
    try:
        raise Exception("probe")
    except Exception:
        pass
    ts = datetime.fromisoformat("2026-06-22T09:31:00+00:00").astimezone(ZoneInfo("America/New_York"))
    return {
        "action": "BUY",
        "symbol": "MNQ",
        "confidence": 0.72,
        "timestamp": ts.isoformat(),
        "reason": "coded_imports",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$",
            ),
        ],
        outputNodeId="signals",
    )

    response = await service.run_workflow(StrategyStudioWorkflowRunRequest(workflow=workflow))

    assert response.run.status == "completed"
    latest = response.run.output["data"]["latestSignal"]
    assert latest["action"] == "BUY"
    assert latest["timestamp"] == "2026-06-22T05:31:00-04:00"


@pytest.mark.asyncio
async def test_coded_signal_debug_error_includes_traceback_and_source_line() -> None:
    engine = StrategyStudioWorkflowEngine()
    result = await engine.debug_node(
        node_type="decision.coded_signal",
        config={
            "entryFunction": "generate_signal",
            "sourceCode": (
                "def generate_signal(inputs, config, helpers):\n"
                "    bars = inputs.get('bars')\n"
                "    for bar in bars:\n"
                "        pass\n"
                "    return {'action': 'HOLD', 'reason': 'no_signal'}\n"
            ),
        },
        resolved_inputs={"bars": None},
    )

    assert result.status == "failed"
    assert result.error is not None
    assert "Coded Signal 运行失败" in result.error
    assert "line 3, in generate_signal: for bar in bars:" in result.error
    assert "traceback:" in result.error


@pytest.mark.asyncio
async def test_coded_signal_rejects_non_whitelisted_imports() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.coded_signal",
        title="Decision",
        config={
            "sourceCode": """
import os


def generate_signal(inputs, config, helpers):
    return {"action": "HOLD"}
""",
        },
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-coded-import-deny",
        name="Coded Import Deny",
        nodes=[node],
        outputNodeId="decision",
    )

    with pytest.raises(RuntimeError, match="module `os` is not allowed"):
        await engine._execute_coded_signal(node, {}, WorkflowExecutionContext(workflow, {}, {}))  # noqa: SLF001


@pytest.mark.asyncio
async def test_signal_guardrails_accepts_unwrapped_data_inputs(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-unwrapped-guardrails",
        name="Unwrapped Guardrails",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "SPY",
        "confidence": 0.82,
        "price": 505.5,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="market",
                type="source.market_quote",
                title="Market",
                config={"symbol": "SPY"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="account",
                type="source.account_positions",
                title="Account",
                config={"symbol": "SPY"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.signal_guardrails",
                title="Guardrails",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="guardrails",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="market",
                toNodeId="guardrails",
                toInputKey="market",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="account",
                toNodeId="guardrails",
                toInputKey="account",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="guardrails",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$.data",
            ),
        ],
        outputNodeId="signals",
    )

    run = await StrategyStudioWorkflowEngine().run(workflow)

    assert run.status == "completed"
    assert run.output["type"] == "trade_signal_batch"
    signal = run.output["data"]["signals"][0]
    assert signal["symbol"] == "SPY"
    assert signal["action"] == "BUY"
    assert signal["entryPrice"] == 505.5


@pytest.mark.asyncio
async def test_signal_guardrails_counts_only_active_positions(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-active-position-guardrails",
        name="Active Position Guardrails",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "MNQ",
        "confidence": 0.82,
        "price": 30750.0,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="account",
                type="source.account_positions",
                title="Account",
                config={"symbol": "MNQ"},
            ),
            StrategyStudioWorkflowNode(
                nodeId="guardrails",
                type="risk.signal_guardrails",
                title="Guardrails",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="signals",
                type="execution.trade_signal_batch",
                title="Signals",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="guardrails",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="account",
                toNodeId="guardrails",
                toInputKey="account",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="guardrails",
                toNodeId="signals",
                toInputKey="decision",
                fromPath="$.data",
            ),
        ],
        outputNodeId="signals",
    )

    flat_response = await StrategyStudioWorkflowEngine().run(
        workflow,
        inputs={
            "positions": [
                {"symbol": "MES", "position": 0.0},
                {"symbol": "MNQ", "position": 0.0},
            ]
        },
    )

    assert flat_response.output["data"]["latestSignal"]["action"] == "BUY"
    guardrail_run = next(item for item in flat_response.node_runs if item.node_id == "guardrails")
    assert guardrail_run.output["stats"]["rawPositions"] == 2
    assert guardrail_run.output["stats"]["activePositions"] == 0

    active_response = await StrategyStudioWorkflowEngine().run(
        workflow,
        inputs={
            "positions": [
                {"symbol": "SPY", "position": 50.0},
                {"symbol": "MNQ", "position": 0.0},
            ]
        },
    )

    assert active_response.output["data"]["latestSignal"]["action"] == "BUY"
    guardrail_run = next(item for item in active_response.node_runs if item.node_id == "guardrails")
    assert guardrail_run.output["stats"]["activePositions"] == 1


@pytest.mark.asyncio
async def test_trade_plan_accepts_unwrapped_trade_signal_batch_data(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-trade-plan-unwrapped-batch",
        name="Trade Plan Unwrapped Batch",
        category="signal",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="decision",
                type="decision.coded_signal",
                title="Decision",
                config={
                    "sourceCode": """
def generate_signal(inputs, config, helpers):
    return {
        "action": "BUY",
        "symbol": "MNQ",
        "confidence": 0.8,
        "price": 20123.5,
        "reason": "coded_signal",
    }
""",
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="batch",
                type="execution.trade_signal_batch",
                title="Batch",
                config={},
            ),
            StrategyStudioWorkflowNode(
                nodeId="plan",
                type="signal.trade_plan",
                title="Plan",
                config={},
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="decision",
                toNodeId="batch",
                toInputKey="decision",
                fromPath="$.data",
            ),
            StrategyStudioWorkflowEdge(
                fromNodeId="batch",
                toNodeId="plan",
                toInputKey="strategy",
                fromPath="$.data",
            ),
        ],
        outputNodeId="plan",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(workflow=workflow)
    )

    assert response.run.status == "completed"
    assert response.run.output["status"] == "ready"
    assert response.run.output["latestSignal"]["symbol"] == "MNQ"
    assert response.run.output["latestSignal"]["action"] == "BUY"


@pytest.mark.asyncio
async def test_trade_plan_uses_latest_historical_signal_in_backtest_mode() -> None:
    engine = StrategyStudioWorkflowEngine(market_data_client=None)
    node = StrategyStudioWorkflowNode(
        nodeId="plan",
        type="signal.trade_plan",
        title="Plan",
        config={},
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-backtest-trade-plan",
        name="Backtest Trade Plan",
        category="signal",
        nodes=[node],
        edges=[],
        outputNodeId="plan",
    )
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={"runtimeMode": "backtest"},
    )

    output = await engine._execute_trade_plan(
        node,
        {
            "strategy": {
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "BUY",
                        "price": 20123.5,
                        "timestamp": "2026-03-11T14:40:00+00:00",
                        "takeProfits": [20140.0, 20160.0],
                        "stopLoss": 20100.0,
                    }
                ],
                "runtimeSignals": [],
                "latestSignal": None,
                "latestHistoricalSignal": {
                    "symbol": "MNQ",
                    "action": "BUY",
                    "price": 20123.5,
                    "timestamp": "2026-03-11T14:40:00+00:00",
                    "takeProfits": [20140.0, 20160.0],
                    "stopLoss": 20100.0,
                },
                "summary": {"signals": 1},
            }
        },
        context,
    )

    assert output["status"] == "ready"
    assert output["latestSignal"]["action"] == "BUY"
    assert output["latestSignal"]["timestamp"] == "2026-03-11T14:40:00+00:00"
    assert output["signals"][0]["action"] == "BUY"


@pytest.mark.asyncio
async def test_trade_signal_batch_keeps_hold_reason_in_summary(tmp_path) -> None:
    engine = StrategyStudioWorkflowEngine(market_data_client=None)
    node = StrategyStudioWorkflowNode(
        nodeId="signals",
        type="execution.trade_signal_batch",
        title="Signals",
        config={},
    )

    output = await engine._execute_trade_signal_batch(
        node,
        {
            "decision": {
                "data": {
                    "action": "HOLD",
                    "symbol": "MES",
                    "confidence": 0.22,
                    "entryPrice": 5310.25,
                    "reason": "direction_filter_blocked_short",
                    "timestamp": "2026-05-25T13:10:00Z",
                }
            }
        },
        None,  # type: ignore[arg-type]
    )

    assert output["data"]["signals"] == []
    assert output["summary"]["action"] == "HOLD"
    assert output["summary"]["reason"] == "direction_filter_blocked_short"
    assert output["summary"]["symbol"] == "MES"


def test_runtime_signal_extraction_does_not_fallback_to_historical_signals() -> None:
    output = {
        "signals": [
            {
                "symbol": "MNQ",
                "action": "BUY",
                "timestamp": "2026-05-25T04:20:00+00:00",
            }
        ],
        "runtimeSignals": [],
        "latestSignal": None,
    }

    assert _extract_runtime_signal_rows(output) == []


def test_trendtracker_realtime_spacing_uses_emitted_signal_state() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )

    issues = engine.validate(
        StrategyStudioWorkflowDefinition(
            workflowId="wf-trendtracker-realtime",
            name="TrendTracker Realtime",
            executionProfile={"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            nodes=[node],
        )
    )

    assert not any(issue.code == "signal_rule_dsl_missing_version" for issue in issues)
    assert not any(issue.code == "signal_rule_dsl_missing_entry_rules" for issue in issues)


def test_trendtracker_realtime_ignores_reentry_flag_in_signal_layer() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )

    issues = engine.validate(
        StrategyStudioWorkflowDefinition(
            workflowId="wf-trendtracker-reentry-policy",
            name="TrendTracker Reentry Policy",
            executionProfile={"mode": "live", "symbol": "MNQ", "timeframe": "5m"},
            nodes=[node],
        )
    )

    assert not any(issue.code == "signal_rule_dsl_missing_version" for issue in issues)
    assert not any(issue.code == "signal_rule_dsl_missing_entry_rules" for issue in issues)


def test_trendtracker_backtest_ignores_workflow_risk_spacing() -> None:
    engine = StrategyStudioWorkflowEngine()
    node = StrategyStudioWorkflowNode(
        nodeId="decision",
        type="decision.signal_rule_engine",
        title="Decision",
        config={
            "strategyType": "trendtracker_2_pro",
            "signalPolicy": {"minStars": 4},
        },
    )

    issues = engine.validate(
        StrategyStudioWorkflowDefinition(
            workflowId="wf-trendtracker-backtest",
            name="TrendTracker Backtest",
            executionProfile={"mode": "backtest", "symbol": "MNQ", "timeframe": "5m"},
            nodes=[node],
        )
    )

    assert not any(issue.code == "signal_rule_dsl_missing_version" for issue in issues)
    assert not any(issue.code == "signal_rule_dsl_missing_entry_rules" for issue in issues)


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_news_sentiment_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-news-sentiment",
        name="News Sentiment Workflow",
        category="analysis",
        nodes=[
            StrategyStudioWorkflowNode(nodeId="news", type="content.news_fetch", title="News", config={}),
            StrategyStudioWorkflowNode(nodeId="sentiment", type="analysis.news_sentiment", title="Sentiment", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="news", toNodeId="sentiment", toInputKey="content", fromPath="$"),
        ],
        outputNodeId="sentiment",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflow=workflow,
            inputs={
                "news": [
                    {"title": "Strong growth beat expectations", "summary": "Bullish demand and upgrade cycle"},
                    {"title": "Market surge continues", "summary": "Momentum stays strong"},
                ]
            },
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "analysis_result"
    assert response.run.output["data"]["sentiment"] == "positive"


@pytest.mark.asyncio
async def test_second_phase_nodes_can_run_symbol_screener_workflow(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf-symbol-screener",
        name="Symbol Screener Workflow",
        category="selection",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="bars",
                type="source.market_bars",
                title="Bars",
                config={"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 720},
            ),
            StrategyStudioWorkflowNode(nodeId="features", type="feature.indicator_pack", title="Features", config={}),
            StrategyStudioWorkflowNode(nodeId="news", type="content.news_fetch", title="News", config={}),
            StrategyStudioWorkflowNode(nodeId="analysis", type="analysis.market_regime", title="Regime", config={}),
            StrategyStudioWorkflowNode(nodeId="ranker", type="selector.symbol_ranker", title="Ranker", config={}),
        ],
        edges=[
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="features", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="bars", toNodeId="analysis", toInputKey="bars", fromPath="$.data.bars"),
            StrategyStudioWorkflowEdge(fromNodeId="news", toNodeId="analysis", toInputKey="content", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="features", toNodeId="ranker", toInputKey="features", fromPath="$"),
            StrategyStudioWorkflowEdge(fromNodeId="analysis", toNodeId="ranker", toInputKey="analysis", fromPath="$"),
        ],
        outputNodeId="ranker",
    )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workflow=workflow,
            inputs={
                "bars": _build_bars(),
                "news": [{"title": "Momentum stays strong", "summary": "Bullish breadth and growth remain intact"}],
            },
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert response.run.output["type"] == "selection_result"
    assert response.run.output["data"]["candidates"]


@pytest.mark.asyncio
async def test_market_bars_edges_are_normalized_to_data_bars_on_load(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-normalize-bars",
            "name": "Normalize Bars",
            "nodes": [
                {"nodeId": "bars", "type": "input.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.rows"},
            ],
            "outputNodeId": "features",
        }
    )

    assert workflow.edges[0].from_path == "$.data.bars"
    assert workflow.output_node_id == "features"


@pytest.mark.asyncio
async def test_validate_workflow_rejects_non_data_root_from_source_nodes(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-invalid-source-path",
            "name": "Invalid Source Path",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "bars", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
            "outputNodeId": "signals",
        }
    )

    validation = service.validate_workflow(StrategyStudioWorkflowValidateRequest(workflow=workflow))

    assert validation.ok is False
    assert any(
        issue.path == "edges[0].toInputKey" and "expects feature_set" in issue.message and "market_bars" in issue.message
        for issue in validation.issues
    )


@pytest.mark.asyncio
async def test_workflow_definition_infers_trade_signal_output_defaults() -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-infer-output",
            "name": "Infer Output",
            "nodes": [
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
                {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Signals", "config": {}},
            ],
            "edges": [
                {"fromNodeId": "decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"},
            ],
        }
    )

    assert workflow.output_node_id == "signals"
    assert workflow.output_contract.type == "trade_signal_batch"
    assert workflow.output_contract.publishable is True


@pytest.mark.asyncio
async def test_signal_rule_engine_rejects_unwrapped_legacy_strategy_specific_rules(tmp_path) -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    response = await service.debug_run_node(
        "decision.signal_rule_engine",
        StrategyStudioNodeDebugRunRequest(
            config={
                "strategyType": "mnq_5m_buy_the_dip_mean_reversion",
                "direction": "long_only",
            },
            resolvedInputs={
                "features": {
                    "latest": {
                        "symbol": "MNQ",
                        "close": 100.0,
                        "hma": 103.0,
                        "rsi": 28.0,
                        "atr": 6.0,
                    }
                }
            },
        ),
    )

    assert response.status == "failed"
    assert "config.version" in (response.error or "")
