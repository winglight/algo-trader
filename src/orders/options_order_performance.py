"""Order history bridge for exact option fills, which do not use legacy floats."""
from collections import defaultdict
from decimal import Decimal

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from ati_shared_sdk.common.options.errors import require
from .order_performance import project_order_pnl


async def enrich_option_orders(repository, records, payloads):
    scopes = defaultdict(list)
    for record, payload in zip(records, payloads, strict=True):
        if str(getattr(record, 'asset_class', '')).upper() == 'US_OPTION' or str(getattr(record, 'sec_type', '')).upper() == 'OPT':
            scopes[(record.adapter_id, record.account)].append((record, payload))
    for (adapter, account), selected in scopes.items():
        if not adapter or not account:
            continue
        selected_ids = tuple(dict.fromkeys(str(record.id) for record, _ in selected))
        placeholders = ','.join('?' for _ in selected_ids)
        # Resolve the visible orders to their original rounds in SQL. Keep
        # earlier openings within those rounds so a date window preserves basis.
        rows = await repository.fetch_all(f"""WITH selected_rounds AS (
            SELECT DISTINCT g.account_key,g.round_id FROM orders o
            JOIN option_order_leg l ON l.order_id=o.id JOIN option_order_group g ON g.group_id=l.group_id
            WHERE o.adapter_id=? AND o.account=?
              AND (o.id IN ({placeholders}) OR o.parent_order_id IN ({placeholders})))
            SELECT o.*, f.id AS financial_id,f.adapter_execution_id,f.fill_time,
            f.quantity_decimal AS quantity,f.price_decimal AS price,f.commission_decimal AS commission,
            f.price_multiplier_decimal AS price_multiplier,f.currency,f.commission_currency,
            e.payload AS fill_payload,e.payload_hash AS fill_hash,g.round_id,g.action AS option_action,
            g.status AS option_status,l.target_contracts AS planned_contracts,
            (SELECT JSON_ARRAYAGG(JSON_OBJECT('order_id',CONCAT('option-fill:',opening.id),'quantity',CAST(a.consumed_contracts AS CHAR)))
             FROM option_close_allocation a JOIN option_owned_lot lot ON lot.lot_id=a.lot_id
             JOIN order_fills opening ON opening.id=lot.order_fill_id
             WHERE a.group_id=g.group_id AND a.leg_id=l.leg_id AND a.consumed_contracts>0) AS entry_order_links
            FROM order_fills f JOIN orders o ON o.id=f.order_id
            JOIN option_execution_identity e ON e.order_fill_id=f.id
            JOIN option_order_leg l ON l.order_id=o.id JOIN option_order_group g ON g.group_id=l.group_id
            JOIN selected_rounds s ON s.account_key=g.account_key AND s.round_id=g.round_id
            WHERE o.adapter_id=? AND o.account=? AND NOT EXISTS
              (SELECT 1 FROM option_execution_identity newer WHERE newer.order_fill_id=e.order_fill_id AND newer.revision>e.revision)
            ORDER BY f.fill_time,f.id""", (adapter, account, *selected_ids, *selected_ids, adapter, account))
        facts = []
        for raw in rows:
            fill = strict_json_loads(raw['fill_payload'])
            require(digest(fill) == raw['fill_hash'] and raw['quantity'] == Decimal(0 if fill['is_bust'] else fill['contracts'])
                and raw['price'] == Decimal(fill['price']) and raw['price_multiplier'] == Decimal(fill['multiplier']),
                'FILL_AUTHORITY_CONFLICT', 'Option history differs from retained exact execution revisions.')
            if fill['is_bust']:
                continue
            # Match the allocated execution lot, including distinct partial
            # fills of one opening order at different prices. These read-only
            # identities do not create orders or financial rows.
            opening = raw['option_action']=='OPEN'
            facts.append({**raw, 'order_id': 'option-fill:'+str(raw['financial_id']) if opening else str(raw['id']),
                'parent_order_id': None if opening else raw.get('parent_order_id'), 'adapter_id': adapter,
                'position_effect': 'OPEN' if raw['option_action'] == 'OPEN' else 'CLOSE',
                'position_group_id': raw['round_id'], 'metrics_owner_id': 'options:' + raw['round_id'],
                'adapter_metadata': {}, 'raw_payload': {},
                'entry_order_links': strict_json_loads(raw['entry_order_links']) if raw['entry_order_links'] else []})
        # A malformed/unmatched round must not hide unrelated rounds' history.
        rounds = {fact['round_id'] for fact in facts}
        snapshots = {identity: PerformanceLedger([f for f in facts if f['round_id']==identity]).snapshot(
            reporting_policy='paper_matched_only' if adapter=='alpaca_paper' else 'strict') for identity in rounds}
        for record, payload in selected:
            owned = [f for f in facts if str(f['id'])==str(record.id) or str(f.get('parent_order_id'))==str(record.id)]
            if not owned:
                continue
            fees = [f['commission'] for f in owned]
            payload['commission'] = float(sum(fees, Decimal(0))) if all(f is not None for f in fees) else None
            payload['commission_source'] = 'option_fee_ledger'
            if all(str(f['id'])==str(record.id) for f in owned):
                quantity = owned[0]['planned_contracts']
                filled = sum((f['quantity'] for f in owned),Decimal(0))
                payload.update(quantity=float(quantity),filled_quantity=float(filled),
                    remaining_quantity=float(max(Decimal(0),quantity-filled)),
                    fill_price=float(sum((f['quantity']*f['price'] for f in owned),Decimal(0))/filled) if filled else None)
            if all(f['option_status']=='FILLED' for f in owned):
                payload['status']='Filled'
            identities = {f['round_id'] for f in owned}
            if len(identities)==1:
                projection = project_order_pnl(snapshots[next(iter(identities))], {str(f['order_id']) for f in owned})
                payload.update(projection, pnl_ledger_kind='OPTIONS')
