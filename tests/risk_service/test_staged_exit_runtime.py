from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from src.risk_service.spec_runtime import SpecEEStateStore, build_spec_runtime_record, evaluate_exit_v2


@pytest.mark.parametrize("side", ["long", "short"])
def test_live_adapter_matches_shared_evaluator_and_restores_after_partial_fill(side):
    spec = ExitEngineSpec.model_validate({"strategyEESpec": {
        "runtime": {"timeframe": "5m"},
        "layers": {
            "risk": [{"ruleId": "initial", "type": "hardStop", "layer": "risk",
                      "params": {"mode": "fixed_points", "value": 1}}],
            "profit": [{"ruleId": "main", "type": "mainProtection", "layer": "profit", "params": {
                "stages": [
                    {"stageId": "follow", "activation": {"threshold": 1},
                     "reference": {"mode": "atr", "distance": 2}},
                    {"stageId": "accelerate", "activation": {"threshold": 3, "impulse": {}},
                     "reference": {"mode": "bar_retrace", "fraction": .5, "impulse": {}}},
                ],
            }}],
        },
    }})
    record = build_spec_runtime_record({"workflowId": "staged", "strategyId": "staged",
                                        "specHash": "frozen-plan", "exitEngineSpec": spec.model_dump(by_alias=True)})
    ctx = EEContext(position=EEPosition(symbol="SPY", side=side, quantity=100, entryPrice=100))
    store = SpecEEStateStore()
    start = datetime(2026, 9, 23, 14, 0, tzinfo=timezone.utc)
    sign = 1 if side == "long" else -1
    for index, (opening, close) in enumerate([(0, 0), (0, 1.5), (1.5, 3.5)]):
        opening, close = 100 + sign * opening, 100 + sign * close
        high, low = max(opening, close) + .1, min(opening, close) - .1
        stamp = start + timedelta(minutes=5 * index)
        expected = evaluate_ee(spec, ctx, EEMarketSnapshot(
            price=close, open=opening, high=high, low=low, timestamp=stamp.isoformat(),
            atr=.5, isBarClose=True, timeframe="5m",
        ))
        result = evaluate_exit_v2(
            record=record, symbol="SPY", quantity=sign * 100, avg_cost=100, side=side,
            market_price=close, market_open=opening, market_high=high, market_low=low,
            market_timestamp=stamp, market_timeframe="5m", is_bar_close=True, atr=.5,
            position_opened_at=start, state_store=store,
        )
        assert result["action"] == expected.action.model_dump(by_alias=True)
        assert result["source"] == expected.source.model_dump(by_alias=True)
    snapshot = store.get_or_create(record=record, symbol="SPY", quantity=sign * 100,
                                   avg_cost=100, side=side, position_opened_at=start).model_dump(by_alias=True)
    restored = SpecEEStateStore()
    assert restored.restore(record=record, symbol="SPY", quantity=sign * 100, avg_cost=100,
                            side=side, snapshot=snapshot, position_opened_at=start)
    reduced = restored.get_or_create(record=record, symbol="SPY", quantity=sign * 50,
                                     avg_cost=100, side=side, position_opened_at=start)
    assert reduced.protection_states["main"].stage_id == "accelerate"
    assert reduced.risk.initial_risk_points == 1
    assert reduced.risk.current_stop_price == pytest.approx(100 + sign * 2.5)
    exit_result = evaluate_exit_v2(record=record, symbol="SPY", quantity=sign * 50, avg_cost=100,
                                  side=side, market_price=100 + sign * 2.4, state_store=restored,
                                  position_opened_at=start)
    assert exit_result["action"]["type"] == "EXIT_POSITION"
    assert exit_result["action"]["quantity"] == 50


def test_atr_target_uses_persisted_initial_volatility_after_restart_and_reduction():
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    spec = compile_strategy_v3_exit({'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [
        {'ruleId': 'initial', 'layer': 'risk', 'semantic': 'hard_stop.fixed_points', 'triggerParams': {'mode': 'fixed_points', 'value': 2}},
        {'ruleId': 'target', 'layer': 'profit', 'semantic': 'take_profit.atr_multiple', 'triggerParams': {'mode': 'atr_multiple', 'value': 3}},
    ]}, timeframe='5m')
    record = build_spec_runtime_record({'workflowId': 'atr-target', 'specHash': 'frozen', 'exitEngineSpec': spec.model_dump(by_alias=True)})
    store = SpecEEStateStore()
    args = dict(record=record, symbol='SPY', quantity=100, avg_cost=100, side='long', market_timeframe='5m', is_bar_close=True)
    evaluate_exit_v2(**args, market_price=100, atr=2, state_store=store)
    context = store.get_or_create(record=record, symbol='SPY', quantity=100, avg_cost=100, side='long')
    restored = SpecEEStateStore()
    assert restored.restore(record=record, symbol='SPY', quantity=100, avg_cost=100, side='long', snapshot=context.model_dump(by_alias=True))
    args['quantity'] = 50
    before = evaluate_exit_v2(**args, market_price=105.9, atr=.1, state_store=restored)
    assert before['action']['type'] != 'EXIT_POSITION'
    hit = evaluate_exit_v2(**args, market_price=106, atr=20, state_store=restored)
    assert hit['action']['type'] == 'EXIT_POSITION'
    assert hit['action']['targetPrice'] == 106
    assert hit['action']['quantity'] == 50
