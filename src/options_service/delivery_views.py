"""Owner-scoped latest lifecycle delivery effects, separate from stock inventory."""
import re
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.delivery_lots import DeliveryLotQuery
from ati_shared_sdk.common.options.entry_client import OptionEntryPrepared
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError,require

from .reconciliation_views import decode_cursor,encode_cursor


async def delivery_page(service,round_id,subject,*,cursor=None,limit=50):
    current=await service.repository.round(round_id,subject)
    entry=OptionEntryRequest.model_validate(current['entry_request'])
    scope=digest([subject,round_id,entry.context.model_dump(mode='json'),'delivery-lots'])
    position={}
    if cursor:
        position=decode_cursor(cursor,scope)
        require(set(position)=={'scope','checkpoint','after'} and all(isinstance(position.get(key),str)
            and re.fullmatch(r'[0-9a-f]{64}',position[key]) for key in ('checkpoint','after')),
            'QUERY_CURSOR_INVALID','Invalid delivery cursor.')
    if not current.get('preparation'):
        if cursor:
            raise OptionDomainError('DELIVERY_PAGE_CHANGED','Round preparation changed; refresh the first page.',status=409)
        return dict(items=[],next_cursor=None,round_id=round_id,basket_id=current['basket_id'],kind='deliveries',source_state='NOT_PREPARED')
    OptionEntryPrepared.model_validate(current['preparation']).check(entry)
    query=DeliveryLotQuery(context=entry.context,basket_id=current['basket_id'],round_id=round_id,limit=limit,
        after_lot_id=position.get('after'),expected_checkpoint=position.get('checkpoint'))
    await service.guard.guard(entry.context)
    page=await service.orders.delivery_lots(query)
    await service.guard.guard(entry.context)
    require(page.query==query,'DELIVERY_SCOPE_CHANGED','Orders returned another delivery scope.')
    contracts={(leg.leg_id,leg.contract.contract_id) for leg in entry.spec.legs}
    require(all((item.leg_id,item.contract_id) in contracts for item in page.items),
        'DELIVERY_SCOPE_CHANGED','Delivery lots differ from the frozen option legs.')
    return dict(round_id=round_id,basket_id=current['basket_id'],execution_target=entry.context.model_dump(mode='json'),
        kind='deliveries',source_state='LIFECYCLE_ALLOCATION',items=[item.model_dump(mode='json') for item in page.items],
        checkpoint=page.checkpoint,as_of=page.observed_at,
        next_cursor=encode_cursor(dict(scope=scope,checkpoint=page.checkpoint,after=page.next_lot_id)) if page.has_more else None)
