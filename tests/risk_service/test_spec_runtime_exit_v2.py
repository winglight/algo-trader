from __future__ import annotations

from src.risk_service.spec_runtime import SpecEEStateStore, build_spec_runtime_record, evaluate_exit_v2


def _record(exit_engine_spec: dict):
    return build_spec_runtime_record(
        {
            "workflowId": "wf-ee",
            "strategyId": "strategy-ee",
            "specHash": "hash-ee",
            "exitEngineSpec": exit_engine_spec,
        }
    )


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
