"""Owned retained facts for portfolio cards; no remote reads or inferred quotes."""
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.options.canonical import utc_datetime
from ati_shared_sdk.common.options.errors import require
from .repository import checked


async def load_basket_summaries(session, subject, basket_ids):
    if not basket_ids:
        return {}
    params={'subject':subject,**{f'basket_{i}':identity for i,identity in enumerate(basket_ids)}}
    slots=','.join(':'+f'basket_{i}' for i in range(len(basket_ids)))
    records=(await session.execute("""SELECT r.basket_id,r.round_id,r.entry_counted,r.trade_date,
        r.active_basket_id,r.state,r.resource_version,plan.plan_id,r.created_at,r.payload AS round_payload,r.payload_hash AS round_hash,p.payload,p.payload_hash,p.last_error
        FROM option_local_round r JOIN option_local_basket b ON b.basket_id=r.basket_id
        LEFT JOIN option_local_plan plan ON plan.basket_id=r.basket_id
            AND plan.version=JSON_EXTRACT(r.payload,'$.entry_request.spec.plan_version')
        LEFT JOIN option_local_performance p ON p.round_id=r.round_id
        WHERE b.subject=:subject AND r.basket_id IN ("""+slots+") ORDER BY r.round_id",params)).mappings().all()
    grouped={identity:[] for identity in basket_ids}
    for record in records:
        require(record['basket_id'] in grouped,'QUERY_SCOPE_INVALID','Portfolio summary belongs to another basket.')
        grouped[record['basket_id']].append(record)
    return grouped


def decorate_basket(item, retained, records, as_of):
    # Basket READY means only that its plan remains confirmed. Preserve the
    # latest execution outcome separately instead of hiding a blocked attempt.
    matching = [record for record in records if item.get('plan_id') is not None
                and record.get('plan_id') == item['plan_id']]
    active = [record for record in records if record['active_basket_id'] is not None]
    candidates = active or matching
    latest = max(candidates, key=lambda record: (str(record.get('created_at', '')), record['round_id']), default=None)
    item['execution_summary'] = None
    if latest is not None:
        frozen = checked(latest['round_payload'], latest['round_hash'])
        require(frozen.get('round_id') == latest['round_id'] and frozen.get('basket_id') == item['basket_id']
                and frozen.get('state') == latest['state'],
                'LOCAL_STATE_CONFLICT', 'Execution summary differs from its retained round.')
        item['execution_summary'] = dict(round_id=latest['round_id'], state=latest['state'],
            reasons=frozen.get('reasons', []), resource_version=latest['resource_version'], as_of=as_of)
    # Current draft is already hash-checked by LocalQueries. It is visibly
    # labelled as draft settings when it differs from the confirmed version.
    spec=(retained or {}).get('spec',{})
    entry=spec.get('entry_policy',{})
    schedule=entry.get('schedule') or {}
    exit_policy=spec.get('exit_policy',{})
    day=utc_datetime(as_of).astimezone(ZoneInfo('America/New_York')).date().isoformat()
    clock=lambda value:utc_datetime(value).astimezone(ZoneInfo('America/New_York')).strftime('%H:%M') if value else None
    item['trading_summary']=dict(
        source='CONFIRMED' if item.get('plan_version') is not None and spec.get('plan_version')==item['plan_version'] else 'DRAFT' if spec else 'UNCONFIGURED',
        valid_from=schedule.get('valid_from') or entry.get('trade_date'),valid_to=schedule.get('valid_to') or entry.get('trade_date'),
        entry_start=schedule.get('entry_start') or clock(entry.get('valid_from')),
        entry_end=schedule.get('entry_end') or clock(entry.get('entry_deadline')),
        mode=entry.get('mode'),daily_round_limit=entry.get('daily_round_limit'),total_round_limit=entry.get('total_round_limit'),
        overnight=exit_policy.get('overnight'),as_of=as_of)
    used=lambda record:bool(record['entry_counted'])
    reserved=lambda record:not used(record) and record['active_basket_id'] is not None
    on_day=lambda record:str(record['trade_date'])==day
    item['round_occupancy']=dict(used=sum(used(r) for r in records),reserved=sum(reserved(r) for r in records),
        daily_used=sum(used(r) and on_day(r) for r in records),daily_reserved=sum(reserved(r) and on_day(r) for r in records),trade_date=day,as_of=as_of)
    environment=(item.get('execution_target') or {}).get('environment')
    projections=[];pending=0;pending_closed=0;errors=0
    def missing_projection(record):
        nonlocal pending,pending_closed
        pending+=1
        if record['state']=='CLOSED':
            frozen=checked(record['round_payload'],record['round_hash']) if record.get('round_payload') is not None else {}
            frozen_context=(frozen.get('entry_request') or {}).get('context') or {}
            frozen_environment=frozen_context.get('environment')
            if frozen_environment is None or frozen_environment==environment:
                pending_closed+=1
    for record in records:
        if record['payload'] is None:
            missing_projection(record);continue
        value=checked(record['payload'],record['payload_hash'])
        if value.get('realized'):
            require(value.get('round_id')==record['round_id'] and value.get('basket_id')==item['basket_id'],
                'PERFORMANCE_SCOPE_INVALID','Portfolio performance identity differs from its retained round.')
        if value.get('round_version')!=record['resource_version']:
            missing_projection(record);continue
        errors+=bool(record['last_error'])
        if environment is not None and value.get('execution_target',{}).get('environment')==environment:
            projections.append(value)
    # Imported lazily because the existing performance query uses ListOptions.
    from .performance import metrics
    totals=metrics(projections)
    if pending_closed:
        # A known part is not the cumulative realized cash total. Open pending
        # attempts do not contaminate already-realized retained cash, but an
        # omitted closed round must keep both cash headlines unknown.
        totals.update(net_pnl=None,fees_cash=None)
    item['performance_summary']={key:totals[key] for key in ('closed_rounds','known_net_rounds','winning_rounds','net_pnl','fees_cash','provisional_rounds')}
    item['performance_summary'].update(environment=environment,pending_projection_rounds=pending,source_error_rounds=errors,pending_closed_rounds=pending_closed,summary_complete=not pending_closed,
        incomplete_reason='CLOSED_ROUND_PROJECTION_PENDING' if pending_closed else None,
        unrealized_pnl=None,unrealized_reason='VISIBLE_WORKSPACE_OBSERVATION_REQUIRED',as_of=as_of)
    active=item['status']=='RUNNING' or any(r['active_basket_id'] is not None for r in records)
    expiry=min((leg.get('expiry') for leg in item.get('leg_summary',[]) if leg.get('expiry')),default=None)
    end=item['trading_summary']['valid_to'] or expiry
    item['portfolio_stage']='RUNNING' if active else 'HISTORICAL' if end is not None and end<day else 'PREPARATION'
    return item

