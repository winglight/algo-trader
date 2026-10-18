"""Local activation must fail before malformed EE rules reach an order engine."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from src.strategy_spec_service.service import StrategySpecService


def spec():
    return SimpleNamespace(
        spec_layering_mode="strategy_v3", primary_timeframe="5m",
        metadata=SimpleNamespace(workflow_id="ee-contract"),
        data_subscription_spec=SimpleNamespace(subscriptions=[SimpleNamespace(stream="bars", timeframe="5m", metadata={})]),
        strategy_v3_projection={
            "riskOverlay": {"schemaVersion": "strategy-risk-overlay.v3", "rules": []},
            "exitLifecycle": {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": [
                {"ruleId": "stop", "layer": "risk", "semantic": "hard_stop.fixed_points",
                 "triggerParams": {"mode": "fixed_points", "unit": "points", "value": 4}},
                {"ruleId": "partial", "layer": "profit", "semantic": "partial_take_profit.rr_ladder",
                 "triggerParams": {"levels": [{"atRR": 1, "closePercent": .5},
                                              {"atRR": 2, "closePercent": 1}]}},
            ]},
        },
    )


@pytest.mark.parametrize("rule_index,params,message", [
    (0, {"value": 4}, "mode/unit"),
    (1, {"levels": [{"atRR": 1, "closePercent": 50}]}, "closePercent"),
    (1, {"levels": [{"atRR": 1, "closePercent": 100}]}, "closePercent"),
])
def test_local_activation_rejects_each_invalid_enabled_rule(rule_index, params, message):
    source = spec()
    source.strategy_v3_projection["exitLifecycle"]["rules"][rule_index]["triggerParams"] = params
    with pytest.raises(ValueError, match=message):
        StrategySpecService._runtime_rule_payload_from_spec(source)


def test_local_compiled_ee_installs_four_point_stop_and_closes_half_at_one_rr():
    source = spec()
    original = deepcopy(source.strategy_v3_projection)
    payload = StrategySpecService._runtime_rule_payload_from_spec(source)
    compiled = ExitEngineSpec.model_validate(payload.exit_engine_spec)
    ctx = EEContext(position=EEPosition(symbol="MES", side="long", quantity=2, entryPrice=100))
    initial = evaluate_ee(compiled, ctx, EEMarketSnapshot(price=100, isBarClose=True, timeframe="5m"))
    assert initial.action.target_price == 96
    partial = evaluate_ee(compiled, ctx, EEMarketSnapshot(price=104, isBarClose=True, timeframe="5m"))
    assert partial.action.type == "PARTIAL_EXIT"
    assert partial.action.close_percent == .5
    assert source.strategy_v3_projection == original
