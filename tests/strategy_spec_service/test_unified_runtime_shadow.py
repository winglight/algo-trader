from __future__ import annotations

import pytest

from ati_shared_sdk.common.basket_oms import (
    create_basket_portfolio_state,
    replay_basket_oms_lifecycle,
)
from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.runtime_parity import (
    RuntimeParityArtifactV1,
    RuntimeParityShadowInputV1,
)
from ati_shared_sdk.common.portfolio_projection import project_worst_case_portfolio
from ati_shared_sdk.common.portfolio_risk import build_portfolio_risk_policy
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot
from ati_shared_sdk.common.runtime_profiles import build_runtime_model_profile_snapshot
from ati_shared_sdk.common.schemas.unified_runtime import (
    RunManifestV1,
    compute_runtime_contract_hash,
)
from ati_shared_sdk.common.single_asset_oms import create_single_asset_portfolio_state
from src.strategy_spec_service.service import StrategySpecService
from src.strategy_spec_service.unified_runtime_shadow import (
    _reconcile_paper_realized_pnl_snapshot,
    capture_paper_runtime_parity_shadow,
    paper_runtime_profile_configs,
    project_paper_single_asset_oms_parity,
)


HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
HASH_D = "d" * 64
RISK_ALLOW_TRACE_HASH = "3ac3238725d67b783f5f8e1b0ddf7c40fe26980e161ddf58c1609a6576c4e3be"
SIGNAL_NATIVE_TRACE_HASH = "4802985de48eae770841f365b4b46246057ed187545779632b59ec7cf5e812c2"
OMS_PARTIAL_REJECT_HASH = "b95d1ac992237b5ae971a8a1867f794d378e1a70c4a90998f2f2b95c63017003"
U3_PORTFOLIO_RISK_INPUT_HASH = "242c5f9335e3fac6b40860d5d2b03238798858b21fde546e8e5a6bea44c104f8"
U3_PORTFOLIO_RISK_DECISION_HASH = "efe2ccc5d0ae2a57d844b67daad23939f75daf976bd668bf9b4f8dc74b86d33e"


def _layer_map(result: dict) -> dict[str, dict]:
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    return {
        layer.layer: layer.model_dump(mode="json", by_alias=True)
        for layer in artifact.layers
    }


def _oms_intent(
    suffix: str,
    *,
    quantity: str,
    available_at: str,
    plan_hash: str = HASH_A,
    side: str = "BUY",
    reduce_only: bool = False,
) -> dict:
    return {
        "schemaVersion": "order-intent.v2",
        "intentId": f"order-intent:{suffix}",
        "commandId": f"command:{suffix}",
        "clientOrderId": f"client-order:{suffix}",
        "strategyIntentId": f"strategy-intent:{suffix}",
        "positionGroupId": "position-group:paper:mnq",
        "instrumentId": "future:MNQ:202609:CME",
        "executionTargetId": "execution-target:paper:001",
        "side": side,
        "quantityDecimal": quantity,
        "orderType": "MARKET",
        "timeInForce": "DAY",
        "reduceOnly": reduce_only,
        "riskDecisionId": f"risk-decision:{suffix}",
        "riskReservationId": f"risk-reservation:{suffix}",
        "executionPolicyId": "execution-policy:paper:001",
        "effectiveRuntimePlanHash": plan_hash,
        "eventTime": available_at,
        "availableAt": available_at,
    }


def test_paper_lifecycle_maps_to_shared_partial_reject_golden() -> None:
    initial_state = create_single_asset_portfolio_state(
        state_id="state:paper:001",
        run_id="run:paper:oms",
        deployment_id="deployment:paper:001",
        position_group_id="position-group:paper:mnq",
        instrument_id="future:MNQ:202609:CME",
        execution_target_id="execution-target:paper:001",
        event_time="2026-08-02T00:00:00Z",
    )
    projection = project_paper_single_asset_oms_parity(
        initial_state=initial_state,
        order_intents=[
            _oms_intent("second", quantity="1", available_at="2026-08-02T00:00:03Z"),
            _oms_intent("entry", quantity="2", available_at="2026-08-02T00:00:01Z"),
        ],
        orders=[
            {
                "orderId": 8,
                "adapterOrderId": "paper-order:second",
                "commandId": "command:second",
                "clientOrderId": "client-order:second",
                "status": "Rejected",
                "rejectionReason": "fixture rejection",
                "executedAt": "2026-08-02T00:00:04Z",
            },
            {
                "orderId": 7,
                "adapterOrderId": "paper-order:entry",
                "commandId": "command:entry",
                "clientOrderId": "client-order:entry",
                "status": "PartiallyFilled",
                "executedAt": "2026-08-02T00:00:01.500000Z",
            },
        ],
        fills=[
            {
                "orderId": 7,
                "fillId": "paper-execution:entry:1",
                "quantity": 1.0,
                "price": 100.25,
                "commission": 0.5,
                "timestamp": "2026-08-02T00:00:02Z",
            }
        ],
    )

    assert compute_runtime_contract_hash(projection) == OMS_PARTIAL_REJECT_HASH


def test_paper_oms_shadow_refuses_fill_without_scoped_order_identity() -> None:
    initial_state = create_single_asset_portfolio_state(
        state_id="state:paper:missing-fill-order",
        run_id="run:paper:oms",
        deployment_id="deployment:paper:001",
        position_group_id="position-group:paper:mnq",
        instrument_id="future:MNQ:202609:CME",
        execution_target_id="execution-target:paper:001",
        event_time="2026-08-02T00:00:00Z",
    )

    with pytest.raises(ValueError, match="unknown attributed order"):
        project_paper_single_asset_oms_parity(
            initial_state=initial_state,
            order_intents=[
                _oms_intent("entry", quantity="1", available_at="2026-08-02T00:00:01Z")
            ],
            orders=[
                {
                    "orderId": 7,
                    "adapterOrderId": "paper-order:entry",
                    "commandId": "command:entry",
                    "clientOrderId": "client-order:entry",
                    "status": "PartiallyFilled",
                    "executedAt": "2026-08-02T00:00:02Z",
                }
            ],
            fills=[
                {
                    "orderId": 99,
                    "fillId": "paper-execution:outside",
                    "quantity": 1,
                    "price": 100,
                    "timestamp": "2026-08-02T00:00:03Z",
                }
            ],
        )


def test_paper_capture_promotes_position_only_with_explicit_oms_intents() -> None:
    shadow_input = _shadow_input()
    plan_hash = shadow_input["effectiveRuntimePlan"]["planHash"]
    shadow_input["orderIntents"] = [
        _oms_intent(
            "second",
            quantity="1",
            available_at="2026-08-02T00:00:03Z",
            plan_hash=plan_hash,
        ),
        _oms_intent(
            "entry",
            quantity="2",
            available_at="2026-08-02T00:00:01Z",
            plan_hash=plan_hash,
        ),
    ]
    result = _capture(
        shadow_input=shadow_input,
        orders=[
            {
                "orderId": 8,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "adapterOrderId": "paper-order:second",
                "commandId": "command:second",
                "clientOrderId": "client-order:second",
                "status": "Rejected",
                "rejectionReason": "fixture rejection",
                "executedAt": "2026-08-02T00:00:04Z",
            },
            {
                "orderId": 7,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "adapterOrderId": "paper-order:entry",
                "commandId": "command:entry",
                "clientOrderId": "client-order:entry",
                "status": "PartiallyFilled",
                "orderTimestamp": "2026-08-02T00:00:01.500000Z",
                "executedAt": "2026-08-02T00:00:02Z",
            },
        ],
        fills=[
            {
                "orderId": 7,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "fillId": "paper-execution:entry:1",
                "quantity": 1,
                "price": 100.25,
                "commission": 0.5,
                "timestamp": "2026-08-02T00:00:02Z",
            }
        ],
        position_groups=[
            {
                "group_key": "group:mnq:open",
                "symbol": "MNQ",
                "status": "open",
                "net_quantity": 1,
            }
        ],
    )
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    position_layer = next(layer for layer in artifact.layers if layer.layer == "positions")

    assert position_layer.evidence_level == "native_trace"
    assert position_layer.content_hash == (
        "04b6e777bd7c7bcfd6859d9c3ee2645c9230ab01a528eb38d31a444e245dea8f"
    )


def test_paper_capture_rejects_position_snapshot_drift_from_oms() -> None:
    shadow_input = _shadow_input()
    plan_hash = shadow_input["effectiveRuntimePlan"]["planHash"]
    shadow_input["orderIntents"] = [
        _oms_intent(
            "entry",
            quantity="1",
            available_at="2026-08-02T00:00:01Z",
            plan_hash=plan_hash,
        )
    ]
    result = _capture(
        shadow_input=shadow_input,
        orders=[
            {
                "orderId": 7,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "adapterOrderId": "paper-order:entry",
                "commandId": "command:entry",
                "clientOrderId": "client-order:entry",
                "status": "Filled",
                "orderTimestamp": "2026-08-02T00:00:01.500000Z",
            }
        ],
        fills=[
            {
                "orderId": 7,
                "adapterId": "ibkr_paper",
                "fillId": "paper-execution:entry",
                "quantity": 1,
                "price": 100,
                "timestamp": "2026-08-02T00:00:02Z",
            }
        ],
        position_groups=[
            {
                "group_key": "group:mnq:drifted",
                "symbol": "MNQ",
                "net_quantity": 0,
            }
        ],
    )

    assert result["status"] == "failed"
    assert "does not reconcile with Shared OMS replay" in result["error"]["message"]


def test_paper_capture_matches_cross_runner_closed_futures_mtm_hash() -> None:
    shadow_input = _shadow_input()
    manifest_payload = dict(shadow_input["runManifest"])
    manifest_payload.pop("manifestHash", None)
    manifest_payload["datasetSnapshotIds"] = ["dataset:mnq:5m-1h-1d:001"]
    manifest_payload["portfolioModelVersion"] = "legacy-shadow.v1"
    manifest_payload["riskModelVersion"] = "legacy-shadow.v1"
    manifest = RunManifestV1.model_validate(manifest_payload).with_computed_hash()
    shadow_input["runManifest"] = manifest.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    shadow_input["markObservation"] = {
        "schemaVersion": "runtime-mark-observation.v1",
        "instrumentId": "future:MNQ:202609:CME",
        "datasetSnapshotId": "dataset:mnq:5m-1h-1d:001",
        "markPriceDecimal": "105",
        "priceMultiplierDecimal": "2",
        "eventTime": "2026-08-02T00:00:04Z",
        "availableAt": "2026-08-02T00:00:04Z",
    }
    shadow_input["fillCostObservations"] = [
        {
            "schemaVersion": "runtime-fill-cost-observation.v1",
            "commandId": "command:entry",
            "clientOrderId": "client-order:entry",
            "instrumentId": "future:MNQ:202609:CME",
            "costProfileId": "cost:paper:v1",
            "fillOrdinal": 0,
            "side": "BUY",
            "quantityDecimal": "1",
            "referencePriceDecimal": "99.75",
            "fillPriceDecimal": "100",
            "priceMultiplierDecimal": "2",
            "benchmarkType": "model_reference",
            "marketImpactCostDecimal": "0",
            "eventTime": "2026-08-02T00:00:02Z",
            "availableAt": "2026-08-02T00:00:02Z",
        },
        {
            "schemaVersion": "runtime-fill-cost-observation.v1",
            "commandId": "command:exit",
            "clientOrderId": "client-order:exit",
            "instrumentId": "future:MNQ:202609:CME",
            "costProfileId": "cost:paper:v1",
            "fillOrdinal": 0,
            "side": "SELL",
            "quantityDecimal": "1",
            "referencePriceDecimal": "105.25",
            "fillPriceDecimal": "105",
            "priceMultiplierDecimal": "2",
            "benchmarkType": "model_reference",
            "marketImpactCostDecimal": "0",
            "eventTime": "2026-08-02T00:00:04Z",
            "availableAt": "2026-08-02T00:00:04Z",
        },
    ]
    shadow_input["expectedFeatureNodes"] = [
        {"nodeId": "features_5m", "nodeType": "feature.indicator_pack"},
        {"nodeId": "features_1h", "nodeType": "feature.indicator_pack"},
    ]
    plan_hash = shadow_input["effectiveRuntimePlan"]["planHash"]
    shadow_input["orderIntents"] = [
        _oms_intent(
            "entry",
            quantity="1",
            available_at="2026-08-02T00:00:01Z",
            plan_hash=plan_hash,
        ),
        _oms_intent(
            "exit",
            quantity="1",
            available_at="2026-08-02T00:00:03Z",
            plan_hash=plan_hash,
            side="SELL",
            reduce_only=True,
        ),
    ]
    result = _capture(
        shadow_input=shadow_input,
        runtime_events=[
            {
                "id": 1,
                "event_name": "runtime.parity.feature_completed",
                "payload": {
                    "featureTrace": {
                        "nodeId": "features_5m",
                        "nodeType": "feature.indicator_pack",
                        "output": {
                            "timeframe": "5m",
                            "data": [
                                {
                                    "timestamp": "2026-08-01T14:30:00Z",
                                    "rsi": 50.0,
                                }
                            ],
                        },
                    }
                },
            },
            {
                "id": 2,
                "event_name": "runtime.parity.feature_completed",
                "payload": {
                    "featureTrace": {
                        "nodeId": "features_1h",
                        "nodeType": "feature.indicator_pack",
                        "output": {
                            "timeframe": "1h",
                            "data": [
                                {
                                    "timestamp": "2026-08-01T14:00:00Z",
                                    "rsi": 55,
                                }
                            ],
                        },
                    }
                },
            },
            {
                "id": 3,
                "event_name": "runtime.parity.cycle_completed",
                "payload": {
                    "schemaVersion": "paper-runtime-parity-cycle.v1",
                    "signalTrace": [
                        {
                            "timestamp": "2026-08-01T14:30:00Z",
                            "symbol": "MNQ",
                            "timeframe": "1h",
                            "action": "BUY",
                            "score": 0.75,
                        }
                    ],
                    "riskDecisionTrace": [
                        {
                            "timestamp": "2026-08-02T00:02:01Z",
                            "symbol": "MNQ",
                            "side": "BUY",
                            "decision": "ALLOW",
                            "reasons": [],
                            "ruleResults": [
                                {
                                    "ruleId": "max_position",
                                    "decision": "ALLOW",
                                }
                            ],
                            "signal": {"quantity": 1},
                        }
                    ],
                },
            },
        ],
        signal_events=[],
        risk_events=[],
        orders=[
            {
                "orderId": 7,
                "adapterId": "ibkr_paper",
                "adapterOrderId": "paper-order:entry",
                "commandId": "command:entry",
                "clientOrderId": "client-order:entry",
                "status": "Filled",
                "orderTimestamp": "2026-08-02T00:00:01.500000Z",
                "executedAt": "2026-08-02T00:00:02Z",
            },
            {
                "orderId": 8,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "adapterOrderId": "paper-order:exit",
                "commandId": "command:exit",
                "clientOrderId": "client-order:exit",
                "status": "Filled",
                "orderTimestamp": "2026-08-02T00:00:03.500000Z",
                "executedAt": "2026-08-02T00:00:04Z",
            },
        ],
        fills=[
            {
                "orderId": 7,
                "adapterId": "ibkr_paper",
                "fillId": "paper-execution:entry",
                "quantity": 1,
                "price": 100,
                "commission": 0.62,
                "priceMultiplier": 2,
                "timestamp": "2026-08-02T00:00:02Z",
            },
            {
                "orderId": 8,
                "adapterId": "ibkr_paper",
                "fillId": "paper-execution:exit",
                "quantity": 1,
                "price": 105,
                "commission": 0.62,
                "priceMultiplier": 2,
                "timestamp": "2026-08-02T00:00:04Z",
            },
        ],
        position_groups=[
            {
                "group_key": "group:mnq:closed",
                "symbol": "MNQ",
                "status": "closed",
                "net_quantity": 0,
                "realized_pnl": 10,
                "unrealized_pnl": 0,
            }
        ],
    )
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    assert artifact.parity_input_hash == (
        "fa07dfd9e6c5f7f9b81c81434d68592f8851fa9a054e0e134a93b24991baf7b6"
    )
    order_layer = next(layer for layer in artifact.layers if layer.layer == "orders")
    fill_layer = next(layer for layer in artifact.layers if layer.layer == "fills")
    position_layer = next(layer for layer in artifact.layers if layer.layer == "positions")
    pnl_layer = next(layer for layer in artifact.layers if layer.layer == "pnl")

    assert all(layer.evidence_level == "native_trace" for layer in artifact.layers)
    assert _layer_map(result)["features"]["contentHash"] == (
        "53144c71a33be49700800b5b4f1319cb52d75c3a9883ac70f9c22bb24d716bfe"
    )
    assert _layer_map(result)["signals"]["contentHash"] == SIGNAL_NATIVE_TRACE_HASH
    assert _layer_map(result)["riskDecisions"]["contentHash"] == RISK_ALLOW_TRACE_HASH
    assert order_layer.evidence_level == "native_trace"
    assert order_layer.content_hash == (
        "adc28bbc75723f5a694cab2a5605b132200b068746ad1fe3633bf4d73f54f1dc"
    )
    assert fill_layer.evidence_level == "native_trace"
    assert fill_layer.content_hash == (
        "4f7ac95cecdd031b76f21a3a940367b2116e25bb1865c282f252e152634cc884"
    )
    assert position_layer.evidence_level == "native_trace"
    assert position_layer.content_hash == (
        "814406a95eb5a4d909f0b45682530d878d15e17d4b35090f5dfbaee59ee484b2"
    )
    assert pnl_layer.evidence_level == "native_trace"
    assert pnl_layer.content_hash == (
        "737c8fedee04a500599d0af5a0191faaad40ecb3d433390aada1fae3540427e4"
    )


def test_paper_system_exit_uses_entry_order_link_and_ignores_broker_ids() -> None:
    shadow_input = _shadow_input()
    plan_hash = shadow_input["effectiveRuntimePlan"]["planHash"]
    entry_intent = _oms_intent(
        "entry",
        quantity="1",
        available_at="2026-08-02T00:00:01Z",
        plan_hash=plan_hash,
    )
    shadow_input["orderIntents"] = [entry_intent]

    def capture(entry_command: str, exit_command: str) -> dict:
        return _capture(
            shadow_input=shadow_input,
            orders=[
                {
                    "orderId": 7,
                    "symbol": "MNQ",
                    "adapterId": "ibkr_paper",
                    "commandId": entry_command,
                    "clientOrderId": f"{entry_command}:client",
                    "adapterOrderId": f"broker:{entry_command}",
                    "status": "Filled",
                    "quantity": 1,
                    "orderTimestamp": "2026-08-02T00:00:01.500000Z",
                    "runtimeV2Identity": {
                        key: entry_intent[key]
                        for key in (
                            "intentId",
                            "commandId",
                            "clientOrderId",
                            "strategyIntentId",
                        )
                    },
                },
                {
                    "orderId": 8,
                    "symbol": "MNQ",
                    "adapterId": "ibkr_paper",
                    "commandId": exit_command,
                    "clientOrderId": f"{exit_command}:client",
                    "adapterOrderId": f"broker:{exit_command}",
                    "status": "Filled",
                    "quantity": 1,
                    "positionEffect": "CLOSE",
                    "eeRuleId": "hard-stop",
                    "runtimeExitTriggerType": "exit_engine",
                    "runtimeExitTriggerId": "hard-stop:EXIT_POSITION",
                    "entryOrderLinks": [{"order_id": "7", "quantity": 1}],
                    "orderTimestamp": "2026-08-02T00:00:03.500000Z",
                },
            ],
            fills=[
                {
                    "orderId": 7,
                    "adapterId": "ibkr_paper",
                    "fillId": "paper-execution:entry",
                    "quantity": 1,
                    "price": 100,
                    "commission": 0.62,
                    "priceMultiplier": 2,
                    "timestamp": "2026-08-02T00:00:02Z",
                },
                {
                    "orderId": 8,
                    "adapterId": "ibkr_paper",
                    "fillId": "paper-execution:exit",
                    "quantity": 1,
                    "price": 105,
                    "commission": 0.62,
                    "priceMultiplier": 2,
                    "timestamp": "2026-08-02T00:00:04Z",
                },
            ],
            position_groups=[
                {
                    "group_key": "group:mnq:closed",
                    "symbol": "MNQ",
                    "status": "closed",
                    "net_quantity": 0,
                    "realized_pnl": 10,
                }
            ],
        )

    first = capture("legacy-entry:a", "risk-exit:a")
    second = capture("legacy-entry:b", "risk-exit:b")
    assert first["status"] == "captured", first.get("error")
    assert second["status"] == "captured", second.get("error")
    first_layers = _layer_map(first)
    second_layers = _layer_map(second)

    assert first_layers["orders"]["evidenceLevel"] == "native_trace"
    assert first_layers["positions"]["evidenceLevel"] == "native_trace"
    assert first_layers["orders"]["contentHash"] == second_layers["orders"]["contentHash"]
    assert first_layers["positions"]["contentHash"] == second_layers["positions"]["contentHash"]
    assert first_layers["orders"]["contentHash"] == (
        "8e4058413eaf07bd92084ce69fe58ca97fdfff9b563548c973d8d73846606a2b"
    )
    assert first_layers["positions"]["contentHash"] == (
        "5e3642c55353c0ef186580fd1cda5c6b239012dccfe152725400ed6f5ca23c43"
    )


def test_paper_system_exit_refuses_missing_entry_order_link() -> None:
    shadow_input = _shadow_input()
    plan_hash = shadow_input["effectiveRuntimePlan"]["planHash"]
    shadow_input["orderIntents"] = [
        _oms_intent(
            "entry",
            quantity="1",
            available_at="2026-08-02T00:00:01Z",
            plan_hash=plan_hash,
        )
    ]
    result = _capture(
        shadow_input=shadow_input,
        orders=[
            {
                "orderId": 8,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "commandId": "risk-exit:a",
                "clientOrderId": "risk-exit:a:client",
                "status": "Filled",
                "quantity": 1,
                "runtimeExitTriggerType": "exit_engine",
                "runtimeExitTriggerId": "hard-stop:EXIT_POSITION",
                "orderTimestamp": "2026-08-02T00:00:03.500000Z",
            }
        ],
        fills=[],
        position_groups=[],
    )

    assert result["status"] == "failed"
    assert "one explicit entry order link" in result["error"]["message"]


def test_paper_realized_pnl_snapshot_drift_fails_closed() -> None:
    with pytest.raises(ValueError, match="realized PnL does not reconcile"):
        _reconcile_paper_realized_pnl_snapshot(
            oms_pnl_projection={"grossRealizedPnlDecimal": "10"},
            position_groups=[{"realized_pnl": 9.99}],
        )


def _shadow_input(
    *,
    deployment_id: int = 42,
    run_id: str = "paper-run:001",
    profile_configs: dict | None = None,
    basket: bool = False,
) -> dict:
    policy_types = (
        "strategy_risk",
        "account_risk",
        "asset_risk",
        "strategy_exit",
        "asset_exit",
        "account_execution",
        "execution_quality",
        "simulation_environment",
    )
    profile_ids = {
        "fee": "fee:ibkr:v1",
        "cost": "cost:paper:v1",
        "fill": "fill:ibkr-paper:v1",
        "execution": "execution:ibkr-paper:v1",
    }
    profile_snapshots = (
        [
            build_runtime_model_profile_snapshot(
                kind=kind,
                profile_id=profile_ids[kind],
                version="1",
                config=config,
            )
            for kind, config in profile_configs.items()
        ]
        if profile_configs is not None
        else []
    )
    profile_refs = (
        [snapshot.to_ref() for snapshot in profile_snapshots]
        if profile_snapshots
        else [
            {
                "kind": "fee",
                "profileId": "fee:ibkr:v1",
                "version": "1",
                "contentHash": HASH_A,
            },
            {
                "kind": "cost",
                "profileId": "cost:paper:v1",
                "version": "1",
                "contentHash": HASH_B,
            },
            {
                "kind": "fill",
                "profileId": "fill:ibkr-paper:v1",
                "version": "1",
                "contentHash": HASH_C,
            },
            {
                "kind": "execution",
                "profileId": "execution:ibkr-paper:v1",
                "version": "1",
                "contentHash": HASH_D,
            },
        ]
    )
    instruments = [
        {
            "schemaVersion": "instrument.v1",
            "instrumentId": "future:MNQ:202609:CME",
            "assetClass": "FUTURE",
            "displaySymbol": "MNQU6",
            "rootSymbol": "MNQ",
            "venue": "CME",
            "quoteCurrency": "USD",
            "settlementCurrency": "USD",
            "expiry": "2026-09-18",
            "contractMultiplier": "2",
            "tickSize": "0.25",
            "quantityStep": "1",
            "minimumQuantity": "1",
            "tradingCalendarId": "CME_EQUITY_INDEX",
            "valuationPolicyId": "future.usd.v1",
            "metadataVersion": 4,
        }
    ]
    binding_snapshots = [
        {
            "schemaVersion": "instrument-binding-snapshot.v1",
            "bindingId": "binding:mnq:paper:v1",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "marketDataTargetId": "market-data-target:local:001",
            "adapterId": "ibkr_paper",
            "brokerSymbol": "MNQU6",
            "metadataVersion": 4,
            "capabilityHash": HASH_C,
            "resolvedAt": "2026-08-02T00:00:00Z",
        }
    ]
    if basket:
        instruments.append(
            {
                **instruments[0],
                "instrumentId": "future:MES:202609:CME",
                "displaySymbol": "MESU6",
                "rootSymbol": "MES",
                "contractMultiplier": "5",
            }
        )
        binding_snapshots.append(
            {
                **binding_snapshots[0],
                "bindingId": "binding:mes:paper:v1",
                "instrumentId": "future:MES:202609:CME",
                "brokerSymbol": "MESU6",
            }
        )
    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(
            {
                "schemaVersion": "effective-runtime-plan-compile-request.v1",
                "planId": "runtime-plan:paper:001",
                "environment": "paper",
                "workflowId": "workflow:mtf",
                "workflowVersion": 3,
                "strategySpecHash": HASH_A,
                "deploymentId": f"spec-deployment:{deployment_id}",
                "accountId": "account:paper:001",
                "deploymentBindingHash": HASH_B,
                "instruments": instruments,
                "bindingSnapshots": binding_snapshots,
                "policyRefs": [
                    {
                        "policyType": policy_type,
                        "policyId": f"policy:{policy_type}:001",
                        "version": "1",
                        "contentHash": HASH_A,
                    }
                    for policy_type in policy_types
                ],
                "profileRefs": profile_refs,
                "compiledAt": "2026-08-02T00:00:00Z",
            }
        )
    )
    manifest = RunManifestV1.model_validate(
        {
            "schemaVersion": "run-manifest.v1",
            "runId": run_id,
            "environment": "paper",
            "clockMode": "wall_clock",
            "randomSeed": 7,
            "workflowId": "workflow:mtf",
            "workflowVersion": 3,
            "strategySpecHash": HASH_A,
            "workflowEngineVersion": "workflow-engine.v1",
            "nodeRegistryVersion": "node-registry.v1",
            "datasetSnapshotIds": (
                ["dataset:paper:mnq:5m-1h-1d:001", "dataset:paper:mes:5m:001"]
                if basket
                else ["dataset:paper:mnq:5m-1h-1d:001"]
            ),
            "effectiveRuntimePlanId": plan.plan_id,
            "effectiveRuntimePlanHash": plan.plan_hash,
            "portfolioModelVersion": "legacy-paper-shadow.v1",
            "riskModelVersion": "risk-service.v1",
            "feeProfileRef": "fee:ibkr:v1",
            "costModelVersion": "cost:paper:v1",
            "fillModelVersion": "fill:ibkr-paper:v1",
            "executionModelVersion": "execution:ibkr-paper:v1",
            "instrumentMetadataVersions": {
                item["instrumentId"]: item["metadataVersion"] for item in instruments
            },
            "codeCommits": {"algo-trader": "1" * 40, "ati-shared-sdk": "2" * 40},
            "sharedSdkProtocolFingerprint": HASH_D,
            "createdAt": "2026-08-02T00:00:00Z",
        }
    ).with_computed_hash()
    result = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
    }
    if profile_snapshots:
        result["profileSnapshots"] = [
            snapshot.model_dump(mode="json", by_alias=True, exclude_none=True)
            for snapshot in profile_snapshots
        ]
    if basket:
        instrument_ids = [item["instrumentId"] for item in instruments]
        result["instrumentRefs"] = instruments
        result["multiAssetDataPlan"] = {
            "schemaVersion": "multi-asset-data-plan.v2",
            "executionMode": "basket",
            "universe": {
                "schemaVersion": "strategy-universe.v2",
                "observationUniverse": instrument_ids,
                "decisionUniverse": instrument_ids,
                "executionUniverse": instrument_ids,
            },
            "subscriptions": [
                {
                    "schemaVersion": "market-data-subscription.v2",
                    "subscriptionId": f"bars:{symbol.lower()}:5m",
                    "instrumentId": instrument_id,
                    "role": "primary" if symbol == "MNQ" else "tradable",
                    "dataType": "bars",
                    "timeframe": "5m",
                    "priceField": "trade",
                    "calendarId": "CME_EQUITY_INDEX",
                    "realtimeRequired": True,
                    "freshnessLimit": "10m",
                    "alignmentPolicy": "primary_clock",
                }
                for symbol, instrument_id in zip(("MNQ", "MES"), instrument_ids)
            ],
        }
        strategy_intent = {
            "schemaVersion": "strategy-intent.v2",
            "strategyIntentId": "strategy-intent:paper-basket:001",
            "workflowId": "workflow:mtf",
            "deploymentId": f"spec-deployment:{deployment_id}",
            "operation": "ENTER",
            "positionGroupId": "position-group:paper-basket:001",
            "targets": [
                {
                    "instrumentId": "future:MNQ:202609:CME",
                    "targetQuantityDecimal": "1",
                    "reason": "long",
                },
                {
                    "instrumentId": "future:MES:202609:CME",
                    "targetQuantityDecimal": "2",
                    "reason": "short",
                },
            ],
            "groupPolicy": {"coordinated": True, "failurePolicy": "unwind"},
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:00Z",
        }
        result["basketStrategyIntent"] = strategy_intent

        def order(
            leg: str,
            phase: str,
            instrument_id: str,
            side: str,
            quantity: str,
        ) -> dict:
            return {
                "schemaVersion": "order-intent.v2",
                "intentId": f"order-intent:{leg}:{phase}",
                "commandId": f"command:{leg}:{phase}",
                "clientOrderId": f"client-order:{leg}:{phase}",
                "strategyIntentId": strategy_intent["strategyIntentId"],
                "positionGroupId": strategy_intent["positionGroupId"],
                "legId": f"leg:{leg}",
                "instrumentId": instrument_id,
                "executionTargetId": "execution-target:paper:001",
                "side": side,
                "quantityDecimal": quantity,
                "orderType": "MARKET",
                "timeInForce": "DAY",
                "reduceOnly": phase == "exit",
                "riskDecisionId": f"risk-decision:{leg}:{phase}",
                "executionPolicyId": "execution-policy:paper-basket:001",
                "effectiveRuntimePlanHash": plan.plan_hash,
                "eventTime": (
                    "2026-08-02T00:01:00Z"
                    if phase == "exit"
                    else "2026-08-02T00:00:00Z"
                ),
                "availableAt": (
                    "2026-08-02T00:01:00Z"
                    if phase == "exit"
                    else "2026-08-02T00:00:00Z"
                ),
            }

        orders = [
            order("mnq", "entry", instrument_ids[0], "BUY", "1"),
            order("mes", "entry", instrument_ids[1], "SELL", "2"),
            order("mnq", "exit", instrument_ids[0], "SELL", "1"),
            order("mes", "exit", instrument_ids[1], "BUY", "2"),
        ]
        result["orderIntents"] = orders
        rows = (
            (orders[0], "1", "20000", "2", "2026-08-02T00:00:01Z"),
            (orders[1], "2", "6000", "5", "2026-08-02T00:00:02Z"),
            (orders[2], "1", "20010", "2", "2026-08-02T00:01:01Z"),
            (orders[3], "2", "5995", "5", "2026-08-02T00:01:02Z"),
        )
        result["basketOmsEvents"] = [
            {
                "schemaVersion": "basket-oms-event.v1",
                "eventId": f"event:{item['intentId']}:fill",
                "eventType": "FILL",
                "commandId": item["commandId"],
                "clientOrderId": item["clientOrderId"],
                "quantityDecimal": quantity,
                "priceDecimal": price,
                "feeDecimal": "1",
                "priceMultiplierDecimal": multiplier,
                "eventTime": timestamp,
                "availableAt": timestamp,
            }
            for item, quantity, price, multiplier, timestamp in rows
        ]
    return result


def _capture(**overrides):
    payload = {
        "deployment_id": 42,
        "run_id": "paper-run:001",
        "adapter_id": "ibkr_paper",
        "adapter_environment": "PAPER",
        "shadow_input": _shadow_input(),
        "runtime_events": [
            {
                "event_name": "workflow.node_completed",
                "trace_type": "workflow_node",
                "trace_id": "feature:001",
                "payload": {"nodeType": "feature.indicator_pack", "timeframe": "1h"},
                "occurred_at": "2026-08-02T00:01:00Z",
            }
        ],
        "signal_events": [
            {
                "event_name": "signal.generated",
                "trace_id": "signal:001",
                "payload": {"action": "BUY", "timeframe": "1h"},
                "occurred_at": "2026-08-02T00:02:00Z",
            }
        ],
        "risk_events": [
            {
                "event_name": "risk.checked",
                "trace_id": "risk:001",
                "payload": {"riskDecision": "ALLOW"},
                "occurred_at": "2026-08-02T00:02:01Z",
            }
        ],
        "orders": [
            {
                "orderId": 7,
                "symbol": "MNQ",
                "adapterId": "ibkr_paper",
                "side": "BUY",
                "status": "Filled",
                "quantity": 1.0,
                "filledQuantity": 1.0,
                "avgFillPrice": 20000.25,
                "realizedPnl": 12.5,
                "intentId": "intent:001",
                "executedAt": "2026-08-02T00:02:02Z",
            }
        ],
        "fills": [
            {
                "orderId": 7,
                "adapterId": "ibkr_paper",
                "fillId": "execution:paper:001",
                "timestamp": "2026-08-02T00:02:02Z",
                "quantity": 1.0,
                "price": 20000.25,
                "commission": 0.5,
            }
        ],
        "position_groups": [
            {
                "group_key": "group:mnq:001",
                "symbol": "MNQ",
                "status": "closed",
                "net_quantity": 0.0,
                "realized_pnl": 12.5,
                "unrealized_pnl": 0.0,
            }
        ],
        "captured_at": "2026-08-02T00:10:00Z",
    }
    payload.update(overrides)
    return capture_paper_runtime_parity_shadow(**payload)


def test_paper_capture_uses_exact_u3_portfolio_risk_shadow_bundle() -> None:
    result = _capture(
        shadow_input=_with_u3_portfolio_risk_bundle(_shadow_input()),
    )

    assert result["status"] == "captured"
    assert result["artifact"]["portfolioRiskInputHash"] == U3_PORTFOLIO_RISK_INPUT_HASH
    layers = {item["layer"]: item for item in result["artifact"]["layers"]}
    assert layers["riskDecisions"]["evidenceLevel"] == "exact"
    assert layers["riskDecisions"]["itemCount"] == 1
    assert layers["riskDecisions"]["contentHash"] == U3_PORTFOLIO_RISK_DECISION_HASH


def _paper_capabilities() -> dict:
    return {
        "environment": "PAPER",
        "asset_classes": ["STK", "FUT"],
        "order_types": ["MKT", "LMT", "STP", "STP LMT"],
        "time_in_force": ["DAY", "GTC"],
        "supports_partial_fills": True,
    }


def _with_u3_portfolio_risk_bundle(shadow: dict) -> dict:
    snapshot = build_portfolio_state_snapshot(
        snapshot_id="portfolio-snapshot:runner-parity:1",
        state_version=1,
        account_id="account:runner-parity:1",
        base_currency="USD",
        cash="100000",
        equity="100000",
        buying_power="200000",
        margin_used="0",
        physical_positions=[],
        strategy_allocations=[],
        position_groups=[],
        as_of="2026-08-02T00:00:00Z",
        available_at="2026-08-02T00:00:01Z",
    )
    projection = project_worst_case_portfolio(
        projection_id="projection:runner-parity:1",
        snapshot=snapshot,
        requested_exposures=[
            {
                "schemaVersion": "portfolio-requested-exposure.v1",
                "requestId": "request:runner-parity:1",
                "strategyIntentId": "strategy-intent:runner-parity:1",
                "deploymentId": "deployment:runner-parity:1",
                "positionGroupId": "position-group:runner-parity:1",
                "instrumentId": "future:MNQ:202609:CME",
                "side": "BUY",
                "quantityDecimal": "1",
                "worstCasePriceDecimal": "100",
                "priceMultiplierDecimal": "1",
                "marginRequirementDecimal": "10",
                "reduceOnly": False,
            }
        ],
    )
    policy = build_portfolio_risk_policy(
        policy_id="portfolio-risk:runner-parity:1",
        version="1",
        rules=[
            {
                "schemaVersion": "portfolio-risk-rule.v1",
                "ruleId": "rule:runner-parity:gross",
                "ruleType": "max_gross_exposure",
                "subjectScope": "account_portfolio",
                "phase": "pre_trade",
                "action": "block",
                "params": {"limitDecimal": "50"},
                "sourcePolicyId": "portfolio-risk:runner-parity:1",
                "sourcePolicyVersion": "1",
            }
        ],
    )
    shadow.update(
        portfolioStateSnapshot=snapshot.model_dump(mode="json", by_alias=True),
        projectedPortfolio=projection.model_dump(mode="json", by_alias=True),
        portfolioRiskPolicy=policy.model_dump(mode="json", by_alias=True),
        portfolioRiskSubject={
            "schemaVersion": "risk-subject-ref.v1",
            "subjectScope": "account_portfolio",
            "subjectId": "account-portfolio:runner-parity:1",
            "accountId": "account:runner-parity:1",
        },
        portfolioRiskPhase="pre_trade",
    )
    return shadow


def test_paper_basket_capture_reconciles_persisted_group_and_emits_native_layers() -> None:
    shadow = _shadow_input(basket=True)
    parsed = RuntimeParityShadowInputV1.model_validate(shadow)
    assert parsed.basket_strategy_intent is not None
    initial = create_basket_portfolio_state(
        state_id="paper-run:001:basket-shadow",
        run_id="paper-run:001",
        strategy_intent=parsed.basket_strategy_intent,
        order_intents=parsed.order_intents,
    )
    final = replay_basket_oms_lifecycle(initial, parsed.basket_oms_events)

    result = capture_paper_runtime_parity_shadow(
        deployment_id=42,
        run_id="paper-run:001",
        adapter_id="ibkr_paper",
        adapter_environment="PAPER",
        shadow_input=shadow,
        runtime_events=[],
        signal_events=[],
        risk_events=[],
        orders=[],
        fills=[],
        position_groups=[
            {
                "group_key": "u2basket:fixture",
                "status": "closed",
                "metadata": {
                    "groupType": "basket",
                    "basketPortfolioState": final.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                },
            }
        ],
        captured_at="2026-08-02T00:02:00Z",
    )

    assert result["status"] == "captured", result
    layers = _layer_map(result)
    assert layers["orders"]["evidenceLevel"] == "native_trace"
    assert layers["fills"]["evidenceLevel"] == "native_trace"
    assert layers["positions"]["evidenceLevel"] == "native_trace"
    assert layers["pnl"]["evidenceLevel"] == "native_trace"


def test_paper_capture_is_read_only_and_reports_current_evidence_gaps() -> None:
    result = _capture()
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    levels = {item.layer: item.evidence_level for item in artifact.layers}

    assert result["status"] == "captured"
    assert result["authorityMode"] == "shadow"
    assert artifact.artifact_hash == artifact.compute_artifact_hash()
    assert levels == {
        "features": "triggered_only",
        "signals": "triggered_only",
        "riskDecisions": "triggered_only",
        "orders": "projection",
        "fills": "native_trace",
        "positions": "aggregate_only",
        "pnl": "aggregate_only",
    }


def test_paper_profile_snapshots_match_only_authoritative_runtime_ownership() -> None:
    capabilities = _paper_capabilities()
    configs = paper_runtime_profile_configs(
        adapter_id="ibkr_paper",
        adapter_environment="PAPER",
        adapter_capabilities=capabilities,
    )
    assert configs["cost"] == {
        "marketImpactEvidence": "missing",
        "slippageEvidence": "missing",
    }
    shadow_input = _shadow_input(profile_configs=configs)

    matching = _capture(
        shadow_input=shadow_input,
        adapter_capabilities=capabilities,
    )
    drifted = _capture(
        shadow_input=shadow_input,
        adapter_capabilities={**capabilities, "supports_partial_fills": False},
    )
    missing = _capture(shadow_input=shadow_input)

    assert matching["status"] == "captured"
    assert drifted["status"] == "failed"
    assert "execution profile config does not match" in drifted["error"]["message"]
    assert missing["status"] == "failed"
    assert "require broker capability evidence" in missing["error"]["message"]


def test_strategy_spec_entry_attaches_v2_identity_only_by_explicit_strategy_id() -> None:
    deployment = {
        "runtime_override": {
            "unifiedRuntimeShadow": {
                "orderIntents": [
                    {
                        "intentId": "order-intent:entry",
                        "commandId": "command:entry",
                        "clientOrderId": "client-order:entry",
                        "strategyIntentId": "signal:entry",
                        "reduceOnly": False,
                    }
                ]
            }
        }
    }

    identity = StrategySpecService._resolve_runtime_v2_order_identity(
        deployment,
        strategy_intent_ids=("signal:entry",),
    )

    assert identity == {
        "intentId": "order-intent:entry",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "strategyIntentId": "signal:entry",
    }
    assert (
        StrategySpecService._resolve_runtime_v2_order_identity(
            deployment,
            strategy_intent_ids=("signal:other",),
        )
        is None
    )


def test_paper_capture_promotes_complete_explicit_feature_trace() -> None:
    shadow_input = _shadow_input()
    shadow_input["expectedFeatureNodes"] = [
        {"nodeId": "features_5m", "nodeType": "feature.indicator_pack"},
        {"nodeId": "features_1h", "nodeType": "feature.indicator_pack"},
    ]
    result = _capture(
        shadow_input=shadow_input,
        runtime_events=[
            {
                "event_name": "workflow.node_completed",
                "payload": {
                    "nodeId": "features_5m",
                    "nodeType": "feature.indicator_pack",
                    "featureTrace": {
                        "nodeId": "features_5m",
                        "nodeType": "feature.indicator_pack",
                        "output": {
                            "timeframe": "5m",
                            "data": [
                                {
                                    "timestamp": "2026-08-01T14:30:00Z",
                                    "rsi": 50.0,
                                }
                            ],
                        },
                    },
                },
            },
            {
                "event_name": "workflow.node_completed",
                "payload": {
                    "nodeId": "features_1h",
                    "nodeType": "feature.indicator_pack",
                    "featureTrace": {
                        "nodeId": "features_1h",
                        "nodeType": "feature.indicator_pack",
                        "output": {
                            "timeframe": "1h",
                            "data": [
                                {
                                    "timestamp": "2026-08-01T14:00:00Z",
                                    "rsi": 55,
                                }
                            ],
                        },
                    },
                },
            }
        ],
    )
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    feature_layer = next(layer for layer in artifact.layers if layer.layer == "features")

    assert feature_layer.evidence_level == "native_trace"
    assert feature_layer.content_hash == (
        "53144c71a33be49700800b5b4f1319cb52d75c3a9883ac70f9c22bb24d716bfe"
    )

    shadow_input["expectedFeatureNodes"].append(
        {"nodeId": "features_1d", "nodeType": "feature.indicator_pack"}
    )
    failed = _capture(shadow_input=shadow_input, runtime_events=[])
    assert failed["status"] == "failed"
    assert "every expected feature node" in failed["error"]["message"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"adapter_environment": "LIVE"}, "requires an explicitly reported PAPER"),
        ({"adapter_id": "other_paper"}, "absent from EffectiveRuntimePlan"),
        ({"run_id": "paper-run:other"}, "runId does not match"),
        ({"deployment_id": 99}, "deploymentId must be spec-deployment:99"),
    ],
)
def test_paper_capture_fails_closed_for_wrong_runtime_identity(overrides, message) -> None:
    result = _capture(**overrides)

    assert result["status"] == "failed"
    assert message in result["error"]["message"]


def test_paper_capture_rejects_order_evidence_without_adapter_attribution() -> None:
    result = _capture(
        orders=[{"symbol": "MNQ", "status": "Filled", "filledQuantity": 1.0}],
        fills=[],
    )

    assert result["status"] == "failed"
    assert "missing adapterId" in result["error"]["message"]


def test_paper_capture_rejects_fill_outside_scoped_orders() -> None:
    result = _capture(
        fills=[
            {
                "orderId": 99,
                "adapterId": "ibkr_paper",
                "fillId": "execution:paper:outside",
                "timestamp": "2026-08-02T00:02:02Z",
                "quantity": 1,
                "price": 20000.25,
            }
        ]
    )

    assert result["status"] == "failed"
    assert "outside the deployment scope" in result["error"]["message"]


def test_paper_capture_rejects_duplicate_adapter_execution_identity() -> None:
    duplicate = {
        "orderId": 7,
        "adapterId": "ibkr_paper",
        "fillId": "execution:paper:duplicate",
        "timestamp": "2026-08-02T00:02:02Z",
        "quantity": 1,
        "price": 20000.25,
    }

    result = _capture(fills=[duplicate, {**duplicate, "price": 20001.0}])

    assert result["status"] == "failed"
    assert "duplicate adapter execution identity" in result["error"]["message"]


def test_paper_capture_does_not_infer_fills_from_filled_order_summary() -> None:
    result = _capture(fills=[])
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    fill_layer = next(layer for layer in artifact.layers if layer.layer == "fills")

    assert fill_layer.evidence_level == "missing"
    assert fill_layer.content_hash is None


def test_paper_capture_hash_is_stable_across_read_times() -> None:
    first = _capture()
    second = _capture(captured_at="2026-08-02T00:20:00Z")

    assert first["artifact"]["artifactHash"] == second["artifact"]["artifactHash"]


def test_paper_cycle_seal_promotes_complete_signal_and_risk_traces() -> None:
    signal_trace = [
        {
            "timestamp": "2026-08-01T14:30:00Z",
            "symbol": "MNQ",
            "timeframe": "1h",
            "action": "BUY",
            "score": "0.75",
        }
    ]
    risk_trace = [
        {
            "decision": "ALLOW",
            "timestamp": "2026-08-02T00:02:01Z",
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": "1",
            "reasons": [],
            "ruleResults": [],
        }
    ]
    result = _capture(
        runtime_events=[
            {
                "id": 9,
                "event_name": "runtime.parity.cycle_completed",
                "payload": {
                    "schemaVersion": "paper-runtime-parity-cycle.v1",
                    "workflowId": "workflow:paper:001",
                    "trigger": {"timestamp": "2026-08-02T00:02:01Z"},
                    "signalTrace": signal_trace,
                    "riskDecisionTrace": risk_trace,
                },
            }
        ],
        signal_events=[{"payload": {"action": "SELL"}}],
        risk_events=[{"payload": {"riskDecision": "BLOCK"}}],
    )
    layers = _layer_map(result)

    assert layers["signals"]["evidenceLevel"] == "native_trace"
    assert layers["signals"]["contentHash"] == SIGNAL_NATIVE_TRACE_HASH
    assert layers["riskDecisions"]["evidenceLevel"] == "native_trace"
    assert layers["riskDecisions"]["contentHash"] == compute_runtime_contract_hash(
        risk_trace
    )


def test_paper_cycle_seal_rejects_incomplete_trace_payload() -> None:
    result = _capture(
        runtime_events=[
            {
                "event_name": "runtime.parity.cycle_completed",
                "payload": {
                    "schemaVersion": "paper-runtime-parity-cycle.v1",
                    "signalTrace": [],
                },
            }
        ]
    )

    assert result["status"] == "failed"
    assert "cycle evidence is incomplete" in result["error"]["message"]


def test_paper_cycle_seals_merge_in_authoritative_event_order() -> None:
    def cycle(event_id: int, timestamp: str) -> dict:
        return {
            "id": event_id,
            "event_name": "runtime.parity.cycle_completed",
            "payload": {
                "schemaVersion": "paper-runtime-parity-cycle.v1",
                "workflowId": "workflow:paper:001",
                "trigger": {"timestamp": timestamp},
                "signalTrace": [
                    {
                        "timestamp": timestamp,
                        "symbol": "MNQ",
                        "timeframe": "5m",
                        "action": "BUY",
                    }
                ],
                "riskDecisionTrace": [],
            },
        }

    result = _capture(
        runtime_events=[
            cycle(20, "2026-08-02T00:10:00Z"),
            cycle(10, "2026-08-02T00:05:00Z"),
        ]
    )
    signal_layer = _layer_map(result)["signals"]
    expected_trace = [
        {
            "timestamp": "2026-08-02T00:05:00Z",
            "symbol": "MNQ",
            "timeframe": "5m",
            "action": "BUY",
        },
        {
            "timestamp": "2026-08-02T00:10:00Z",
            "symbol": "MNQ",
            "timeframe": "5m",
            "action": "BUY",
        },
    ]

    assert signal_layer["evidenceLevel"] == "native_trace"
    assert signal_layer["contentHash"] == compute_runtime_contract_hash(
        expected_trace
    )


def test_paper_risk_trace_matches_shared_cross_runner_fixture_hash() -> None:
    result = _capture(
        risk_events=[
            {
                "event_name": "risk.checked",
                "occurred_at": "2026-08-02T00:02:02Z",
                "payload": {
                    "timestamp": "2026-08-02T00:02:01+00:00",
                    "symbol": "mnq",
                    "side": "buy",
                    "quantity": 1.0,
                    "riskDecision": "allowed",
                    "events": [
                        {"id": "max_position", "decision": "ALLOW"}
                    ],
                },
            }
        ]
    )
    artifact = RuntimeParityArtifactV1.model_validate(result["artifact"])
    risk_layer = next(
        layer for layer in artifact.layers if layer.layer == "riskDecisions"
    )

    assert risk_layer.evidence_level == "triggered_only"
    assert risk_layer.content_hash == RISK_ALLOW_TRACE_HASH


class _Repository:
    def __init__(self, shadow_input: dict) -> None:
        self.runtime_event_queries = []
        self.deployment = {
            "deployment_id": 42,
            "package_id": 1,
            "version_id": 2,
            "run_id": "paper-run:001",
            "runtime_override": {"unifiedRuntimeShadow": shadow_input},
        }

    async def get_deployment(self, deployment_id):
        return self.deployment if deployment_id == 42 else None

    async def list_runtime_events(self, *, event_type, **kwargs):
        self.runtime_event_queries.append({"event_type": event_type, **kwargs})
        return {
            "runtime": [
                {
                    "event_name": "workflow.node_completed",
                    "trace_id": "feature:001",
                    "payload": {"nodeType": "feature.indicator_pack"},
                }
            ],
            "signal": [{"event_name": "signal.generated", "payload": {"action": "BUY"}}],
            "risk": [{"event_name": "risk.checked", "payload": {"riskDecision": "ALLOW"}}],
        }[event_type]

    async def list_orders_for_spec(self, **kwargs):
        if kwargs.get("offset"):
            return []
        return [
            {
                "id": 7,
                "adapter_id": "ibkr_paper",
                "symbol": "MNQ",
                "side": "BUY",
                "status": "Filled",
                "quantity": 1.0,
                "filled_quantity": 1.0,
                "avg_fill_price": 20000.25,
                "raw_payload": {"intentId": "intent:001"},
            }
        ]

    async def list_fills_for_order_ids(self, order_ids):
        assert order_ids == [7]
        return [
            {
                "order_id": 7,
                "adapter_id": "ibkr_paper",
                "adapter_execution_id": "execution:paper:001",
                "fill_time": "2026-08-02T00:02:02Z",
                "quantity": 1.0,
                "price": 20000.25,
                "commission": 0.5,
            }
        ]

    async def list_position_groups(self, **_kwargs):
        return [{"group_key": "group:001", "symbol": "MNQ", "net_quantity": 1.0}]


class _CycleRepository:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def runtime_event_exists(self, **_kwargs):
        return False

    async def record_event(self, **kwargs):
        self.events.append(kwargs)


@pytest.mark.asyncio
async def test_service_seals_cycle_only_for_explicit_paper_shadow() -> None:
    repository = _CycleRepository()
    service = StrategySpecService(repository=repository)
    deployment = {
        "deployment_id": 42,
        "package_id": 1,
        "version_id": 2,
        "run_id": "paper-run:001",
        "runtime_override": {"unifiedRuntimeShadow": _shadow_input()},
    }
    await service._record_paper_runtime_parity_cycle(
        deployment=deployment,
        workflow_id="workflow:paper:001",
        trigger={"timestamp": "2026-08-02T00:02:01Z", "timeframe": "5m"},
        signals=[
            {
                "timestamp": "2026-08-02T00:02:01+00:00",
                "symbol": "mnq",
                "timeframe": "5m",
                "action": "BUY",
                "score": 0.75,
            }
        ],
        risk_decisions=[
            {
                "timestamp": "2026-08-02T00:02:01+00:00",
                "symbol": "mnq",
                "side": "buy",
                "quantity": 1.0,
                "riskDecision": "allowed",
            }
        ],
    )

    assert len(repository.events) == 1
    event = repository.events[0]
    assert event["event_type"] == "runtime"
    assert event["event_name"] == "runtime.parity.cycle_completed"
    assert event["payload"]["signalTrace"][0]["timestamp"].endswith("Z")
    assert event["payload"]["riskDecisionTrace"][0]["decision"] == "ALLOW"

    repository.events.clear()
    deployment["runtime_override"] = {}
    await service._record_paper_runtime_parity_cycle(
        deployment=deployment,
        workflow_id="workflow:paper:001",
        trigger=None,
        signals=[],
        risk_decisions=[],
    )
    assert repository.events == []


def test_order_normalization_preserves_shadow_identity_and_entry_links() -> None:
    service = StrategySpecService(repository=_Repository(_shadow_input()))
    normalized = service._normalize_order_row(
        {
            "id": 8,
            "entry_order_links": [{"order_id": "7", "quantity": 1}],
            "raw_payload": {
                "metadata": {
                    "runtimeV2Identity": {
                        "intentId": "order-intent:entry",
                        "commandId": "command:entry",
                        "clientOrderId": "client-order:entry",
                        "strategyIntentId": "strategy-intent:entry",
                    },
                    "runtime_exit_trigger_type": "exit_engine",
                    "runtime_exit_trigger_id": "hard-stop:EXIT_POSITION",
                }
            },
        }
    )

    assert normalized["runtimeV2Identity"]["commandId"] == "command:entry"
    assert normalized["runtimeExitTriggerType"] == "exit_engine"
    assert normalized["runtimeExitTriggerId"] == "hard-stop:EXIT_POSITION"
    assert normalized["entryOrderLinks"] == [{"order_id": "7", "quantity": 1}]


@pytest.mark.asyncio
async def test_service_exposes_paper_snapshot_without_submitting_orders() -> None:
    repository = _Repository(_shadow_input())

    async def capability_provider():
        return "ibkr_paper", {"environment": "PAPER"}

    service = StrategySpecService(
        repository=repository,
        broker_capability_provider=capability_provider,
    )
    result = await service.get_runtime_parity_shadow(42)

    assert result.status == "captured"
    assert result.adapter_id == "ibkr_paper"
    assert result.artifact is not None
    assert {
        (query["event_type"], query["run_id"], query["limit"])
        for query in repository.runtime_event_queries
    } == {
        ("runtime", "paper-run:001", 10001),
        ("signal", "paper-run:001", 10001),
        ("risk", "paper-run:001", 10001),
    }


@pytest.mark.asyncio
async def test_service_fails_when_run_scoped_runtime_evidence_is_truncated() -> None:
    repository = _Repository(_shadow_input())

    async def truncated_events(*, event_type, **kwargs):
        repository.runtime_event_queries.append({"event_type": event_type, **kwargs})
        if event_type == "runtime":
            return [{}] * 10001
        return []

    repository.list_runtime_events = truncated_events

    async def capability_provider():
        return "ibkr_paper", {"environment": "PAPER"}

    service = StrategySpecService(
        repository=repository,
        broker_capability_provider=capability_provider,
    )
    result = await service.get_runtime_parity_shadow(42)

    assert result.status == "failed"
    assert result.error["code"] == "PAPER_RUNTIME_PARITY_EVIDENCE_TRUNCATED"


@pytest.mark.asyncio
async def test_service_passes_broker_capabilities_to_profile_reconciliation() -> None:
    capabilities = _paper_capabilities()
    configs = paper_runtime_profile_configs(
        adapter_id="ibkr_paper",
        adapter_environment="PAPER",
        adapter_capabilities=capabilities,
    )
    repository = _Repository(_shadow_input(profile_configs=configs))

    async def capability_provider():
        return "ibkr_paper", capabilities

    service = StrategySpecService(
        repository=repository,
        broker_capability_provider=capability_provider,
    )
    result = await service.get_runtime_parity_shadow(42)

    assert result.status == "captured"


@pytest.mark.asyncio
async def test_service_returns_not_configured_without_explicit_shadow_input() -> None:
    repository = _Repository(_shadow_input())
    repository.deployment["runtime_override"] = {}
    service = StrategySpecService(repository=repository)

    result = await service.get_runtime_parity_shadow(42)

    assert result.status == "not_configured"
    assert result.error["code"] == "PAPER_RUNTIME_PARITY_NOT_CONFIGURED"
