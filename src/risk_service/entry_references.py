"""Restore causal EE references from verified opening orders of this lifecycle."""
from collections.abc import Mapping
from ati_shared_sdk.common.ee_engine import bind_ee_entry_references
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from src.copilot_entry_protection import apply_fill_protection
from .position_protection import ee_state, is_copilot_protection, trailing_points
from .copilot_trail_mode import mode_override
from .spec_exit_scope import verified_detail

FILL_ANCHOR = "copilotFillAnchor"


def restore_fill_protection(state, position, policy):
    # The owner-scoped Orders projection supplies actual execution cost and links.
    if not position.position_lifecycle_id or not position.position_entry_links or not position.quantity:
        return
    quantity = abs(position.quantity)
    previous = state.orders.get(FILL_ANCHOR)
    if previous is not None and quantity < previous["quantity"]:
        # A reduction cannot change the remaining position's protection.
        state.orders[FILL_ANCHOR] = {**previous, "quantity": quantity, "cost": position.avg_cost}
        return
    if previous == {"quantity": quantity, "cost": position.avg_cost}:
        return
    side = 'long' if position.quantity > 0 else 'short'
    try:
        stop, target = apply_fill_protection(side, position.avg_cost, policy)
    except (ArithmeticError, ValueError):
        return  # Missing initial references fall through to the EE fail-safe.
    stop, target = float(stop), float(target)
    risk = state.risk
    if risk.current_stop_price in (None, risk.initial_stop_price):
        risk.current_stop_price = stop
    if risk.effective_stop_price in (None, risk.initial_stop_price):
        risk.effective_stop_price = stop
    if risk.manual_take_profit_price is None and (
        "targetDistance" not in policy or risk.current_take_profit_price in (None, risk.initial_take_profit_price)
    ):
        risk.current_take_profit_price = target
    risk.initial_stop_price = stop
    risk.initial_risk_points = abs(position.avg_cost - stop)
    risk.initial_atr = float(policy["atr"]) if "atr" in policy else None
    state.risk = risk.model_copy(update={"initial_take_profit_price": target})
    state.orders[FILL_ANCHOR] = {"quantity": quantity, "cost": position.avg_cost}


async def restore(service, record, position):
    spec = record.exit_engine_spec
    if not spec or not spec.strategy_ee_spec or not service._spec_ee_state_store:
        return
    points = trailing_points(record)
    if is_copilot_protection(record):
        state = ee_state(service, record, position)
        if mode_override(state) is not None:
            return  # An explicit lifecycle mode must survive every later restore.
        if (fill_policy := record.metadata.get("fillProtection")) is not None:
            restore_fill_protection(state, position, fill_policy)
            if not points or FILL_ANCHOR not in state.orders:
                return
        if points:
            state.risk.reference_trailing_points = {**points, **state.risk.reference_trailing_points}
            return
    layers = spec.strategy_ee_spec.layers
    rules = [r for r in (*layers.risk, *layers.profit) if r.enabled and
             resolve_ee_rule_semantic(r.type, r.params) in
             {'hard_stop.reference_price', 'take_profit.reference_price', 'partial_take_profit.reference_price'}]
    if not rules:
        return
    state = service._spec_ee_state_store.get_or_create(record=record, symbol=position.symbol,
        quantity=position.quantity, avg_cost=position.avg_cost,
        side='long' if position.quantity > 0 else 'short', position_opened_at=position.position_opened_at,
        local_symbol=position.local_symbol, contract_id=position.contract_id,
        position_lifecycle_id=position.position_lifecycle_id)
    needs_stop = any(r.layer == 'risk' for r in rules) and state.risk.initial_stop_price is None
    needs_target = any(resolve_ee_rule_semantic(r.type,r.params)=='take_profit.reference_price' for r in rules) and state.risk.initial_take_profit_price is None
    needs_partial = any(resolve_ee_rule_semantic(r.type,r.params)=='partial_take_profit.reference_price' and 'entryReference:'+r.rule_id not in state.orders for r in rules)
    if not (needs_stop or needs_target or needs_partial):
        return
    signals = []
    for link in position.position_entry_links:
        detail = await verified_detail(service, record, position, {'id': link['order_id']})
        signal = (detail or {}).get('entrySignal')
        if not isinstance(signal, Mapping):
            return  # Preserve the engine's missing-reference protection.
        signals.append(signal)
    names = {r.params.get('reference') for r in rules}
    if not signals or any(
        {name: (signal.get('referenceLevels') or {}).get(name) for name in names} !=
        {name: (signals[0].get('referenceLevels') or {}).get(name) for name in names}
        for signal in signals[1:]
    ):
        return
    bind_ee_entry_references(spec, state, signals[0])
