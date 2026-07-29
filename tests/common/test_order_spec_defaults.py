from __future__ import annotations

from ati_shared_sdk.common.risk_ee_spec import build_default_order_spec
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas import (
    OrderSpec,
    SimulationSpec,
    StrategySpecDocument,
    is_opaque_strategy_spec_identity,
)
from src.risk_service.config import load_risk_service_settings


def test_default_order_spec_is_live_only_market_execution() -> None:
    spec = build_default_order_spec()

    assert spec["schemaVersion"] == "order.v2"
    assert spec["orderSpecId"].startswith("order-spec-")
    assert spec["templateId"] == "order_template.market"
    assert spec["mode"] == "live_only"
    assert spec["defaults"]["orderType"] == "market"
    assert spec["entry"] == {"mode": "MARKET", "fallback": "REJECT_IF_NO_PRICE"}
    assert spec["exit"] == {"mode": "MARKET", "fallback": "REJECT_IF_NO_PRICE"}
    assert spec["capabilities"]["allowedOrderTypes"] == ["MKT", "LMT"]
    assert spec["capabilities"]["brokerSupportsStopOrders"] is False
    assert spec["capabilities"]["brokerSupportsTakeProfitOrders"] is False
    assert spec["exitProtection"]["enabled"] is False
    assert spec["exitProtection"]["trigger"]["preExitTicks"] == 4
    assert spec["exitProtection"]["execution"]["primaryOrderType"] == "LMT"
    assert spec["exitProtection"]["execution"]["marketFallback"]["enabled"] is False
    assert spec["exitProtection"]["execution"]["marketFallback"]["requiresHumanReview"] is False
    assert OrderSpec.model_validate(spec).schema_version == "order.v2"


def test_default_simulation_spec_shape_is_schema_valid() -> None:
    spec = {
        "schemaVersion": "simulation.v2",
        "enabled": True,
        "defaultProfileId": "default_historical_replay",
        "profiles": [
            {
                "profileId": "default_historical_replay",
                "name": "Default Historical Replay",
                "simulationType": "HISTORICAL_REPLAY",
                "dataSource": {"type": "HISTORICAL_BARS", "subscriptionRefs": [], "lookbackDays": 60},
                "executionModel": {
                    "fillModel": "NEXT_BAR_OPEN",
                    "slippageModel": "FIXED_TICKS",
                    "fixedSlippageTicks": 1,
                    "commissionModel": "IBKR_DEFAULT",
                },
                "riskModel": {"useRiskSpec": True},
                "exitModel": {"useEESpec": True},
                "orderModel": {"useOrderSpec": False},
            }
        ],
    }

    parsed = SimulationSpec.model_validate(spec)

    assert parsed.schema_version == "simulation.v2"
    assert parsed.enabled is True
    assert parsed.mode == "shadow"
    assert parsed.enforcement_mode == "shadow"
    assert parsed.model_dump(by_alias=True)["enforcementMode"] == "shadow"


def test_strategy_document_assigns_stable_opaque_identities_to_all_four_specs() -> None:
    payload = {
        "metadata": {"workflowId": "workflow-identity-test", "name": "Identity Test"},
        "riskManagementSpec": {"schemaVersion": "risk.v2"},
        "exitEngineSpec": {
            "schemaVersion": "ee.v2",
            "strategyEESpec": {"layers": {"risk": [], "profit": [], "state": []}},
        },
        "orderSpec": {"schemaVersion": "order.v2"},
        "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
    }

    first = StrategySpecDocument.model_validate(payload).model_dump(by_alias=True, mode="json")
    second = StrategySpecDocument.model_validate(payload).model_dump(by_alias=True, mode="json")

    identities = (
        first["riskManagementSpec"]["riskSpecId"],
        first["exitEngineSpec"]["eeSpecId"],
        first["orderSpec"]["orderSpecId"],
        first["simulationSpec"]["simulationSpecId"],
    )
    assert identities == (
        second["riskManagementSpec"]["riskSpecId"],
        second["exitEngineSpec"]["eeSpecId"],
        second["orderSpec"]["orderSpecId"],
        second["simulationSpec"]["simulationSpecId"],
    )
    assert len(set(identities)) == 4
    assert all("fixed" not in identity and "atr" not in identity for identity in identities)


def test_strategy_document_migrates_legacy_semantic_top_level_ids_once() -> None:
    payload = {
        "metadata": {"workflowId": "workflow-legacy-identity-test", "name": "Legacy Identity Test"},
        "riskManagementSpec": {"riskSpecId": "risk.template.trend", "schemaVersion": "risk.v2"},
        "exitEngineSpec": {
            "eeSpecId": "ee.intraday_trend_atr_trailing",
            "schemaVersion": "ee.v2",
            "strategyEESpec": {"layers": {"risk": [], "profit": [], "state": []}},
        },
        "orderSpec": {"id": "order.marketable_limit", "schemaVersion": "order.v2"},
        "simulationSpec": {
            "simulationSpecId": "simulation.historical_replay",
            "schemaVersion": "simulation.v2",
            "enabled": False,
        },
    }

    first = StrategySpecDocument.model_validate(payload).model_dump(by_alias=True, mode="json")
    second = StrategySpecDocument.model_validate(first).model_dump(by_alias=True, mode="json")
    identities = {
        "risk": first["riskManagementSpec"]["riskSpecId"],
        "ee": first["exitEngineSpec"]["eeSpecId"],
        "order": first["orderSpec"]["orderSpecId"],
        "simulation": first["simulationSpec"]["simulationSpecId"],
    }

    assert all(is_opaque_strategy_spec_identity(value, kind) for kind, value in identities.items())
    assert second["riskManagementSpec"]["riskSpecId"] == identities["risk"]
    assert second["exitEngineSpec"]["eeSpecId"] == identities["ee"]
    assert second["orderSpec"]["orderSpecId"] == identities["order"]
    assert second["simulationSpec"]["simulationSpecId"] == identities["simulation"]


def test_order_legacy_id_is_migrated_only_as_identity() -> None:
    parsed = OrderSpec.model_validate({"schemaVersion": "order.v2", "id": "legacy-order-identity", "mode": "paper"})

    payload = parsed.model_dump(by_alias=True, exclude_none=True)
    assert payload["orderSpecId"] == "legacy-order-identity"
    assert "id" not in payload
    assert payload["mode"] == "paper"


def test_simulation_profile_ids_are_unique_and_default_reference_is_valid() -> None:
    with pytest.raises(ValidationError, match="profileId values must be unique"):
        SimulationSpec.model_validate(
            {
                "profiles": [
                    {"profileId": "same", "simulationType": "HISTORICAL_REPLAY"},
                    {"profileId": "same", "simulationType": "COUNTERFACTUAL_BATCH"},
                ]
            }
        )


def test_risk_service_ignores_order_runner_exit_protection_env_rollout_settings() -> None:
    settings = load_risk_service_settings(
        {
            "ORDER_RUNNER_EXIT_PROTECTION_ENABLED": "true",
            "ORDER_RUNNER_EXIT_PROTECTION_SHADOW_MODE": "false",
            "ORDER_RUNNER_EXIT_PROTECTION_SYMBOL_ALLOWLIST": "MNQ,MES",
            "ORDER_RUNNER_EXIT_PROTECTION_DEPLOYMENT_ALLOWLIST": "17,spec-deployment:42",
        }
    )

    assert not hasattr(settings, "order_runner_exit_protection_enabled")
    assert not hasattr(settings, "order_runner_exit_protection_shadow_mode")
    assert not hasattr(settings, "order_runner_exit_protection_symbol_allowlist")
    assert not hasattr(settings, "order_runner_exit_protection_deployment_allowlist")
