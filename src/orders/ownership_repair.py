"""Explicit, audited annotation repair from a closed set of native executions.

Never changes prices, fees, execution IDs, timestamps or execution account facts.
The caller locks and backs up the selected rows before applying the returned plan.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from ati_shared_sdk.common.trade_attribution import FilledOrderSnapshot, build_close_order_attributions


def _json(value):
    return json.loads(value) if isinstance(value, str) else deepcopy(value or {})


def build_ownership_repair(orders, fills):
    by_id={int(o['id']):o for o in orders}
    snapshots=[]; parent={}; native={}; balance=defaultdict(Decimal); facts=[]
    for f in fills:
        o=by_id[int(f['order_id'])];m=_json(f['adapter_metadata'])
        e=(((m.get('extensions') or {}).get('accounting') or {}).get('executionEvidence') or {})
        account=e.get('account');contract=e.get('contractId');exec_id=e.get('sourceExecutionId')
        if not account or not contract or not exec_id or str(exec_id)!=str(f['adapter_execution_id']):
            raise ValueError('repair_requires_original_native_account_contract_execution')
        if o.get('account') and o['account']!=account:
            raise ValueError('repair_native_account_conflict')
        effect=str(o.get('position_effect') or '').upper()
        if effect not in {'OPEN','CLOSE','REDUCE'}:raise ValueError('repair_requires_declared_position_effect')
        qty=Decimal(str(f['quantity']));side=str(o.get('side') or o.get('action')).upper()
        if qty<=0 or side not in {'BUY','SELL'}:raise ValueError('repair_invalid_execution_quantity')
        key=(f['adapter_id'],account,str(contract));balance[key]+=qty*(1 if side=='BUY' else -1)
        identity=f"{o['id']}/{exec_id}"
        if identity in parent:raise ValueError('repair_duplicate_execution')
        parent[identity]=str(o['id']);native[int(o['id'])]=account
        payload=_json(o.get('raw_payload'));intent=payload.get('metadata') or {}
        owner=intent.get('metrics_owner_id') or intent.get('metricsOwnerId') or o.get('metrics_owner_id') or o.get('strategy')
        at=f['fill_time'];at=datetime.fromisoformat(at.replace('Z','+00:00')) if isinstance(at,str) else at
        if at.tzinfo is None:at=at.replace(tzinfo=timezone.utc)
        snapshots.append(FilledOrderSnapshot(order_id=identity,symbol=o['symbol'],account=account,
            side=side,quantity=float(qty),executed_at=at,strategy_id=owner,strategy_name=o.get('strategy_name'),
            current_position=0 if effect=='OPEN' else None,close_only=effect!='OPEN',contract_fingerprint=f'conid:{contract}'))
        facts.append({k:f[k] for k in ['order_id','adapter_id','adapter_execution_id','fill_time','quantity','price','commission']})
    if any(balance.values()):raise ValueError('repair_requires_complete_closed_native_episodes')
    source_hash=hashlib.sha256(json.dumps(facts,sort_keys=True,default=str).encode()).hexdigest()
    attributed=build_close_order_attributions(snapshots);grouped=defaultdict(list)
    for identifier,attribution in attributed.items():
        for link in attribution.entry_links:
            data=link.as_dict();data['order_id']=parent[str(link.order_id)];grouped[int(parent[identifier])].append(data)
    updates=[]
    for oid,links in grouped.items():
        o=by_id[oid];qty=sum(Decimal(str(l['quantity'])) for l in links)
        closed=sum(Decimal(str(f['quantity'])) for f in fills if int(f['order_id'])==oid)
        if qty!=closed:raise ValueError('repair_incomplete_native_close_matching')
        owners={l.get('strategy_id') for l in links}
        if len(owners)!=1 or None in owners:raise ValueError('repair_requires_unambiguous_entry_owner')
        owner=next(iter(owners));name=next((l.get('strategy_name') for l in links if l.get('strategy_name')),owner)
        audit={'version':'native-ownership-repair.v1','sourceHash':source_hash,
               'previousOrderOwner':o.get('strategy'),'previousOrderLinks':_json(o.get('entry_order_links'))}
        raw=_json(o.get('raw_payload'));metadata=dict(raw.get('metadata') or {})
        metadata['ownershipRepair']=audit;metadata['performanceEntryLinks']=links;raw['metadata']=metadata
        corrections=[]
        for f in fills:
            if int(f['order_id'])!=oid:continue
            m=_json(f['adapter_metadata']);a=m['extensions']['accounting'];prior=deepcopy(a.get('ownership') or {})
            a['ownership']={**prior,'ownerId':owner,'entryLinks':links}
            a['ownershipRepair']={**audit,'previousOwnership':prior}
            corrections.append({'adapter_id':f['adapter_id'],'adapter_execution_id':f['adapter_execution_id'],'adapter_metadata':m})
        updates.append({'id':oid,'account':native[oid],'strategy':owner,'strategy_name':name,
            'metrics_owner_id':owner,'entry_order_links':links,'entry_strategy_ids':[owner],
            'entry_strategy_names':[name],'position_opened_at':min(l['opened_at'] for l in links),
            'position_side':'Long' if links[0]['side']=='BUY' else 'Short','raw_payload':raw,'fills':corrections})
    return {'sourceHash':source_hash,'orders':updates}
