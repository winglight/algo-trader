"""Owner-scoped lifecycle and proven stock-exit facts in the Orders snapshot."""

from datetime import timezone

from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import decimal_string, decimal_value, utc_string
from ati_shared_sdk.common.options.errors import require

from .delivery_close import DeliveryCloseRepository, delivery_balances
from .options_lifecycle_allocation import latest
from .options_store import row


async def round_financial_facts(session, query):
    target = query.context
    effects = []
    for receipt in await latest(session, target):
        choices = [item for item in receipt.attributions if (item.basket_id, item.round_id) == (query.basket_id, query.round_id)]
        if not choices:
            continue
        event = receipt.event
        effects.append(dict(context=target.model_dump(mode='json'), source=event.source, activity_id=event.activity_id,
            event_ref=event.revision_ref, revision=event.revision, kind=event.kind, effective_at=event.effective_at,
            effective_date=event.effective_date, attributions=[item.model_dump(mode='json') for item in choices]))
    balances = [lot for lot in await delivery_balances(session, target)
        if (lot.basket_id, lot.round_id) == (query.basket_id, query.round_id)]
    lots = {lot.lot_id: lot for lot in balances}
    records = (await session.execute('SELECT * FROM order_delivery_close WHERE account_key=:key ORDER BY command_id LIMIT 10001',
        dict(key=account_key(target)))).mappings().all()
    require(len(records) <= 10000, 'PERFORMANCE_EVIDENCE_LIMIT', 'Delivery exit evidence exceeds its bounded snapshot.')
    exits, count = [], 0
    for stored in records:
        request = DeliveryCloseRepository.request(stored)
        if (request.basket_id, request.round_id) != (query.basket_id, query.round_id):
            continue
        # Pending zero-consumption intents may outlive a native reversal and
        # have no financial effect. Reserved/executed conflicts already fail
        # in delivery_balances and cannot silently disappear.
        if request.lot_id not in lots and not stored['reserved_quantity'] and not stored['consumed_quantity']:
            continue
        lot = lots[request.lot_id]
        fills = []
        if stored['phase'] == 'SETTLED' and stored['consumed_quantity']:
            from ati_shared_sdk.common.options.stock_control import StockReflectionEvidence
            from ati_shared_sdk.common.options.canonical import strict_json_loads
            reflection = await row(session, 'SELECT evidence_payload FROM order_cash_reflection WHERE account_key=:key AND order_id=:order',
                dict(key=account_key(target), order=stored['order_id']))
            # delivery_balances verified the retained Risk receipt, original
            # native proof and exact local fills against this reflection.
            proof = StockReflectionEvidence.model_validate(strict_json_loads(reflection['evidence_payload']))
            for execution in proof.fills:
                count += 1
                require(count <= 10000, 'PERFORMANCE_EVIDENCE_LIMIT', 'Stock executions exceed the bounded snapshot.')
                source = await row(session, 'SELECT fill_time,commission_decimal,commission_currency FROM order_fills WHERE id=:id AND order_id=:order',
                    dict(id=execution.fill_id, order=stored['order_id']))
                require(source is not None and source['fill_time'] is not None,
                        'PERFORMANCE_STOCK_INVALID', 'Stock execution needs its retained native execution time.')
                fee = decimal_string(source['commission_decimal']) if source['commission_decimal'] is not None and source['commission_currency'] == 'USD' else None
                fills.append(dict(fill_id='stock-' + str(execution.fill_id), broker_execution_id=execution.broker_execution_id,
                    quantity=int(decimal_value(execution.quantity)), price=execution.price,
                    effective_at=utc_string(source['fill_time'].replace(tzinfo=timezone.utc)),
                    fee_cash=fee, fee_status='UNKNOWN' if fee is None else 'PROVISIONAL'))
        exits.append(dict(request=request.model_dump(mode='json'), lot=lot.model_dump(mode='json'),
            order_id=stored['order_id'], phase=stored['phase'], closed_shares=stored['consumed_quantity'],
            settlement_ref=stored['terminal_ref'], executions=fills))
    return {key: value for key, value in dict(lifecycle_effects=effects,
        delivery_lots=[lot.model_dump(mode='json') for lot in balances], delivery_exits=exits).items() if value}
