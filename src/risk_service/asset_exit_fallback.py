"""Evaluate the asset EE rule on an attributed position with no own price protection."""

from dataclasses import replace
from types import SimpleNamespace

from ati_shared_sdk.common.risk.engine import RiskEngine
from ati_shared_sdk.common.risk.models import RiskActionType
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic

from .position_protection import MANUAL_RECORD, ee_state, manual_levels
from .state import compute_unrealized_pnl
from .strategy_positions import scope


def asset_rule(service, context):
    candidates = (
        rule for rule in service.engine.iter_rules_for_symbol(context.symbol)
        if rule.enabled and (rule.rule_type or "").strip().lower() == "strategy_exit"
        and rule.symbol and rule.symbol.upper() == context.symbol.upper()
        and service._strategy_exit_rule_is_anonymous_asset_rule(rule)
    )
    return max(candidates, key=lambda rule: (rule.db_id or 0, rule.id), default=None)


def has_strategy_prices(record):
    spec = record.exit_engine_spec
    if not spec or not spec.enabled or not spec.strategy_ee_spec:
        return False
    layers = spec.strategy_ee_spec.layers
    for rule in (*layers.risk, *layers.profit, *layers.state):
        if not rule.enabled:
            continue
        semantic = resolve_ee_rule_semantic(rule.type, rule.params) or ""
        if semantic.startswith(("hard_stop.", "take_profit.", "partial_take_profit.", "trailing_stop.",
                                "break_even.", "protection.staged", "profit_giveback.")):
            return True
    return False


def lifecycle_key(context):
    return context.symbol.upper(), context.account, context.contract_id or context.local_symbol, context.position_lifecycle_id


def prune(service, base, owned):
    contract = lifecycle_key(base)[:3]
    active = {lifecycle_key(lot) for lot in owned}
    for key in list(service._asset_exit_engines):
        if key[:3] == contract and key not in active:
            del service._asset_exit_engines[key]


async def resolve(service, record, context, *, position_prices=None):
    if (service._state_store is None or not context.position_lifecycle_id or not context.position_opened_at or
            context.symbol.upper() in service._spec_runtime_snapshot_unavailable):
        return None
    rule = asset_rule(service, context)
    if rule is None or has_strategy_prices(record):
        return None
    if position_prices is None:
        if record is MANUAL_RECORD:
            levels = await manual_levels(service, context)
            position_prices = levels.get("sl"), levels.get("tp")
        elif record.exit_engine_spec and record.exit_engine_spec.enabled and service._spec_ee_state_store is not None:
            risk = ee_state(service, record, context).risk
            position_prices = (
                risk.current_stop_price or risk.effective_stop_price or risk.initial_stop_price,
                risk.manual_take_profit_price or risk.current_take_profit_price or risk.initial_take_profit_price,
            )
    if any(price is not None for price in (position_prices or ())):
        return None

    position = await service._state_store.get_position(
        context.symbol, contract_id=context.contract_id, local_symbol=context.local_symbol,
    )
    if not position or position.account != context.account or (position.sec_type or "").upper() not in {
        "FUT", "STK", "CRYPTO", "CRYPTO_SPOT", "CRYPTO_PERPETUAL",
    }:
        return None
    templates = service._template_settings_by_id()
    config = service._resolve_effective_exit_config(rule, templates)
    resolved = service._resolve_strategy_exit_rule(
        rule, templates.get(config.get("template_id")),
    ) or rule
    atr_timeframe = service._rule_atr_timeframe(rule)
    atr = await service._state_store.get_atr(context.symbol, atr_timeframe) if atr_timeframe else None
    pnl = compute_unrealized_pnl(context.quantity, context.avg_cost, context.market_price,
                                 symbol=context.symbol, price_scale=position.price_scale)
    return resolved, config, replace(context, atr_value=atr, unrealized_pnl=pnl)


def evaluate(service, record, fallback):
    rule, _, context = fallback
    key = lifecycle_key(context)
    engine = service._asset_exit_engines.get(key)
    if engine is None or engine.get_rule(rule.id) != rule:
        engine = RiskEngine(service.engine.settings)
        engine.upsert_rule(rule)
        service._asset_exit_engines[key] = engine
    events = engine.evaluate_position(context)
    actionable = [event for event in events if any(
        action.action in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}
        for action in event.actions
    )]
    if not actionable:
        return None
    event = next((event for event in actionable if service._has_close_action(event)), actionable[0])
    # Reuse the native asset rule decision, but dispatch against the owning lot
    # so the existing stop-cancel/recheck handoff limits the exit to its quantity.
    owner = service._spec_runtime_owner_id(record)
    return replace(event, metrics={
        **(event.metrics or {}), "origin_metrics_owner_id": owner,
        "origin_strategy_id": owner, "origin_strategy_name": context.position_owner_name,
        "deployment_id": record.metadata.get("deploymentId"), "workflow_id": record.workflow_id,
        "spec_hash": record.spec_hash, "account": context.account, "contract_id": context.contract_id,
        "local_symbol": context.local_symbol, "strategy_position_scope": scope(context), "asset_ee_fallback": True,
    })


def displayed_prices(service, fallback):
    rule, config, context = fallback
    engine = service._asset_exit_engines.get(lifecycle_key(context))
    trail = engine.snapshot_rule_state(rule.id) if engine is not None and engine.get_rule(rule.id) == rule else {}
    return service._resolve_summary_exit_prices(
        rule=rule, exit_config=config, position=context,
        price=SimpleNamespace(best_price=lambda: context.market_price),
        atr_value=context.atr_value or context.daily_atr, trail_snapshot=trail,
    )
