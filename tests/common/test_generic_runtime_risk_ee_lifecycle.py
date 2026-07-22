from __future__ import annotations

from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EERiskState, EEStateMetrics, evaluate_ee
from ati_shared_sdk.common.order_lifecycle import advance_pending_entry_order, create_pending_entry_order
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule
from ati_shared_sdk.common.schemas import ExitEngineSpec


def test_reference_stop_and_risk_budget_sizing() -> None:
    context = {"signal": {"side": "long", "entryPrice": 100, "referenceLevels": {"structureExtreme": 96}}, "market": {"atr": 2}, "account": {"equity": 20_000}, "instrument": {"tickSize": 0.25, "pointValue": 2}}
    stop = evaluate_runtime_risk_rule({"type": "reference_stop_distance_band", "params": {"referencePath": "signal.referenceLevels.structureExtreme", "bufferTicks": 2, "minAtrMultiple": 1, "maxAtrMultiple": 3}}, scope="preEntry", signal=context["signal"], runtime_context=context)
    assert stop["decision"] == "allow"
    assert stop["metrics"]["effectiveStopPrice"] == 95.5
    context["risk"] = stop["metrics"]
    sizing = evaluate_runtime_risk_rule({"type": "risk_budget_position_sizing", "params": {"riskPct": 0.01, "maxQuantity": 10}}, scope="order", signal=context["signal"], runtime_context=context)
    assert sizing["decision"] == "allow"
    assert sizing["metrics"]["effectiveQuantity"] > 0


def test_pending_limit_order_touch_expiry_and_cancel() -> None:
    signal = {"symbol": "MNQ", "action": "BUY", "entryPrice": 100, "quantity": 1}
    pending, created = create_pending_entry_order(signal, order_spec={"defaults": {"orderType": "LMT", "maxAgeBars": 3}}, bar_index=5, timestamp="2026-01-05T14:30:00Z")
    assert created.type == "order.pending.created"
    pending, event = advance_pending_entry_order(pending, {"timestamp": "2026-01-05T14:35:00Z", "low": 101, "high": 103}, bar_index=6)
    assert event is None and pending.state == "PENDING_ORDER"
    pending, event = advance_pending_entry_order(pending, {"timestamp": "2026-01-05T14:40:00Z", "low": 99, "high": 102}, bar_index=7)
    assert event.type == "order.entry.filled" and event.price == 100
    expiring, _ = create_pending_entry_order(signal, order_spec={"defaults": {"orderType": "LMT", "maxAgeBars": 2}}, bar_index=5, timestamp="2026-01-05T14:30:00Z")
    expiring, event = advance_pending_entry_order(expiring, {"timestamp": "2026-01-05T14:40:00Z", "low": 101, "high": 102}, bar_index=7)
    assert expiring.state == "EXPIRED" and event.type == "order.pending.expired"
    cancelling, _ = create_pending_entry_order(signal, order_spec={"defaults": {"orderType": "LMT"}}, bar_index=5, timestamp="2026-01-05T14:30:00Z")
    cancelling, event = advance_pending_entry_order(cancelling, {"timestamp": "2026-01-05T14:35:00Z", "low": 99, "high": 102}, bar_index=6, risk_decisions=[{"action": "CANCEL_PENDING_ORDER", "reason": "structure invalidated"}])
    assert cancelling.state == "CANCELLED" and event.type == "risk.pending_order.cancelled"


def _ee_spec(rules: dict) -> ExitEngineSpec:
    return ExitEngineSpec.model_validate({"schemaVersion": "ee.v2", "enabled": True, "mode": "strategy_first", "strategyEESpec": {"scope": "strategy_position", "target": {}, "runtime": {"evaluationFrequency": "on_bar_close", "timeframe": "5m", "priceSource": "close"}, "layers": rules, "arbitration": {"sameBarStopAndTarget": "stop_first", "samePriority": "risk_first", "oneCloseActionPerEvaluation": True}}})


def test_ee_reference_stop_time_stop_and_session_flatten() -> None:
    context = EEContext(position=EEPosition(symbol="MNQ", side="long", quantity=1, entryPrice=100), risk=EERiskState(effectiveStopPrice=96), stateMetrics=EEStateMetrics(holdingBars=12, holdingSeconds=3600, mfePoints=1))
    reference = _ee_spec({"risk": [{"ruleId": "rule-1", "layer": "risk", "type": "hardStop", "params": {"mode": "reference_price", "reference": "effectiveStopPrice"}}], "profit": [], "state": []})
    decision = evaluate_ee(reference, context, EEMarketSnapshot(price=99, timestamp="2026-01-05T15:00:00Z", timeframe="5m", isBarClose=True))
    assert decision.action.type == "PLACE_STOP" and decision.action.target_price == 96
    time_stop = _ee_spec({"risk": [{"ruleId": "time_stop.mfe_below_rr", "layer": "risk", "type": "timeStop", "params": {"afterBars": 12, "minMfeRR": 0.5}}], "profit": [], "state": []})
    context.risk.initial_risk_points = 4
    decision = evaluate_ee(time_stop, context, EEMarketSnapshot(price=99, timestamp="2026-01-05T15:00:00Z", timeframe="5m", isBarClose=True))
    assert decision.action.type == "EXIT_POSITION"
    session = _ee_spec({"risk": [], "profit": [], "state": [{"ruleId": "session_close.flatten", "layer": "state", "type": "sessionClose", "params": {"timezone": "America/New_York", "flattenAt": "15:55"}}]})
    decision = evaluate_ee(session, context, EEMarketSnapshot(price=101, timestamp="2026-01-05T20:56:00Z", timeframe="5m", isBarClose=True))
    assert decision.action.type == "EXIT_POSITION" and decision.action.reason == "session_close_flatten"
