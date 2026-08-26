from __future__ import annotations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EEStateMetrics, evaluate_ee
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.spec_runtime import (
    SpecEEStateStore,
    SpecRiskRuntimeRegistry,
    build_spec_runtime_record,
    evaluate_exit_v2,
    evaluate_position_risk_v2,
)


def test_continuous_strategy_risk_closes_on_actual_unrealized_loss() -> None:
    record = build_spec_runtime_record(
        {
            "workflowId": "wf-risk",
            "strategyId": "strategy-risk",
            "specHash": "hash-risk",
            "riskManagementSpec": {
                "schemaVersion": "risk.v2",
                "riskSpecId": "risk.runtime",
                "enabled": True,
                "rules": {
                    "position": [
                        {
                            "ruleId": "max-unrealized",
                            "type": "max_unrealized_loss",
                            "enabled": True,
                            "params": {"maxUnrealizedLoss": 500},
                        }
                    ]
                },
            },
        }
    )

    decision = evaluate_position_risk_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=20000,
        market_price=19700,
        holding_seconds=60,
        position_opened_at="2026-07-15T14:00:00Z",
        timestamp="2026-07-15T14:01:00Z",
    )

    assert decision is not None
    assert decision["action"]["type"] == "EXIT_POSITION"
    assert decision["source"]["ruleId"] == "max-unrealized"


def test_continuous_strategy_risk_closes_on_actual_position_age() -> None:
    record = build_spec_runtime_record(
        {
            "workflowId": "wf-risk",
            "strategyId": "strategy-risk",
            "specHash": "hash-risk-age",
            "riskManagementSpec": {
                "schemaVersion": "risk.v2",
                "riskSpecId": "risk.runtime",
                "enabled": True,
                "rules": {
                    "position": [
                        {
                            "ruleId": "max-age",
                            "type": "max_position_age",
                            "enabled": True,
                            "params": {"maxAgeSeconds": 600},
                        }
                    ]
                },
            },
        }
    )

    decision = evaluate_position_risk_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=20000,
        market_price=20001,
        holding_seconds=601,
        position_opened_at="2026-07-15T14:00:00Z",
        timestamp="2026-07-15T14:10:01Z",
    )

    assert decision is not None
    assert decision["action"]["type"] == "EXIT_POSITION"
    assert decision["source"]["ruleId"] == "max-age"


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
                                "params": {"mode": "fixed_points", "unit": "points", "value": 10},
                            }
                        ],
                        "profit": [],
                    },
                },
            },
            "metadata": {
                "deploymentId": deployment_id,
                "symbolOverride": "MNQ",
            },
        }
    )


def _runtime_record_with_identity(
    spec_hash: str,
    *,
    workflow_id: str,
    strategy_id: str,
    deployment_id: int = 8,
    activated_at: str | None = None,
):
    payload = {
        "workflowId": workflow_id,
        "strategyId": strategy_id,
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
                            "params": {"mode": "fixed_points", "unit": "points", "value": 10},
                        }
                    ],
                    "profit": [],
                },
            },
        },
        "metadata": {
            "deploymentId": deployment_id,
            "symbolOverride": "MNQ",
        },
    }
    if activated_at is not None:
        payload["activatedAt"] = activated_at
    return build_spec_runtime_record(payload)


def test_spec_runtime_registry_replaces_stale_record_for_same_deployment() -> None:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        _runtime_record_with_identity(
            "old-hash",
            workflow_id="wf-old",
            strategy_id="strategy-old",
            activated_at="2026-06-12T06:00:00+00:00",
        )
    )
    registry.register(
        _runtime_record_with_identity(
            "new-hash",
            workflow_id="wf-new",
            strategy_id="strategy-new",
            activated_at="2026-06-12T06:05:00+00:00",
        )
    )

    matched = registry.resolve_by_strategy_identity(
        symbol="MNQ",
        identities=("spec-deployment:8",),
    )

    assert matched is not None
    assert matched.spec_hash == "new-hash"
    assert [record.spec_hash for record in registry.records_for_symbol("MNQ")] == ["new-hash"]


def test_spec_runtime_registry_matches_same_symbol_position_to_owning_deployment() -> None:
    registry = SpecRiskRuntimeRegistry()
    registry.register(
        _runtime_record_with_identity(
            "deployment-6-hash",
            workflow_id="wf-6",
            strategy_id="strategy-6",
            deployment_id=6,
        )
    )
    registry.register(
        _runtime_record_with_identity(
            "deployment-8-hash",
            workflow_id="wf-8",
            strategy_id="strategy-8",
            deployment_id=8,
        )
    )

    deployment_6 = registry.resolve_by_strategy_identity(
        symbol="MNQ",
        identities=("spec-deployment:6",),
    )
    deployment_8 = registry.resolve_by_strategy_identity(
        symbol="MNQ",
        identities=("spec-deployment:8",),
    )

    assert deployment_6 is not None
    assert deployment_6.spec_hash == "deployment-6-hash"
    assert deployment_8 is not None
    assert deployment_8.spec_hash == "deployment-8-hash"
    assert {record.spec_hash for record in registry.records_for_symbol("MNQ")} == {
        "deployment-6-hash",
        "deployment-8-hash",
    }


def test_spec_runtime_registry_uses_authoritative_multi_symbol_target_snapshot() -> None:
    registry = SpecRiskRuntimeRegistry()
    stale = _runtime_record("old-hash")
    registry.register(stale)
    record = _runtime_record("target-hash", deployment_id=9)
    record.metadata.pop("symbolOverride")
    record.metadata["symbols"] = ["MNQ", "NQ"]

    registry.replace_for_symbol("MNQ", [record])

    assert [item.spec_hash for item in registry.records_for_symbol("MNQ")] == ["target-hash"]
    assert [item.spec_hash for item in registry.records_for_symbol("NQ")] == ["target-hash"]


def test_position_owner_uses_newest_orders_when_history_page_is_truncated() -> None:
    service = RiskService(RiskServiceSettings())
    items = [
        {
            "id": 4,
            "side": "BUY",
            "filled_quantity": 1,
            "position_effect": "OPEN",
            "strategy": "spec-deployment:8",
            "executed_at": "2026-07-13T08:25:02+00:00",
        },
        {
            "id": 3,
            "side": "BUY",
            "filled_quantity": 1,
            "position_effect": "OPEN",
            "strategy": "spec-deployment:8",
            "executed_at": "2026-07-13T07:05:04+00:00",
        },
        {
            "id": 2,
            "side": "BUY",
            "filled_quantity": 4,
            "position_effect": "CLOSE",
            "strategy": "spec-deployment:8",
            "executed_at": "2026-07-13T05:34:56+00:00",
        },
        {
            "id": 1,
            "side": "SELL",
            "filled_quantity": 4,
            "position_effect": "OPEN",
            "strategy": "legacy-strategy",
            "executed_at": "2026-07-13T04:25:01+00:00",
        },
    ]

    identities, quantity, _opened_at = service._collect_current_position_strategy_identities(
        items=items,
        side="BUY",
        remaining=2,
        account=None,
    )

    assert identities == {"spec-deployment:8"}
    assert quantity == 2


def test_exit_v2_accepts_declared_legacy_asset_ee_compatibility() -> None:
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

    assert record.exit_engine_spec is not None
    assert record.exit_engine_spec.strategy_ee_spec is None


def test_exit_v2_reverse_signal_uses_common_ee_policy() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.reverse",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [],
                    "profit": [],
                    "state": [
                        {
                            "ruleId": "reverse_signal.reduce_then_close",
                            "layer": "state",
                            "type": "reverseSignal",
                            "enabled": True,
                            "params": {"policy": "close_immediately"},
                        }
                    ],
                },
            },
        }
    )

    response = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=99,
        side="long",
        signal_action="SELL",
        decision_trace_id="dt-reverse",
    )

    assert response["permitted"] is True
    assert response["action"]["type"] == "EXIT_POSITION"
    assert response["action"]["reason"] == "reverse_signal"
    assert response["source"]["layer"] == "state"
    assert response["source"]["ruleId"] == "reverse_signal.reduce_then_close"


def test_exit_v2_reverse_signal_ignore_policy_does_not_exit() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.reverse.ignore",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [],
                    "profit": [],
                    "state": [
                        {
                            "ruleId": "reverse_signal.reduce_then_close",
                            "layer": "state",
                            "type": "reverseSignal",
                            "enabled": True,
                            "params": {"policy": "ignore"},
                        }
                    ],
                },
            },
        }
    )

    response = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=100,
        market_price=99,
        side="long",
        signal_action="SELL",
        decision_trace_id="dt-reverse-ignore",
    )

    assert response["permitted"] is True
    assert response["action"]["type"] == "NO_ACTION"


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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.0},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"rr": 2},
                        },
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 0.0, "atrMultiple": 1.0},
                        }
                    ],
                },
            },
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


def test_exit_v2_uses_explicit_atr_semantics_and_preserves_opaque_rule_identity() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.legacy-mismatched-hard-stop",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [
                        {
                            "ruleId": "ee-risk-stable-17",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {
                                "mode": "atr_multiple",
                                "unit": "atr",
                                "value": 1.5,
                            },
                        }
                    ],
                    "profit": [],
                },
            },
        }
    )
    state_store = SpecEEStateStore()

    initial = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=29325.555,
        market_price=29322.5,
        atr=23.25,
        side="long",
        state_store=state_store,
    )
    crossed = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=29325.555,
        market_price=29290.5,
        atr=23.25,
        side="long",
        state_store=state_store,
    )

    assert initial["action"]["type"] == "PLACE_STOP"
    assert initial["action"]["targetPrice"] == 29290.5
    assert initial["source"]["ruleId"] == "ee-risk-stable-17"
    assert initial["explanation"]["initialRiskPoints"] == 34.875
    assert crossed["action"]["type"] == "EXIT_POSITION"
    assert crossed["action"]["targetPrice"] == 29290.5
    assert crossed["source"]["ruleId"] == "ee-risk-stable-17"


def test_exit_v2_trailing_atr_uses_canonical_atr_multiple_param() -> None:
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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.5},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"rr": 2},
                        },
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 1.0, "atrMultiple": 1.25, "riskRatio": 2.0},
                        }
                    ],
                },
            },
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
    stop_move = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=80,
        atr=10,
        side="short",
        state_store=state_store,
    )
    initial_tp = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=80,
        atr=10,
        side="short",
        state_store=state_store,
    )
    lower_stop_move = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=70,
        atr=10,
        side="short",
        state_store=state_store,
    )
    after_trail_stop = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=70,
        atr=10,
        side="short",
        state_store=state_store,
    )

    assert stop_move["action"]["type"] == "MOVE_STOP"
    assert stop_move["source"]["ruleId"] == "trailing_stop.atr"
    assert stop_move["action"]["targetPrice"] == 92.5
    assert initial_tp["action"]["type"] == "PLACE_TAKE_PROFIT"
    assert initial_tp["source"]["ruleId"] == "trailing_stop.atr"
    # Once activated, Trail ATR replaces the initial TP with latest price - ATR * 1.25 * 2.
    assert initial_tp["action"]["targetPrice"] == 55
    assert lower_stop_move["action"]["type"] == "MOVE_STOP"
    assert lower_stop_move["source"]["ruleId"] == "trailing_stop.atr"
    assert lower_stop_move["action"]["targetPrice"] == 82.5
    assert after_trail_stop["action"]["type"] == "MOVE_TAKE_PROFIT"
    assert after_trail_stop["source"]["ruleId"] == "trailing_stop.atr"
    assert after_trail_stop["action"]["targetPrice"] == 45


def test_exit_v2_trailing_atr_uses_bar_low_for_short_watermark() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.trail.bar-extreme",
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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 3.0},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 0.0, "atrMultiple": 2.0},
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()

    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=29220.0,
        market_price=29220.0,
        atr=30.0,
        side="short",
        state_store=state_store,
    )
    stop_exit = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=29220.0,
        market_price=29183.0,
        market_high=29226.0,
        market_low=29036.0,
        atr=30.0,
        side="short",
        state_store=state_store,
        market_timeframe="5m",
        is_bar_close=True,
        confirmed_timeframes=("5m",),
    )
    repeated_exit = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=29220.0,
        market_price=29100.0,
        atr=30.0,
        side="short",
        state_store=state_store,
    )

    assert stop_exit["action"]["type"] == "EXIT_POSITION"
    assert stop_exit["source"]["ruleId"] == "trailing_stop.atr"
    assert stop_exit["action"]["reason"] == "stop_crossed"
    assert stop_exit["action"]["targetPrice"] == 29096.0
    assert repeated_exit["action"]["type"] == "EXIT_POSITION"
    assert repeated_exit["action"]["reason"] == "stop_crossed"
    assert repeated_exit["action"]["targetPrice"] == 29096.0


def test_local_runtime_executes_standalone_immediate_trailing_atr_template() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.immediate.trailing",
            "enabled": True,
            "strategyEESpec": {
                "templateId": "ee_template.trail_atr_rr",
                "scope": "strategy_position",
                "runtime": {"timeframe": "5m"},
                "layers": {
                    "risk": [],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {
                                "activateAtRR": 0,
                                "atrMultiple": 1,
                                "riskRatio": 2,
                                "monotonic": True,
                                "triggerMode": "bar_close_confirmed",
                                "monitorTimeframe": "5m",
                            },
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    inputs = {
        "record": record,
        "symbol": "MNQ",
        "quantity": 1,
        "avg_cost": 100,
        "market_price": 100,
        "atr": 10,
        "side": "long",
        "state_store": state_store,
        "market_timeframe": "5m",
        "is_bar_close": True,
        "confirmed_timeframes": ("5m",),
    }

    stop = evaluate_exit_v2(**inputs)
    take_profit = evaluate_exit_v2(**inputs)

    assert stop["action"]["type"] == "PLACE_STOP"
    assert stop["action"]["targetPrice"] == 90
    assert take_profit["action"]["type"] == "PLACE_TAKE_PROFIT"
    assert take_profit["action"]["targetPrice"] == 120


def test_exit_v2_state_store_is_scoped_by_contract_identity() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.trailing.contracts",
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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.25},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 0.5, "atrMultiple": 0.5},
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()

    current_contract = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=3,
        avg_cost=30603.7475,
        market_price=30785.75,
        atr=28.392857142857142,
        side="long",
        state_store=state_store,
        local_symbol="MNQU6",
        contract_id=793356225,
    )
    old_contract = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=30333.06,
        market_price=30360.0,
        atr=28.392857142857142,
        side="long",
        state_store=state_store,
        local_symbol="MNQM6",
        contract_id=770561201,
    )
    current_contract_again = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=3,
        avg_cost=30603.7475,
        market_price=30785.75,
        atr=28.392857142857142,
        side="long",
        state_store=state_store,
        local_symbol="MNQU6",
        contract_id=793356225,
    )

    assert current_contract["source"]["ruleId"] == "trailing_stop.atr"
    assert current_contract["action"]["targetPrice"] == 30771.5
    assert old_contract["action"]["targetPrice"] != 30771.5
    assert current_contract_again["action"]["type"] == "NO_ACTION"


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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.5},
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
                            "params": {"mode": "atr_multiple", "unit": "atr", "value": 1.5},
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
                            "params": {"mode": "fixed_points", "unit": "points", "value": 10},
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


def test_exit_v2_explicit_holding_bars_override_stale_state_store_metrics() -> None:
    record = _record(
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
                            "params": {"maxHoldingBars": 8, "onlyWhenNotProfitable": True},
                        }
                    ],
                    "profit": [],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    stale_context = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=29512.69,
        side="short",
    )
    stale_context.state_metrics.holding_bars = 258
    stale_context.state_metrics.holding_seconds = 77400
    stale_context.state_metrics.mfe_points = 12.44

    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=29512.69,
        market_price=29515.75,
        side="short",
        state_store=state_store,
        holding_bars=0,
        holding_seconds=21,
    )

    assert decision["action"]["type"] == "NO_ACTION"
    assert decision["explanation"]["holdingBars"] == 0
    assert decision["explanation"]["holdingSeconds"] == 21
    assert decision["explanation"]["mfePoints"] == 0


def test_exit_v2_missing_opened_at_clears_active_stale_holding_metrics() -> None:
    record = _record(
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
                            "params": {"maxHoldingBars": 8, "onlyWhenNotProfitable": True},
                        }
                    ],
                    "profit": [],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    stale_context = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=30148.81,
        side="long",
    )
    stale_context.state = "ACTIVE"
    stale_context.state_metrics.holding_bars = 672
    stale_context.state_metrics.holding_seconds = 201600

    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=30148.81,
        market_price=30140.25,
        side="long",
        state_store=state_store,
        holding_bars=0,
        holding_seconds=None,
    )

    assert decision["action"]["type"] == "NO_ACTION"
    assert decision["explanation"]["holdingBars"] == 0
    assert decision["explanation"]["holdingSeconds"] == 0


def test_exit_v2_missing_opened_at_resets_stale_profit_state() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.giveback",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [],
                    "profit": [
                        {
                            "ruleId": "profit_giveback.percent",
                            "layer": "profit",
                            "type": "profitGiveback",
                            "enabled": True,
                            "params": {"maxGivebackPercent": 40, "minMfeAtrMultiple": 1},
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    stale_context = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        side="short",
    )
    stale_context.state_metrics.mfe_points = 50
    stale_context.state_metrics.low_watermark = 50

    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-1,
        avg_cost=100,
        market_price=90,
        atr=1,
        side="short",
        state_store=state_store,
        holding_bars=0,
        holding_seconds=None,
    )

    assert decision["action"]["type"] == "NO_ACTION"
    assert decision["explanation"]["mfePoints"] == 10


def test_exit_v2_new_opened_at_replaces_same_price_position_state() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.lifecycle",
            "enabled": True,
            "strategyEESpec": {
                "scope": "strategy_position",
                "layers": {
                    "risk": [],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 1, "atrMultiple": 1},
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    first_opened_at = "2026-07-17T06:35:01+00:00"
    second_opened_at = "2026-07-17T09:40:02+00:00"

    first = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=28706.805,
        side="long",
        position_opened_at=first_opened_at,
    )
    first.state = "ACTIVE"
    first.state_metrics.mfe_points = 513.195
    first.state_metrics.high_watermark = 29220.0

    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=28706.805,
        market_price=28706.5,
        atr=35.30357142857143,
        side="long",
        state_store=state_store,
        holding_bars=0,
        holding_seconds=0,
        position_opened_at=second_opened_at,
    )

    assert decision["action"]["type"] == "NO_ACTION"
    assert decision["explanation"]["mfePoints"] == 0
    current = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=1,
        avg_cost=28706.805,
        side="long",
        position_opened_at=second_opened_at,
    )
    assert current is not first
    assert current.position.entry_time == second_opened_at


def test_exit_v2_same_side_add_on_rebases_protection_to_account_average_cost() -> None:
    record = _record(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": "ee.add-on-average-cost",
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
                            "params": {
                                "mode": "atr_multiple",
                                "unit": "atr",
                                "value": 1.5,
                            },
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {"activateAtRR": 1, "atrMultiple": 1},
                        }
                    ],
                },
            },
        }
    )
    state_store = SpecEEStateStore()
    opened_at = "2026-08-24T03:20:00+00:00"

    evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-3,
        avg_cost=29244.50,
        market_price=29162.25,
        atr=19.5,
        side="short",
        state_store=state_store,
        position_opened_at=opened_at,
        local_symbol="MNQU6",
        contract_id=793356225,
    )
    decision = evaluate_exit_v2(
        record=record,
        symbol="MNQ",
        quantity=-4,
        avg_cost=29221.82,
        market_price=29154.25,
        atr=19.5,
        side="short",
        state_store=state_store,
        position_opened_at=opened_at,
        local_symbol="MNQU6",
        contract_id=793356225,
    )
    current = state_store.get_or_create(
        record=record,
        symbol="MNQ",
        quantity=-4,
        avg_cost=29221.82,
        side="short",
        position_opened_at=opened_at,
        local_symbol="MNQU6",
        contract_id=793356225,
    )

    assert current.position.quantity == 4
    assert current.position.entry_price == 29221.82
    assert current.risk.initial_risk_points == 29.25
    assert decision["source"]["ruleId"] == "trailing_stop.atr"
    assert decision["action"]["targetPrice"] == 29173.75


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
                            "params": {"mode": "fixed_points", "unit": "points", "value": 10},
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
