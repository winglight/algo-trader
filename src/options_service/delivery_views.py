"""Owner-scoped latest lifecycle delivery effects, separate from stock inventory."""
import re
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery
from .retained_preparation import round_preparation_session
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError,require

from .reconciliation_views import decode_cursor,encode_cursor
from .round_queries import RoundEvidenceQuery, frozen_round_metadata, round_filters, round_item_matches
from .controls import RoundControl
from pydantic import Field, field_validator
from ati_shared_sdk.common.options.account_evidence import Hash
from ati_shared_sdk.common.options.canonical import decimal_value, decimal_string


class CloseDelivery(RoundControl):
    lot_id: Hash
    event_ref: Hash
    quantity: int = Field(ge=1, le=2**53-1)
    limit_price: str

    @field_validator('limit_price')
    @classmethod
    def positive_price(cls, value):
        require(decimal_value(value)>0, 'DELIVERY_CLOSE_INVALID', 'A positive stock limit price is required.')
        return decimal_string(decimal_value(value))


async def close_delivery(service, round_id, request, subject, command_id):
    from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
    current = await service.repository.round(round_id, subject)
    body = {'round_id': round_id, **request.model_dump(mode='json')}
    async with service.repository.sessions() as session:
        await service.repository.basket(session, current['basket_id'], subject, lock=True)
        previous = await service.repository.previous(session, current['basket_id'], subject, command_id, 'DELIVERY', body)
        if previous is not None:
            return previous
    entry = OptionEntryRequest.model_validate(current['entry_request'])
    require(request.context == entry.context, 'EXECUTION_TARGET_CHANGED', 'Delivery close differs from the frozen round.')
    await service.guard.guard(entry.context)
    # The exact lot/revision is revalidated and reserved by Orders. The Local
    # authority supplies the frozen basket/round; browser scope cannot replace it.
    identity = service.repository.operation_id(current['basket_id'], subject, command_id)
    command = DeliveryCloseRequest(context=entry.context, command_id='delivery_' + identity,
        basket_id=current['basket_id'], round_id=round_id, lot_id=request.lot_id, event_ref=request.event_ref,
        quantity=request.quantity, limit_price=request.limit_price)
    return await service.controls.enqueue(round_id, request, subject, command_id, 'DELIVERY', dict(request=command.model_dump(mode='json')))


async def delivery_page(service,round_id,subject,*,cursor=None,limit=50,query=None):
    filters=query or RoundEvidenceQuery(cursor=cursor,limit=limit)
    cursor,limit=filters.cursor,filters.limit
    filter_values=round_filters(filters)
    current=await service.repository.round(round_id,subject)
    entry=OptionEntryRequest.model_validate(current['entry_request'])
    metadata=await frozen_round_metadata(service.repository,current,entry)
    scope=digest([subject,round_id,entry.context.model_dump(mode='json'),'delivery-lots',filter_values])
    position={}
    if cursor:
        position=decode_cursor(cursor,scope)
        require(set(position)=={'scope','checkpoint','after'} and all(isinstance(position.get(key),str)
            and re.fullmatch(r'[0-9a-f]{64}',position[key]) for key in ('checkpoint','after')),
            'QUERY_CURSOR_INVALID','Invalid delivery cursor.')
    if not current.get('preparation'):
        if cursor:
            raise OptionDomainError('DELIVERY_PAGE_CHANGED','Round preparation changed; refresh the first page.',status=409)
        return dict(**metadata,items=[],next_cursor=None,kind='deliveries',source_state='NOT_PREPARED',source_count=0)
    round_preparation_session(current, entry)
    query=DeliveryLotQuery(context=entry.context,basket_id=current['basket_id'],round_id=round_id,limit=limit,
        after_lot_id=position.get('after'),expected_checkpoint=position.get('checkpoint'))
    if current['state']!='CLOSED':
        await service.guard.guard(entry.context)
    page=await service.orders.delivery_lots(query)
    if current['state']!='CLOSED':
        await service.guard.guard(entry.context)
    require(page.query==query,'DELIVERY_SCOPE_CHANGED','Orders returned another delivery scope.')
    contracts={(leg.leg_id,leg.contract.contract_id) for leg in entry.spec.legs}
    require(all((item.leg_id,item.contract_id) in contracts for item in page.items),
        'DELIVERY_SCOPE_CHANGED','Delivery lots differ from the frozen option legs.')
    items=[dict(**item.model_dump(mode='json'),signed_remaining_shares=item.signed_remaining_shares,available_shares=item.available_shares) for item in page.items]
    metadata['as_of']=page.observed_at
    return dict(**metadata,resource_version=current['resource_version'],
        kind='deliveries',source_state='LIFECYCLE_ALLOCATION',items=[item for item in items if round_item_matches(metadata,filters,item,'deliveries')],
        checkpoint=page.checkpoint,source_count=len(page.items),
        next_cursor=encode_cursor(dict(scope=scope,checkpoint=page.checkpoint,after=page.next_lot_id)) if page.has_more else None)
