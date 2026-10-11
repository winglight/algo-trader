"""Account average-cost updates must not restart an active exit lifecycle."""

import pytest

from src.risk_service.spec_runtime import (
    SpecEEStateStore,
    build_spec_runtime_record,
    evaluate_exit_v2,
)


def _record():
    return build_spec_runtime_record({
        "workflowId": "wf-add-on", "strategyId": "strategy-add-on", "specHash": "frozen",
        "exitEngineSpec": {"schemaVersion": "ee.v2", "strategyEESpec": {"layers": {
            "risk": [{"ruleId": "hard_stop.atr_multiple", "layer": "risk", "type": "hardStop",
                      "params": {"mode": "atr_multiple", "value": 2}}],
            "profit": [
                {"ruleId": "break_even.after_rr", "layer": "profit", "type": "breakEven",
                 "params": {"activateAtRR": .8, "offset": 4}},
                {"ruleId": "take_profit.rr", "layer": "profit", "type": "takeProfit",
                 "params": {"mode": "risk_reward", "rr": 6}},
                {"ruleId": "protection.staged", "layer": "profit", "type": "mainProtection",
                 "params": {"stages": [
                     {"stageId": "trend-atr", "activation": {"metric": "profit_r", "threshold": 1},
                      "reference": {"mode": "atr", "distance": 1.5}, "updateOn": "on_price_update"},
                     {"stageId": "mfe-retrace", "activation": {"metric": "mfe_r", "threshold": 1.5},
                      "reference": {"mode": "mfe_retrace", "fraction": .4}, "updateOn": "on_price_update"},
                 ]}},
            ],
        }}},
    })


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
@pytest.mark.parametrize("new_size", [2, .5, 1], ids=["add", "reduce", "cost-correction"])
@pytest.mark.parametrize("restore", [False, True], ids=["in-memory", "durable"])
def test_same_lifecycle_preserves_risk_and_protection_on_average_cost_change(side, sign, new_size, restore):
    store = SpecEEStateStore()
    args = dict(record=_record(), symbol="MNQ", side=side,
                position_opened_at="2026-10-08T10:25:05Z", local_symbol="MNQZ6", contract_id=815824267)
    evaluate_exit_v2(**args, quantity=sign, avg_cost=30000, market_price=30000,
                     atr=22, state_store=store)
    evaluate_exit_v2(**args, quantity=sign, avg_cost=30000, market_price=30000 + sign * 75,
                     atr=25.375, state_store=store)
    previous = store.get_or_create(**args, quantity=sign, avg_cost=30000)
    previous.risk.current_take_profit_price = 30000 + sign * 264
    previous.triggered_rules["partial:0"] = {"triggered": True}
    previous.orders["partial:0"] = "filled"
    assert previous.protection_states["protection.staged"].stage_id == "mfe-retrace"
    if restore:
        store = SpecEEStateStore()
        assert store.restore(**args, quantity=sign * new_size, avg_cost=30000 + sign * 35,
                             snapshot=previous.model_dump(by_alias=True))
    current = store.get_or_create(**args, quantity=sign * new_size, avg_cost=30000 + sign * 35)
    assert current.context_id == previous.context_id
    assert current.state == previous.state
    assert current.position.quantity == new_size
    assert current.position.entry_price == 30000 + sign * 35
    assert current.risk.initial_atr == 22
    assert current.risk.initial_risk_points == 44  # 2 ATR; independent of size and later ATR.
    assert current.risk.initial_stop_price == previous.risk.initial_stop_price
    assert current.risk.current_stop_price == previous.risk.current_stop_price
    assert current.risk.current_stop_rule_id == previous.risk.current_stop_rule_id
    assert current.risk.current_take_profit_price == previous.risk.current_take_profit_price
    assert current.protection_states == previous.protection_states
    assert current.triggered_rules == previous.triggered_rules
    assert current.orders == previous.orders
    # Current performance uses Account's new cost, rather than stale pre-fill PnL.
    assert current.risk.unrealized_pnl_points == pytest.approx(40)
    assert current.risk.current_rr == pytest.approx(40 / 44)
    assert current.state_metrics.mfe_points == pytest.approx(40)
    evaluate_exit_v2(**args, quantity=sign * new_size, avg_cost=30000 + sign * 35,
                     market_price=30000 + sign * 70, atr=25.375, state_store=store)
    assert current.risk.initial_risk_points == 44
    assert current.protection_states["protection.staged"].stage_id == "mfe-retrace"
    assert sign * (current.risk.current_stop_price - previous.risk.current_stop_price) >= 0


def test_mnq_orders_320_321_add_on_cannot_replace_profit_stop_with_initial_stop():
    store = SpecEEStateStore()
    args = dict(record=_record(), symbol="MNQ", side="short",
                position_opened_at="2026-10-08T10:25:05Z", local_symbol="MNQZ6", contract_id=815824267)
    evaluate_exit_v2(**args, quantity=-1, avg_cost=31194.195, market_price=31194.5,
                     atr=22.125, state_store=store)
    evaluate_exit_v2(**args, quantity=-1, avg_cost=31194.195, market_price=31119.5,
                     atr=25.375, state_store=store)
    previous = store.get_or_create(**args, quantity=-1, avg_cost=31194.195)
    assert previous.risk.current_stop_price == 31149.5
    decision = evaluate_exit_v2(**args, quantity=-2, avg_cost=31159.445,
                                market_price=31126, atr=25.375, state_store=store)
    current = store.get_or_create(**args, quantity=-2, avg_cost=31159.445)
    assert current.risk.initial_risk_points == 44.25
    assert current.risk.current_stop_price <= 31149.5
    assert current.protection_states["protection.staged"].stage_id == "mfe-retrace"
    assert decision["action"]["type"] != "PLACE_STOP"
    crossed = evaluate_exit_v2(**args, quantity=-2, avg_cost=31159.445,
                               market_price=31150, atr=25.375, state_store=store)
    assert crossed["action"]["type"] == "EXIT_POSITION"
    assert crossed["action"]["quantity"] == 2
    assert crossed["action"]["targetPrice"] <= 31149.5


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_rr_take_profit_after_add_uses_original_risk_and_current_average_cost(side, sign):
    record = _record()
    record.exit_engine_spec.strategy_ee_spec.layers.profit = [
        rule for rule in record.exit_engine_spec.strategy_ee_spec.layers.profit if rule.type == "takeProfit"
    ]
    store = SpecEEStateStore()
    args = dict(record=record, symbol="MNQ", side=side, position_opened_at="2026-10-08T10:25:05Z")
    evaluate_exit_v2(**args, quantity=sign, avg_cost=30000, market_price=30000,
                     atr=25, state_store=store)
    evaluate_exit_v2(**args, quantity=sign * 2, avg_cost=30000 + sign * 35,
                     market_price=30000 + sign * 70, atr=30, state_store=store)
    target = 30000 + sign * 35 + sign * (6 * 50)
    before = evaluate_exit_v2(**args, quantity=sign * 2, avg_cost=30000 + sign * 35,
                              market_price=target - sign * .25, atr=30, state_store=store)
    assert before["action"]["type"] == "NO_ACTION"
    hit = evaluate_exit_v2(**args, quantity=sign * 2, avg_cost=30000 + sign * 35,
                           market_price=target, atr=30, state_store=store)
    assert hit["action"]["type"] == "EXIT_POSITION"
    assert hit["action"]["targetPrice"] == target
    assert hit["action"]["quantity"] == 2
    assert hit["explanation"]["initialRiskPoints"] == 50
