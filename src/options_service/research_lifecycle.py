"""Export compact, consent-filtered lifecycle facts without account/approval data."""

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.ownership import owned_lot_id
from ati_shared_sdk.common.options.round_cashflows import project_execution_cashflows


def research_lifecycle(evidence, *, scope, include_fees, actions):
    opening = {owned_lot_id(evidence.protection.query.context, fill.fill_id): fill.fill_id
        for fill in evidence.fills if actions[fill.order_group_id] == 'OPEN' and not fill.is_bust}
    activities, effects = {}, []
    for effect in evidence.lifecycle_effects:
        identity = digest([scope, effect.source, effect.activity_id])
        activities[(effect.source, effect.event_ref)] = identity
        attributions = []
        for item in effect.attributions:
            require(item.lot_id in opening, 'RESEARCH_OPENING_REQUIRED', 'Lifecycle attribution needs its original opening fill.')
            attributions.append(dict(opening_fill_id=opening[item.lot_id], leg_id=item.leg_id, contract_id=item.contract_id,
                signed_option_contracts_delta=item.signed_option_contracts_delta, delivered_shares=item.delivered_shares, cash_delta=item.cash_delta))
        effects.append(dict(source=effect.source, activity_id=identity, revision=effect.revision, kind=effect.kind,
            effective_at=effect.effective_at, effective_date=effect.effective_date, attributions=attributions))
    exits, masked = [], []
    for exit in evidence.delivery_exits:
        identity = activities.get((exit.lot.source, exit.lot.event_ref))
        require(identity is not None and exit.lot.source_option_lot_id in opening,
                'RESEARCH_LIFECYCLE_MISSING', 'Stock exit requires its current attributed native activity and opening fill.')
        executions = [fill if include_fees else fill.model_copy(update=dict(fee_cash=None, fee_status='UNKNOWN'))
            for fill in exit.executions]
        masked.append(exit.model_copy(update=dict(executions=executions)))
        exits.append(dict(exit_id=digest([scope, exit.request.command_id]), source=exit.lot.source, activity_id=identity,
            opening_fill_id=opening[exit.lot.source_option_lot_id], side='SELL' if exit.lot.signed_delivered_shares > 0 else 'BUY',
            executions=[fill.model_dump(mode='json') for fill in executions]))
    fees = evidence.fee_revisions if include_fees else []
    projection = project_execution_cashflows(evidence.fills, fees, actions=actions,
        lifecycle_effects=evidence.lifecycle_effects, delivery_exits=masked, delivery_lots=evidence.delivery_lots,
        owned_lots=evidence.protection.lots)
    facts = dict(lifecycle_effects=effects, delivery_exits=exits,
        delivery_reserved_shares=sum(lot.reserved_close_shares for lot in evidence.delivery_lots),
        pending_delivery_exit=any(exit.phase != 'SETTLED' for exit in evidence.delivery_exits))
    return projection, facts
