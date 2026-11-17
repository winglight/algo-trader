"""BUG-863: describe the effective reverse-signal rule, not its template name."""
from copy import deepcopy

import pytest

from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
from src.strategy_spec_service.schemas import StrategySpecRiskEEValidationResponse
from src.strategy_spec_service.service import StrategySpecService
from tests.strategy_spec_service.test_runtime_signal_risk_batch import spec


def summary_spec(reverse=True):
    document = spec(reverse=reverse)
    # Keep real executable protection when testing a disabled state rule.
    stop = compile_strategy_v3_exit({"schemaVersion": "strategy-exit-lifecycle.v3", "rules": [{
        "ruleId": "stop", "layer": "risk", "semantic": "hard_stop.fixed_points",
        "triggerParams": {"mode": "fixed_points", "unit": "points", "value": 2},
    }]}, timeframe="5m")
    document.exit_engine_spec.strategy_ee_spec.layers.risk = stop.strategy_ee_spec.layers.risk
    return document


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("scope", ["any_route", "entry_route_only"])
def test_effective_rule_display_includes_reverse_policy_and_enablement(enabled, scope):
    document = summary_spec(reverse=enabled)
    rule = document.exit_engine_spec.strategy_ee_spec.layers.state[0]
    rule.params.update(policy="close_only", ownershipScope=scope)
    payload = StrategySpecService._runtime_rule_payload_from_spec(document)
    before = payload.model_dump(by_alias=True, mode="json")
    display = StrategySpecService._runtime_rule_display(
        payload, "deployment_overlay", StrategySpecRiskEEValidationResponse(ok=True),
    )
    lines = display["exitEngine"].lines
    reverse = [line for line in lines if line.startswith("reverse signal ")]
    assert len(reverse) == 1
    assert ("enabled" if enabled else "disabled") in reverse[0]
    assert "close_only" in reverse[0]
    assert scope in reverse[0]
    assert "bar_close_confirmed @ 5m" in reverse[0]
    assert payload.model_dump(by_alias=True, mode="json") == before


def test_disabled_engine_does_not_describe_a_rule_as_enabled():
    document = spec()
    document.exit_engine_spec.enabled = False
    lines = StrategySpecService._summarize_ee_spec(document.exit_engine_spec.model_dump(by_alias=True))
    assert any(line.startswith("reverse signal disabled") for line in lines)


def test_semantic_type_controls_display_and_unknown_ids_cannot_invent_reverse_rule():
    engine = spec().exit_engine_spec.model_dump(by_alias=True)
    original = deepcopy(engine)
    engine["strategyEESpec"]["layers"]["state"][0].update(
        ruleId="reverse_signal.reduce_then_close", type="sessionClose",
    )
    assert not any(line.startswith("reverse signal ") for line in StrategySpecService._summarize_ee_spec(engine))
    assert any(line.startswith("reverse signal enabled") for line in StrategySpecService._summarize_ee_spec(original))
