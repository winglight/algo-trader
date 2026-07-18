from __future__ import annotations

from ati_shared_sdk.common.risk_ee_spec import build_default_order_spec
from ati_shared_sdk.common.schemas import OrderSpec, SimulationSpec
from src.risk_service.config import load_risk_service_settings


def test_default_order_spec_includes_exit_protection_runner_contract() -> None:
    spec = build_default_order_spec()

    assert spec["schemaVersion"] == "order.v2"
    assert spec["capabilities"]["allowedOrderTypes"] == ["MKT", "LMT"]
    assert spec["capabilities"]["brokerSupportsStopOrders"] is False
    assert spec["capabilities"]["brokerSupportsTakeProfitOrders"] is False
    assert spec["exitProtection"]["enabled"] is True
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
                "orderModel": {"useOrderSpec": True},
            }
        ],
    }

    parsed = SimulationSpec.model_validate(spec)

    assert parsed.schema_version == "simulation.v2"
    assert parsed.enabled is True
    assert parsed.mode == "shadow"
    assert parsed.enforcement_mode == "shadow"
    assert parsed.model_dump(by_alias=True)["enforcementMode"] == "shadow"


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
