from __future__ import annotations

from src.common.risk_ee_spec import build_default_order_spec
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
    assert spec["exitProtection"]["execution"]["marketFallback"]["requiresHumanReview"] is True


def test_risk_service_loads_order_runner_exit_protection_rollout_settings() -> None:
    settings = load_risk_service_settings(
        {
            "ORDER_RUNNER_EXIT_PROTECTION_ENABLED": "true",
            "ORDER_RUNNER_EXIT_PROTECTION_SHADOW_MODE": "false",
            "ORDER_RUNNER_EXIT_PROTECTION_SYMBOL_ALLOWLIST": "MNQ,MES",
            "ORDER_RUNNER_EXIT_PROTECTION_DEPLOYMENT_ALLOWLIST": "17,spec-deployment:42",
        }
    )

    assert settings.order_runner_exit_protection_enabled is True
    assert settings.order_runner_exit_protection_shadow_mode is False
    assert settings.order_runner_exit_protection_symbol_allowlist == ("MNQ", "MES")
    assert settings.order_runner_exit_protection_deployment_allowlist == ("17", "spec-deployment:42")
