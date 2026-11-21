"""Restore causal EE references from verified opening orders of this lifecycle."""
from collections.abc import Mapping
from ati_shared_sdk.common.ee_engine import bind_ee_entry_references
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from .position_protection import ee_state, is_copilot_protection, trailing_points
from .copilot_trail_mode import mode_override
from .spec_exit_scope import verified_detail


async def restore(service, record, position):
    spec = record.exit_engine_spec
    if not spec or not spec.strategy_ee_spec or not service._spec_ee_state_store:
        return
    if is_copilot_protection(record):
        state = ee_state(service, record, position)
        if mode_override(state) is not None:
            return  # An explicit lifecycle mode must survive every later restore.
    points = trailing_points(record)
    if points:
        state = ee_state(service, record, position)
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
