from __future__ import annotations

from src.common.ee_engine import SUPPORTED_EE_RULE_IDS, EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from src.common.risk_ee_spec import (
    build_minimal_risk_management_spec,
    build_legacy_asset_exit_engine_spec,
    build_strategy_exit_engine_spec,
    get_ee_rule_registry,
    get_ee_template_registry,
    validate_strategy_spec_risk_ee,
)
from src.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES
from src.common.schemas import (
    DataSubscriptionSpec,
    DataSubscriptionTargetSpec,
    ExitEngineSpec,
    LegacyAssetEESpec,
    RiskManagementSpec,
    StageGraphNodeSpec,
    StageGraphSpec,
    StrategySpecDocument,
    StrategySpecMetadata,
    build_subscription_item_id,
)
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition
from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.service import StrategyStudioService


def test_subscription_item_id_uses_market_data_bar_format() -> None:
    assert build_subscription_item_id("bars", "mnq", "5m") == "MNQ|bar_5m"
    assert build_subscription_item_id("bars", "MNQ", "bar_5m") == "MNQ|bar_5m"


def _spec(exit_engine_spec: dict) -> StrategySpecDocument:
    return StrategySpecDocument(
        metadata=StrategySpecMetadata(workflowId="wf-1", name="Phase 1 EE"),
        dataSubscriptionSpec=DataSubscriptionSpec(
            subscriptions=[
                DataSubscriptionTargetSpec(
                    subscriptionId="MNQ|bar_5m",
                    symbol="MNQ",
                    stream="bars",
                    timeframe="5m",
                )
            ]
        ),
        stageGraphSpec=StageGraphSpec(
            nodes=[
                StageGraphNodeSpec(
                    nodeId="n1",
                    type="source.market_bars",
                    title="Bars",
                )
            ]
        ),
        riskManagementSpec=RiskManagementSpec(
            schemaVersion="risk.v2",
            riskSpecId="risk.phase1",
            mode="strategy_first",
            scope="strategy",
            fallbackPolicy={
                "whenStrategyRiskMissing": "use_legacy_asset_risk",
                "whenRuleUnsupported": "reject_spec",
            },
        ),
        exitEngineSpec=exit_engine_spec,
    )


def _layered_ee(rules: list[dict], timeframe: str = "5m") -> dict:
    layers = {"risk": [], "profit": [], "state": []}
    for rule in rules:
        layers[rule["layer"]].append(rule)
    return {
        "schemaVersion": "ee.v2",
        "eeSpecId": "ee.phase1",
        "enabled": True,
        "mode": "strategy_first",
        "strategyEESpec": {
            "scope": "strategy_position",
            "target": {"workflowId": "wf-1", "strategyId": "s-1", "symbols": ["MNQ"]},
            "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": timeframe, "priceSource": "last"},
            "layers": layers,
            "arbitration": {"decisionPolicy": "highest_priority", "profitLayerMayOnlyTightenRisk": True},
        },
        "fallbackPolicy": {
            "whenSameSymbolConflicts": "strategy_overrides_asset",
            "whenRuleUnsupported": "reject_spec",
            "emitAuditEvent": True,
        },
    }


def test_ee_template_registry_rules_are_supported_by_validator() -> None:
    for template_id, template in get_ee_template_registry().items():
        if template_id == "ee_template.legacy_asset_compatibility":
            spec = _spec(
                {
                    "schemaVersion": "ee.v2",
                    "eeSpecId": "ee.legacy",
                    "strategyEESpec": None,
                    "legacyAssetEESpec": LegacyAssetEESpec().model_dump(by_alias=True),
                    "fallbackPolicy": {"whenStrategyEEMissing": "use_legacy_asset_ee"},
                }
            )
        else:
            rules = []
            for rule_id in template.rules:
                layer = "state" if rule_id.startswith(("reverse_signal", "emergency_exit")) else "risk" if rule_id.startswith(("hard_stop", "max_unrealized", "time_stop", "stale_data")) else "profit"
                params = {"value": 10} if rule_id == "hard_stop.fixed_points" else {}
                if rule_id == "hard_stop.atr_multiple":
                    params = {"atrMultiplier": 2.0, "timeframe": template.params.get("timeframe", "5m")}
                if rule_id == "take_profit.rr":
                    params = {"rr": template.params.get("takeProfitRR", 2.0)}
                if rule_id == "trailing_stop.atr":
                    params = {"activateAtRR": 1.5, "atrMultiplier": 2.0, "timeframe": "5m", "monotonic": True}
                if rule_id == "break_even.after_rr":
                    params = {"activateAtRR": 1.0}
                rules.append({"ruleId": rule_id, "layer": layer, "type": "template", "enabled": True, "params": params})
            spec = _spec(_layered_ee(rules))
        assert [issue.model_dump() for issue in validate_strategy_spec_risk_ee(spec)] == [], template_id


def test_ee_rule_registry_is_supported_by_runtime() -> None:
    assert set(get_ee_rule_registry()).issubset(SUPPORTED_EE_RULE_IDS)


def test_default_risk_and_ee_specs_are_validator_clean() -> None:
    risk_spec = build_minimal_risk_management_spec(
        workflow_id="wf-default",
        strategy_id="strategy-default",
        symbols=["MNQ"],
        asset_class="futures",
    )
    ee_spec = build_strategy_exit_engine_spec(
        workflow_id="wf-default",
        strategy_id="strategy-default",
        symbols=["MNQ"],
        timeframe="5m",
    ).model_dump(by_alias=True)

    spec = StrategySpecDocument(
        metadata=StrategySpecMetadata(workflowId="wf-default", name="Default Runtime Spec"),
        dataSubscriptionSpec=DataSubscriptionSpec(
            subscriptions=[
                DataSubscriptionTargetSpec(
                    subscriptionId="MNQ|bar_5m",
                    symbol="MNQ",
                    stream="bars",
                    timeframe="5m",
                )
            ]
        ),
        stageGraphSpec=StageGraphSpec(
            nodes=[
                StageGraphNodeSpec(
                    nodeId="bars",
                    type="source.market_bars",
                    title="MNQ 5m Bars",
                )
            ]
        ),
        riskManagementSpec=RiskManagementSpec.model_validate(risk_spec),
        exitEngineSpec=ee_spec,
    )

    for rules in risk_spec["rules"].values():
        for rule in rules:
            assert rule["type"] in SUPPORTED_RUNTIME_RISK_RULE_TYPES
    strategy_layers = ee_spec["strategyEESpec"]["layers"]
    for rules in strategy_layers.values():
        for rule in rules:
            assert rule["ruleId"] in SUPPORTED_EE_RULE_IDS
    assert [issue.model_dump() for issue in validate_strategy_spec_risk_ee(spec)] == []


def test_default_risk_spec_uses_asset_specific_symbol_position_limit() -> None:
    futures_spec = build_minimal_risk_management_spec(
        workflow_id="wf-futures",
        strategy_id="strategy-futures",
        symbols=["MNQ"],
        asset_class="futures",
    )
    stock_spec = build_minimal_risk_management_spec(
        workflow_id="wf-stock",
        strategy_id="strategy-stock",
        symbols=["AAPL"],
        asset_class="stock",
    )

    futures_position_rules = futures_spec["rules"]["position"]
    stock_position_rules = stock_spec["rules"]["position"]

    assert all(rule["type"] != "max_open_positions" for rule in futures_position_rules)
    assert all(rule["type"] != "max_open_positions" for rule in stock_position_rules)
    assert futures_position_rules == [
        {
            "ruleId": "max_symbol_position.default",
            "type": "max_symbol_position",
            "enabled": True,
            "params": {"maxSymbolPosition": 2},
        }
    ]
    assert stock_position_rules == [
        {
            "ruleId": "max_symbol_position.default",
            "type": "max_symbol_position",
            "enabled": True,
            "params": {"maxSymbolPosition": 100},
        }
    ]


def test_missing_strategy_ee_requires_explicit_legacy_fallback() -> None:
    spec = _spec({"schemaVersion": "ee.v2", "eeSpecId": "ee.invalid", "strategyEESpec": None})

    issues = validate_strategy_spec_risk_ee(spec)

    assert any(issue.path == "exitEngineSpec.fallbackPolicy.whenStrategyEEMissing" for issue in issues)


def test_legacy_asset_ee_conversion_wraps_old_modes_with_explicit_fallback() -> None:
    ee = build_legacy_asset_exit_engine_spec(supported_modes=["fixed_rr", "atr", "trail_atr"])
    spec = _spec(ee.model_dump(by_alias=True))

    issues = validate_strategy_spec_risk_ee(spec)

    assert issues == []
    assert spec.exit_engine_spec is not None
    assert spec.exit_engine_spec.strategy_ee_spec is None
    assert spec.exit_engine_spec.legacy_asset_ee_spec is not None
    assert spec.exit_engine_spec.fallback_policy["whenStrategyEEMissing"] == "use_legacy_asset_ee"


def test_profit_rr_requires_initial_risk() -> None:
    spec = _spec(
        _layered_ee(
            [
                {
                    "ruleId": "take_profit.rr",
                    "layer": "profit",
                    "type": "takeProfit",
                    "enabled": True,
                    "params": {"rr": 2.0},
                }
            ]
        )
    )

    issues = validate_strategy_spec_risk_ee(spec)

    assert any("initialRiskPoints" in issue.message for issue in issues)


def test_ee_timeframe_must_match_subscription() -> None:
    spec = _spec(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 2.0, "timeframe": "15m"},
                }
            ],
            timeframe="15m",
        )
    )

    issues = validate_strategy_spec_risk_ee(spec)

    assert any("15m" in issue.message for issue in issues)


def test_profit_layer_must_be_monotonic() -> None:
    ee = _layered_ee(
        [
            {
                "ruleId": "hard_stop.fixed_points",
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {"value": 10},
            },
            {
                "ruleId": "trailing_stop.atr",
                "layer": "profit",
                "type": "trailingStop",
                "enabled": True,
                "params": {"activateAtRR": 1.5, "atrMultiplier": 2.0, "timeframe": "5m", "monotonic": False},
            },
        ]
    )
    ee["strategyEESpec"]["arbitration"]["profitLayerMayOnlyTightenRisk"] = False
    spec = _spec(ee)

    issues = validate_strategy_spec_risk_ee(spec)

    assert any("profit layer" in issue.message for issue in issues)
    assert any("trailing stop must be monotonic" in issue.message for issue in issues)


def test_trailing_atr_requires_take_profit_rule() -> None:
    spec = _spec(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 2.0},
                },
                {
                    "ruleId": "trailing_stop.atr",
                    "layer": "profit",
                    "type": "trailingStop",
                    "enabled": True,
                    "params": {"activateAtRR": 1.0, "atrMultiplier": 1.5, "monotonic": True},
                },
            ]
        )
    )

    issues = validate_strategy_spec_risk_ee(spec)

    assert any("requires an enabled take profit rule" in issue.message for issue in issues)


def test_evaluate_ee_outputs_layered_decision_without_live_orders() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"value": 10, "orderType": "stop_market"},
                },
                {
                    "ruleId": "break_even.after_rr",
                    "layer": "profit",
                    "type": "breakEven",
                    "enabled": True,
                    "params": {"activateAtRR": 1.0, "offset": 1},
                },
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
    )

    first = evaluate_ee(ee, context, EEMarketSnapshot(price=100))
    second = evaluate_ee(ee, context, EEMarketSnapshot(price=112))

    assert first.action.type == "PLACE_STOP"
    assert first.source.layer == "risk"
    assert second.action.type == "MOVE_STOP"
    assert second.source.rule_id == "break_even.after_rr"
    assert context.risk.current_stop_price == 101


def test_evaluate_ee_bar_close_trigger_gates_managed_stop_updates() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"value": 10, "orderType": "stop_market", "triggerMode": "realtime_price"},
                },
                {
                    "ruleId": "break_even.after_rr",
                    "layer": "profit",
                    "type": "breakEven",
                    "enabled": True,
                    "params": {
                        "activateAtRR": 1.0,
                        "offset": 1,
                        "triggerMode": "bar_close_confirmed",
                        "monitorTimeframe": "5m",
                    },
                },
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
    )

    first = evaluate_ee(ee, context, EEMarketSnapshot(price=100, timeframe="5m"))
    skipped = evaluate_ee(ee, context, EEMarketSnapshot(price=112, timeframe="5m"))
    updated = evaluate_ee(
        ee,
        context,
        EEMarketSnapshot(price=112, timeframe="5m", isBarClose=True, confirmedTimeframes=["5m"]),
    )
    crossed = evaluate_ee(ee, context, EEMarketSnapshot(price=100.5, timeframe="5m"))

    assert first.action.type == "PLACE_STOP"
    assert skipped.action.type == "NO_ACTION"
    assert updated.action.type == "MOVE_STOP"
    assert updated.source.rule_id == "break_even.after_rr"
    assert context.risk.current_stop_price == 101
    assert crossed.action.type == "EXIT_POSITION"
    assert crossed.action.reason == "current_stop_crossed"


def test_evaluate_ee_trailing_atr_moves_stop_without_take_profit_rule() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 1.0, "orderType": "stop_market"},
                },
                {
                    "ruleId": "trailing_stop.atr",
                    "layer": "profit",
                    "type": "trailingStop",
                    "enabled": True,
                    "params": {"activateAtRR": 0.5, "atrMultiplier": 0.5, "monotonic": True},
                },
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
    )

    first = evaluate_ee(ee, context, EEMarketSnapshot(price=100, atr=5))
    second = evaluate_ee(ee, context, EEMarketSnapshot(price=110, atr=5))

    assert first.action.type == "PLACE_STOP"
    assert first.action.target_price == 95
    assert second.action.type == "MOVE_STOP"
    assert second.source.rule_id == "trailing_stop.atr"
    assert second.action.target_price == 107.5


def test_evaluate_ee_exits_when_current_stop_is_crossed() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 1.0, "orderType": "stop_market"},
                }
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
    )
    context.risk.current_stop_price = 105
    context.risk.initial_risk_points = 5

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=104, atr=5))

    assert decision.action.type == "EXIT_POSITION"
    assert decision.action.reason == "current_stop_crossed"
    assert decision.action.target_price == 105
    assert decision.source.layer == "risk"


def test_evaluate_ee_converts_marketable_stop_move_to_exit() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 1.0, "orderType": "stop_market"},
                },
                {
                    "ruleId": "trailing_stop.atr",
                    "layer": "profit",
                    "type": "trailingStop",
                    "enabled": True,
                    "params": {"activateAtRR": 0.5, "atrMultiplier": 0.5, "monotonic": True},
                },
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
    )
    context.risk.current_stop_price = 95
    context.risk.initial_risk_points = 5
    context.state_metrics.high_watermark = 112

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=104, atr=10))

    assert decision.action.type == "EXIT_POSITION"
    assert decision.action.reason == "stop_crossed"
    assert decision.action.target_price == 107
    assert decision.source.rule_id == "trailing_stop.atr"


def test_evaluate_ee_active_trailing_stop_overrides_initial_hard_stop() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"atrMultiplier": 1.25, "orderType": "stop_market"},
                },
                {
                    "ruleId": "trailing_stop.atr",
                    "layer": "profit",
                    "type": "trailingStop",
                    "enabled": True,
                    "params": {"activateAtRR": 0.5, "atrMultiplier": 0.5},
                },
            ]
        )
    )
    context = EEContext(
        eeId="ee.phase1",
        position=EEPosition(symbol="MNQ", side="long", quantity=3, entryPrice=30603.7475),
    )

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=30785.75, atr=28.392857142857142))

    assert decision.action.type == "PLACE_STOP"
    assert decision.source.rule_id == "trailing_stop.atr"
    assert decision.action.target_price == 30771.5
    assert context.risk.current_stop_price == 30771.5


def test_evaluate_ee_supports_percent_hard_stop() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.percent",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"value": 0.01},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=99.5))

    assert decision.action.type == "PLACE_STOP"
    assert decision.source.rule_id == "hard_stop.percent"
    assert decision.action.target_price == 99


def test_evaluate_ee_supports_unified_percent_hard_stop_params() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"mode": "fixed_points", "value": 0.02, "unit": "percent"},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=99.5))

    assert decision.action.type == "PLACE_STOP"
    assert decision.source.rule_id == "hard_stop.fixed_points"
    assert decision.action.target_price == 98


def test_evaluate_ee_supports_unified_atr_hard_stop_params() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"mode": "atr_multiple", "value": 2, "unit": "atr", "atrPeriod": 14, "timeframe": "5m"},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="short", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=100.5, atr=3))

    assert decision.action.type == "PLACE_STOP"
    assert decision.source.rule_id == "hard_stop.fixed_points"
    assert decision.action.target_price == 106


def test_evaluate_ee_aligns_index_future_stop_price_to_min_tick() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"value": 1.0, "orderType": "stop_market"},
                }
            ]
        )
    )
    context = EEContext(
        position=EEPosition(symbol="MNQ", side="short", quantity=1, entryPrice=29423.0)
    )

    decision = evaluate_ee(
        ee,
        context,
        EEMarketSnapshot(price=29423.0, atr=44.511428571426),
    )

    assert decision.action.type == "PLACE_STOP"
    assert decision.action.target_price == 29467.75
    assert decision.explanation["rawStopThresholdPrice"] == 29467.511428571426
    assert decision.explanation["priceIncrement"] == 0.25


def test_evaluate_ee_aligns_stock_stop_price_to_cent() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {"value": 3.0, "orderType": "stop_market"},
                }
            ]
        )
    )
    context = EEContext(
        position=EEPosition(symbol="AAPL", side="long", quantity=10, entryPrice=100.0)
    )

    decision = evaluate_ee(
        ee,
        context,
        EEMarketSnapshot(price=100.0, atr=0.333),
    )

    assert decision.action.type == "PLACE_STOP"
    assert decision.action.target_price == 99.0
    assert decision.explanation["rawStopThresholdPrice"] == 99.001
    assert decision.explanation["priceIncrement"] == 0.01


def test_evaluate_ee_supports_percent_take_profit_without_initial_risk() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "take_profit.percent",
                    "layer": "profit",
                    "type": "takeProfit",
                    "enabled": True,
                    "params": {"value": 0.01},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=101.25))

    assert decision.action.type == "EXIT_POSITION"
    assert decision.source.rule_id == "take_profit.percent"
    assert decision.action.target_price == 101


def test_evaluate_ee_supports_emergency_exit_rule() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "emergency_exit.engine_or_order_error",
                    "layer": "state",
                    "type": "emergencyExit",
                    "enabled": True,
                    "params": {"engineError": True},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=100))

    assert decision.action.type == "EXIT_POSITION"
    assert decision.source.rule_id == "emergency_exit.engine_or_order_error"
    assert decision.source.layer == "state"


def test_evaluate_ee_reverse_signal_rule_requires_opposite_signal_and_enabled_policy() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "reverse_signal.reduce_then_close",
                    "layer": "state",
                    "type": "reverseSignal",
                    "enabled": True,
                    "params": {"policy": "close_immediately"},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    same_side = evaluate_ee(ee, context, EEMarketSnapshot(price=101, signalAction="BUY", signalSide="long"))
    opposite = evaluate_ee(ee, context, EEMarketSnapshot(price=99, signalAction="SELL", signalSide="short"))

    assert same_side.action.type == "NO_ACTION"
    assert opposite.action.type == "EXIT_POSITION"
    assert opposite.action.reason == "reverse_signal"
    assert opposite.source.rule_id == "reverse_signal.reduce_then_close"
    assert opposite.explanation["policy"] == "close_immediately"


def test_evaluate_ee_reverse_signal_ignore_policy_does_not_exit() -> None:
    ee = ExitEngineSpec.model_validate(
        _layered_ee(
            [
                {
                    "ruleId": "reverse_signal.reduce_then_close",
                    "layer": "state",
                    "type": "reverseSignal",
                    "enabled": True,
                    "params": {"policy": "ignore"},
                }
            ]
        )
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    decision = evaluate_ee(ee, context, EEMarketSnapshot(price=99, signalAction="SELL", signalSide="short"))

    assert decision.action.type == "NO_ACTION"


def test_strategy_studio_export_maps_runtime_ee_spec_to_strategy_spec(tmp_path) -> None:
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-ee-export",
            "name": "EE Export",
            "nodes": [{"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "MNQ", "timeframe": "5m"}}],
            "outputNodeId": "bars",
            "runtimeSpecs": {
                "eeSpec": _layered_ee(
                    [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 10},
                        },
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"rr": 2.0},
                        },
                    ]
                )
            },
        }
    )
    service = StrategyStudioService(
        workspace_store=StrategyStudioWorkspaceStore(tmp_path / "workspace.json"),
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    workspace = service._workspace_store.get_workspace().model_copy(deep=True)
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id

    spec = service._build_strategy_spec(workflow)
    issues = service._validate_strategy_spec_document(spec)

    assert spec.exit_engine_spec is not None
    assert spec.exit_engine_spec.strategy_ee_spec is not None
    assert [issue.model_dump() for issue in issues if issue.severity == "error"] == []
