"""Round-scoped observations of existing reconciliation and lifecycle facts."""
import base64
from datetime import datetime, timezone

from ati_shared_sdk.common.options.canonical import canonical_bytes, decimal_string, decimal_value, digest, exact_sum, strict_json_loads, utc_datetime, utc_string
from .retained_preparation import round_preparation_session
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationQuery
from .execution_views import round_orders_evidence
from .round_queries import RoundEvidenceQuery, frozen_round_metadata, round_filters, round_item_matches


def decode_cursor(value, scope):
    try:
        cursor=strict_json_loads(base64.b64decode(value,altchars=b'-_',validate=True))
        require(isinstance(cursor,dict) and cursor.get('scope')==scope,'QUERY_CURSOR_INVALID','Cursor belongs to another round view.')
        return cursor
    except (ValueError,TypeError,KeyError):
        require(False,'QUERY_CURSOR_INVALID','Invalid round cursor.')


def encode_cursor(value):
    return base64.urlsafe_b64encode(canonical_bytes(value)).decode()


def owned_lifecycle_receipt(receipt, basket_id, round_id, *, detail=False, affected_lots=()):
    """Project one historical revision without revealing other baskets' facts."""
    own=[item for item in receipt.attributions if (item.basket_id,item.round_id)==(basket_id,round_id)]
    affected=[item for item in affected_lots if (item.basket_id,item.round_id)==(basket_id,round_id)]
    if not own and not affected:
        return None
    event=receipt.event
    value=dict(sequence=receipt.financial_sequence,event_ref=event.revision_ref,kind=event.kind,source=event.source,
        revision=event.revision,correction_of_revision=event.correction_of_revision,contract_id=event.contract_id,
        effective_at=event.effective_at,effective_date=event.effective_date,allocated_at=receipt.allocated_at,
        disposition=receipt.disposition,review_required=any(item.delivered_shares!=0 or decimal_value(item.cash_delta)!=0 for item in own),
        signed_option_contracts_delta=sum(item.signed_option_contracts_delta for item in own),
        delivered_shares=sum(item.delivered_shares for item in own),cash_delta=decimal_string(exact_sum(decimal_value(item.cash_delta) for item in own)),
        reversed=not own and bool(affected))
    if detail:
        # A native event may span several baskets. Never expose another
        # basket's quantities, lot IDs or original allocation choices.
        value.update(attributions=[item.model_dump(mode='json') for item in own],affected_lots=[item.model_dump(mode='json') for item in affected],
            previous_event_ref=receipt.request.previous_event_ref,account_checkpoint=receipt.account_checkpoint,
            request_hash=receipt.request_hash,command_id=receipt.request.command_id)
    return value


async def lifecycle_page(service, round_id, subject, *, cursor=None, limit=50, sequence=None, query=None):
    filters = query or RoundEvidenceQuery(cursor=cursor, limit=limit)
    cursor, limit = filters.cursor, filters.limit
    filter_values = round_filters(filters)
    current=await service.repository.round(round_id,subject)
    entry=OptionEntryRequest.model_validate(current['entry_request'])
    metadata=await frozen_round_metadata(service.repository,current,entry)
    scope=digest([subject,round_id,entry.context.model_dump(mode='json'),'lifecycle',filter_values])
    after=0
    if cursor:
        position=decode_cursor(cursor,scope)
        require(set(position)=={'scope','after'} and type(position['after']) is int and 0 < position['after'] <= 2**53-1,
            'QUERY_CURSOR_INVALID','Invalid lifecycle sequence.')
        after=position['after']
    if sequence is not None:
        after,limit=sequence-1,1
    if not current.get('preparation'):
        if sequence is not None:
            raise OptionDomainError('LIFECYCLE_RECEIPT_NOT_FOUND','This round has no matching lifecycle receipt.',status=404)
        return dict(**metadata,items=[],next_cursor=None,kind='lifecycle',source_state='NOT_PREPARED',source_count=0)
    round_preparation_session(current, entry)
    query=LifecycleAllocationQuery(context=entry.context,after_sequence=after,limit=limit)
    if current['state']!='CLOSED':
        await service.guard.guard(entry.context)
    page=await service.orders.lifecycle_allocations(query)
    if current['state']!='CLOSED':
        await service.guard.guard(entry.context)
    require(page.query==query,'LIFECYCLE_SCOPE_CHANGED','Orders returned another lifecycle query.')
    items=[]
    for receipt in page.receipts:
        if sequence is not None and receipt.financial_sequence!=sequence:
            continue
        value=owned_lifecycle_receipt(receipt,current['basket_id'],round_id,detail=sequence is not None,
            affected_lots=page.affected_lots.get(receipt.event.revision_ref,()))
        if value is not None and (sequence is not None or round_item_matches(metadata,filters,value,'lifecycle')):
            items.append(value)
    if sequence is not None:
        if not items:
            raise OptionDomainError('LIFECYCLE_RECEIPT_NOT_FOUND','This round has no matching lifecycle receipt.',status=404)
        return dict(round_id=round_id,basket_id=current['basket_id'],execution_target=entry.context.model_dump(mode='json'),receipt=items[0])
    return dict(**metadata,
        kind='lifecycle',items=items,next_cursor=encode_cursor(dict(scope=scope,after=page.next_sequence)) if page.has_more else None,
        source_state='LIFECYCLE_ARCHIVE',account_sequence=page.next_sequence,source_count=len(page.receipts))


async def reconciliation_page(service, round_id, subject, *, cursor=None, limit=50, query=None):
    filters = query or RoundEvidenceQuery(cursor=cursor, limit=limit)
    cursor, limit = filters.cursor, filters.limit
    filter_values = round_filters(filters)
    current,entry,evidence=await round_orders_evidence(service,round_id,subject)
    metadata=await frozen_round_metadata(service.repository,current,entry)
    items=[]
    def issue(kind,source,identity,reasons,**facts):
        items.append(dict(kind=kind,source=source,identity=identity,reasons=list(reasons),facts=facts))
    sources=dict(orders=None,guardian=None,account=None)
    reconciliation=None
    if evidence is None:
        issue('NOT_PREPARED','Local',round_id,['ROUND_NOT_PREPARED'])
    else:
        orders=evidence.protection
        sources['orders']=dict(as_of=orders.ownership.as_of,checkpoint=orders.checkpoint,financial_sequence=orders.financial_sequence,raw_sequence=orders.raw_sequence)
        reconciliation=dict(complete=orders.ownership.complete,as_of=orders.ownership.as_of,quality_reasons=orders.ownership.quality_reasons)
        for group in orders.groups:
            value=group.order_group
            if value.status in {'SUBMISSION_UNKNOWN','SENDING','CANCEL_PENDING','PENDING'} or group.progress_reasons:
                issue('ORDER_PENDING','Orders',value.order_group_id,group.progress_reasons,status=value.status,action=value.action,
                    command_id=value.command_id,dispatch_attempted=group.dispatch_attempted)
        if orders.ownership.quality_reasons:
            issue('OWNERSHIP_GAP','Orders',round_id,orders.ownership.quality_reasons)
        details=None
        if service.protection is None:
            issue('SOURCE_UNAVAILABLE','Guardian',round_id,['PROTECTION_UNCONFIGURED'])
        else:
            prepared=round_preparation_session(current, entry)
            if current['state']!='CLOSED':
                await service.guard.guard(entry.context)
            try:
                details=await service.protection.get(prepared.protection_session_id,entry.context)
            except OptionDomainError as exc:
                issue('SOURCE_UNAVAILABLE','Guardian',round_id,[exc.code])
            if current['state']!='CLOSED':
                await service.guard.guard(entry.context)
            if details is not None:
                require(details.spec==entry.spec and details.session.round_id==round_id and details.session.execution_target==entry.context
                    and details.session.protection_session_id==prepared.protection_session_id,
                    'PROTECTION_SCOPE_CHANGED','Guardian returned another round.')
        if details is not None:
            session=details.session
            sources['guardian']=dict(state=session.status,version=session.resource_version,lease_expires_at=session.lease_expires_at,
                last_evaluated_at=details.last_evaluation.evaluated_at if details.last_evaluation else None)
            if details.health_reasons:
                issue('PROTECTION_GAP','Guardian',session.protection_session_id,details.health_reasons,status=session.status,
                    lease_expires_at=session.lease_expires_at)
            account=details.account_evidence
            if account is None:
                issue('SOURCE_UNAVAILABLE','Account',round_id,['ACCOUNT_EVIDENCE_UNAVAILABLE'])
            else:
                require(account.observation.execution_target==entry.context,'ACCOUNT_SCOPE_CHANGED','Account evidence belongs to another context.')
                sources['account']=dict(as_of=account.observation.as_of,recorded_at=account.recorded_at,checkpoint=account.checkpoint,
                    complete=account.complete,lifecycle_complete=account.observation.lifecycle_complete,executions_complete=account.observation.executions_complete)
                contracts={leg.contract.contract_id for leg in entry.spec.legs}
                now=datetime.now(timezone.utc)
                if (now-utc_datetime(account.observation.as_of)).total_seconds()>5:
                    issue('SOURCE_STALE','Account',round_id,['ACCOUNT_SNAPSHOT_STALE'],as_of=account.observation.as_of)
                if account.blocking_reasons:
                    issue('ACCOUNT_GAP','Account',round_id,account.blocking_reasons)
                for diff in account.position_diffs:
                    if diff.contract_id not in contracts or (not diff.blocking_reasons and diff.unallocated_signed_contracts==0):
                        continue
                    own_quantity=sum(lot.signed_remaining_contracts for lot in orders.lots if lot.contract_id==diff.contract_id)
                    issue('POSITION_DIFF','Account',diff.contract_id,diff.blocking_reasons,round_signed_contracts=own_quantity,
                        broker_signed_contracts=diff.broker_signed_contracts,account_owned_signed_contracts=diff.owned_signed_contracts,
                        unallocated_signed_contracts=diff.unallocated_signed_contracts)
                for event in account.observation.lifecycle_events:
                    if event.contract_id in contracts and event.revision_ref in account.unallocated_lifecycle:
                        issue('UNALLOCATED_LIFECYCLE','Account',event.contract_id,['LIFECYCLE_OWNERSHIP_REQUIRED'],
                            event_ref=event.revision_ref,kind=event.kind,revision=event.revision,effective_at=event.effective_at,effective_date=event.effective_date)
    items=[item for item in items if round_item_matches(metadata,filters,item,'reconciliation')]
    scope=digest([subject,round_id,'reconciliation',filter_values])
    # Orders checkpoint includes each read's observation time. Financial/raw
    # sequences and displayed facts, rather than read time, bind pagination.
    checkpoint=digest(dict(items=items,orders={key:value for key,value in (sources['orders'] or {}).items() if key not in {'as_of','checkpoint'}},
        guardian=sources['guardian'],account=sources['account']))
    offset=0
    if cursor:
        position=decode_cursor(cursor,scope)
        require(set(position)=={'scope','checkpoint','offset'} and type(position['offset']) is int and position['offset']>0,
            'QUERY_CURSOR_INVALID','Invalid reconciliation cursor.')
        if position['checkpoint']!=checkpoint:
            raise OptionDomainError('RECONCILIATION_PAGE_CHANGED','Evidence changed; refresh the first page.',status=409)
        offset=position['offset']
        require(offset<len(items),'QUERY_CURSOR_INVALID','Cursor exceeds the current reconciliation view.')
    return dict(**metadata,
        kind='reconciliation',items=items[offset:offset+limit],next_cursor=encode_cursor(dict(scope=scope,checkpoint=checkpoint,offset=offset+limit)) if offset+limit<len(items) else None,
        checkpoint=checkpoint,reconciliation=reconciliation,evidence_sources=sources,source_state='ORDERS' if evidence else 'NOT_PREPARED',
        checked_at=utc_string(datetime.now(timezone.utc)))
