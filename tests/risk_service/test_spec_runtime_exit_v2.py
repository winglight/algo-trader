from __future__ import annotations

from src.risk_service.spec_runtime import build_spec_runtime_record, evaluate_exit_v2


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

