from __future__ import annotations

from src.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EEStateMetrics, evaluate_ee
from src.common.schemas.strategy_spec import ExitEngineSpec
from src.risk_service.spec_runtime import (
    SpecEEStateStore,
    SpecRiskRuntimeRegistry,
    build_spec_runtime_record,
    evaluate_exit_v2,
)


def _record(exit_engine_spec: dict):
    return build_spec_runtime_record(
        {
            "workflowId": "wf-ee",
            "strategyId": "strategy-ee",
            "specHash": "hash-ee",
            "exitEngineSpec": exit_engine_spec,
        }
    )


def _runtime_record(spec_hash: str, *, deployment_id: int = 8):
    return build_spec_runtime_record(
        {
            "workflowId": "wf-ee",
            "strategyId": "strategy-ee",
            "specHash": spec_hash,
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "eeSpecId": "ee.runtime",
                "enabled": True,
                "strategyEESpec": {
                    "scope": "strategy_position",
                    "layers": {
                        "risk": [
                            {
                                "ruleId": "hard_stop.fixed_points",
                                "layer": "risk",
                                "type": "hardStop",
                                "enabled": True,
                                "params": {"value": 10},
                            }
                        ],
                        "profit": [],
                    },
                },
                "fallbackPolicy": {},
            },
            "metadata": {
                "deploymentId": deployment_id,
                "symbolOverride": "MNQ",
            },
        }
    )


def test_spec_runtime_registry_replaces_stale_record_for_same_deployment() -> None:
    registry = SpecRiskRuntimeRegistry()
    registry.register(_runtime_record("old-hash"))
    registry.register(_runtime_record("new-hash"))

    matched = registry.resolve_by_strategy_identity(
        symbol="MNQ",
        identities=("spec-deployment:8",),
    )

    assert matched is not None
    assert matched.spec_hash == "new-hash"
    assert [record.spec_hash for record in registry.records_for_symbol("MNQ")] == ["new-hash"]


def test_exit_v2_allows_explicit_legacy_asset_ee_fallback_when_strategy_ee_missing() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.legacy",
            "enabled": True,
            "strategyEESpec": None,
            "legacyAssetEESpec": {
                "schemaVersion": "legacy_asset_ee.v1",
                "scope": "asset",
                "compatibilityMode": True,
                "source": "local_simulation_service",
                "supportedModes": ["fixed_rr", "atr", "trail_atr"],
                "activation": {"onlyWhenStrategyEEMissing": True},
            },
            "fallbackPolicy": {"whenStrategyEEMissing": "use_legacy_asset_ee"},
        }
    )

    response = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=101,
        decision_trace_id="dt-ee",
    )

    assert response["permitted"] is True
    assert response["decisionTraceId"] == "dt-ee"
    assert response["source"]["ruleId"] == "legacy_asset_ee"
    assert response["action"]["type"] == "NO_ACTION"
    assert response["explanation"]["fallbackUsed"] is True
    assert response["explanation"]["legacyAssetEESpec"]["schemaVersion"] == "legacy_asset_ee.v1"


def test_exit_v2_rejects_missing_strategy_ee_without_explicit_legacy_fallback() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.invalid",
            "enabled": True,
            "strategyEESpec": None,
            "fallbackPolicy": {},
        }
    )

    response = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=101,
        decision_trace_id="dt-ee",
    )

    assert response["permitted"] is False
    assert response["reason"] == "strategy exit engine spec is missing or disabled"


def test_exit_v2_resets_state_when_same_symbol_position_reopens_with_new_entry() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.trail",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 1.0},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 0.0, "atrMultiplier": 1.0},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )
    state_store = SpecEEStateStore()

    first = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=29179.36,
        market_price=29179.36,
        atr=39.0,
        side="long",
        state_store=state_store,
    )
    second = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=29085.5,
        market_price=29085.75,
        atr=39.0,
        side="long",
        state_store=state_store,
    )

    assert first["action"]["type"] in {"PLACE_STOP", "MOVE_STOP"}
    assert second["action"]["type"] != "EXIT_POSITION"
    assert second["explanation"]["entryPrice"] == 29085.5


def test_exit_v2_trailing_atr_accepts_atr_multiple_param_alias() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.trail",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 1.5},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 1.0, "atrMultiple": 1.25},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )
    state_store = SpecEEStateStore()

    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=100,
        atr=10,
        side="short",
        state_store=state_store,
    )
    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=80,
        atr=10,
        side="short",
        state_store=state_store,
    )

    assert decision["action"]["type"] == "MOVE_STOP"
    assert decision["source"]["ruleId"] == "trailing_stop.atr"
    assert decision["action"]["targetPrice"] == 92.5


def test_exit_v2_profit_giveback_explains_threshold_and_params() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.giveback",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 1.5},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "profit_giveback.percent",
                            "layer": "profit",
                            "type": "profitGiveback",
                            "enabled": True,
                            "params": {"maxGivebackPercent": 30},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )
    state_store = SpecEEStateStore()

    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=110,
        atr=10,
        side="long",
        state_store=state_store,
    )
    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=106,
        atr=10,
        side="long",
        state_store=state_store,
    )

    assert decision["action"]["type"] == "EXIT_POSITION"
    assert decision["source"]["ruleId"] == "profit_giveback.percent"
    assert decision["action"]["targetPrice"] == 107
    assert decision["explanation"]["maxGivebackPercent"] == 30
    assert decision["explanation"]["minMfeAtrMultiple"] == 1
    assert decision["explanation"]["minMfePoints"] == 10
    assert decision["explanation"]["mfePoints"] == 10
    assert decision["explanation"]["unrealizedPnLPoints"] == 6
    assert decision["explanation"]["allowedProfitPoints"] == 7
    assert decision["explanation"]["givebackPoints"] == 4


def test_exit_v2_profit_giveback_requires_mfe_at_least_one_atr_by_default() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.giveback",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 1.5},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "profit_giveback.percent",
                            "layer": "profit",
                            "type": "profitGiveback",
                            "enabled": True,
                            "params": {"maxGivebackPercent": 30},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )
    state_store = SpecEEStateStore()

    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=104,
        atr=10,
        side="long",
        state_store=state_store,
    )
    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=102,
        atr=10,
        side="long",
        state_store=state_store,
    )

    assert decision["action"]["type"] != "EXIT_POSITION"


def test_exit_v2_take_profit_rr_explains_threshold_calculation() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.take-profit",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 10},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"rr": 2, "orderType": "limit"},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )

    state_store = SpecEEStateStore()
    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=100,
        side="long",
        state_store=state_store,
    )
    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=120,
        side="long",
        state_store=state_store,
    )

    assert decision["action"]["type"] == "EXIT_POSITION"
    assert decision["source"]["ruleId"] == "take_profit.rr"
    assert decision["action"]["targetPrice"] == 120
    assert decision["explanation"]["rr"] == 2
    assert decision["explanation"]["initialRiskPoints"] == 10
    assert decision["explanation"]["takeProfitPoints"] == 20
    assert decision["explanation"]["takeProfitThresholdPrice"] == 120
    assert decision["explanation"]["unrealizedPnLPoints"] == 20


def test_exit_v2_max_unrealized_loss_explains_loss_threshold() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.max-loss",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "max_unrealized_loss.points",
                            "layer": "risk",
                            "type": "maxUnrealizedLoss",
                            "enabled": True,
                            "params": {"value": 8},
                        }
                    ],
                    "profit": [],
                },
            },
            "fallbackPolicy": {},
        }
    )

    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=91,
        side="long",
    )

    assert decision["action"]["type"] == "EXIT_POSITION"
    assert decision["source"]["ruleId"] == "max_unrealized_loss.points"
    assert decision["action"]["targetPrice"] == 92
    assert decision["explanation"]["maxLossPoints"] == 8
    assert decision["explanation"]["lossThresholdPrice"] == 92
    assert decision["explanation"]["unrealizedPnLPoints"] == -9


def test_exit_v2_time_stop_and_stale_data_explain_trigger_values() -> None:
    time_spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.time",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "time_stop.not_profitable",
                            "layer": "risk",
                            "type": "timeStop",
                            "enabled": True,
                            "params": {"maxHoldingBars": 4, "onlyWhenNotProfitable": True},
                        }
                    ],
                    "profit": [],
                },
            },
            "fallbackPolicy": {},
        }
    )
    time_context = EEContext(
        position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100),
        stateMetrics=EEStateMetrics(holdingBars=4),
    )

    time_decision = evaluate_ee(
        time_spec,
        time_context,
        EEMarketSnapshot(price=99),
    )

    assert time_decision.action.type == "EXIT_POSITION"
    assert time_decision.explanation["maxHoldingBars"] == 4
    assert time_decision.explanation["holdingBars"] == 4
    assert time_decision.explanation["unrealizedPnLPoints"] == -1

    stale_spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.stale",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "stale_data.freeze_or_exit",
                            "layer": "risk",
                            "type": "staleDataExit",
                            "enabled": True,
                            "params": {"maxDataAgeSeconds": 10, "exitIfPositionOpen": True},
                        }
                    ],
                    "profit": [],
                },
            },
            "fallbackPolicy": {},
        }
    )
    stale_context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100))

    stale_decision = evaluate_ee(
        stale_spec,
        stale_context,
        EEMarketSnapshot(price=101, dataAgeSeconds=15),
    )

    assert stale_decision.action.type == "EXIT_POSITION"
    assert stale_decision.explanation["maxDataAgeSeconds"] == 10
    assert stale_decision.explanation["dataAgeSeconds"] == 15
    assert stale_decision.explanation["conclusion"] == "EXIT_POSITION"


def test_exit_v2_partial_take_profit_explains_ladder_level() -> None:
    spec = ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.partial",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.fixed_points",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"value": 10},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "partial_take_profit.rr_ladder",
                            "layer": "profit",
                            "type": "partialTakeProfit",
                            "enabled": True,
                            "params": {"levels": [{"atRR": 1.5, "closePercent": 0.25}]},
                        }
                    ],
                },
            },
            "fallbackPolicy": {},
        }
    )
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=4, entryPrice=100))

    evaluate_ee(spec, context, EEMarketSnapshot(price=100))
    decision = evaluate_ee(spec, context, EEMarketSnapshot(price=115))

    assert decision.action.type == "PARTIAL_EXIT"
    assert decision.action.target_price == 115
    assert decision.action.close_percent == 0.25
    assert decision.explanation["atRR"] == 1.5
    assert decision.explanation["closePercent"] == 0.25
    assert decision.explanation["initialRiskPoints"] == 10
    assert decision.explanation["takeProfitPoints"] == 15
