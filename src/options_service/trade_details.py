"""Readable per-leg execution history from the round's exact retained fills."""
from decimal import Decimal, localcontext
from ati_shared_sdk.common.options.canonical import decimal_string


def trade_details(spec, evidence):
    actions = {item.order_group.order_group_id:item.order_group.action for item in evidence.protection.groups}
    fees = {fee.fill_id:fee for fee in evidence.fee_revisions}
    result = []
    with localcontext() as context:
        context.prec = 160
        for leg in spec.legs:
            fills = [f for f in evidence.fills if f.leg_id==leg.leg_id and not f.is_bust]
            opens = [f for f in fills if actions[f.order_group_id]=='OPEN']
            closes = [f for f in fills if actions[f.order_group_id]!='OPEN']
            def average(values):
                quantity = sum(f.contracts for f in values)
                return format(sum((Decimal(f.price)*f.contracts for f in values),Decimal(0))/quantity, '.6f').rstrip('0').rstrip('.') if quantity else None
            fee_cash = sum((Decimal(fees[f.fill_id].fee_cash) for f in fills),Decimal(0)) if all(f.fill_id in fees for f in fills) else None
            result.append(dict(leg_id=leg.leg_id,contract=leg.contract.model_dump(mode='json'),
                opened_contracts=sum(f.contracts for f in opens),closed_contracts=sum(f.contracts for f in closes),
                entry_average=average(opens),exit_average=average(closes),
                first_fill_at=min((f.effective_at for f in fills),default=None),
                last_fill_at=max((f.effective_at for f in fills),default=None),
                fees_cash=decimal_string(fee_cash) if fee_cash is not None else None))
    return result
