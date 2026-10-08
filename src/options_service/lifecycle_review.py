"""User-authorized lifecycle attribution through the existing durable controls."""
from pydantic import Field, model_validator

from ati_shared_sdk.common.options.account_evidence import Hash
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.lifecycle_allocation import LifecycleAllocationRequest, LifecycleLotChoice
from ati_shared_sdk.common.options.lifecycle_review import LifecycleReviewQuery
from .controls import RoundControl
from .repository import checked


class ReviewLifecycle(RoundControl):
    event_ref: Hash
    previous_event_ref: Hash | None
    review_hash: Hash
    allocations: list[LifecycleLotChoice] = Field(max_length=1000)

    @model_validator(mode='after')
    def unique_choices(self):
        require(len({item.lot_id for item in self.allocations})==len(self.allocations) and bool(self.reason.strip()),
            'LIFECYCLE_ALLOCATION_INVALID','Select each lot once and provide the review reason.')
        return self


async def review_lifecycle(service, round_id, subject, event_ref):
    current=await service.repository.round(round_id,subject)
    entry=OptionEntryRequest.model_validate(current['entry_request'])
    await service.guard.guard(entry.context)
    proof=await service.orders.review_lifecycle(LifecycleReviewQuery(context=entry.context,event_ref=event_ref))
    await service.guard.guard(entry.context)
    require(proof.event.contract_id in {leg.contract.contract_id for leg in entry.spec.legs},
        'LIFECYCLE_SCOPE_CHANGED','The event is outside this round’s frozen contracts.')
    identities={lot.round_id for lot in proof.lots}
    if proof.previous:
        identities.update(item.round_id for item in proof.previous.attributions)
    identities=sorted(identities)
    owned={}
    if identities:
        params={f'id{index}':value for index,value in enumerate(identities)}
        placeholders=','.join(':'+key for key in params)
        async with service.repository.sessions() as session:
            records=await session.execute(f'''SELECT r.round_id,r.basket_id,r.payload,r.payload_hash FROM option_local_round r
                JOIN option_local_basket b ON b.basket_id=r.basket_id
                WHERE b.subject=:subject AND r.round_id IN ({placeholders})''',dict(subject=subject,**params))
            for record in records.mappings().all():
                state=checked(record['payload'],record['payload_hash'])
                frozen=OptionEntryRequest.model_validate(state['entry_request'])
                if frozen.context==entry.context and frozen.spec.basket_id==record['basket_id']:
                    owned[record['round_id']]=(record['basket_id'],{leg.leg_id:leg.contract.contract_id for leg in frozen.spec.legs})
    def permitted(item):
        identity=owned.get(item.round_id)
        return identity is not None and identity[0]==item.basket_id and identity[1].get(item.leg_id)==item.contract_id
    lots=[lot.model_dump(mode='json') for lot in proof.lots if permitted(lot)]
    previous=proof.previous
    reasons=[]
    if previous and not all(permitted(item) for item in previous.attributions):
        reasons.append('LIFECYCLE_PREVIOUS_OWNER_REQUIRED')
    if previous and previous.event.revision==proof.event.revision:
        reasons.append('LIFECYCLE_ALREADY_ALLOCATED')
    quantity=abs(proof.event.signed_option_contracts_delta)
    if quantity and sum(lot['available_contracts'] for lot in lots)<quantity:
        reasons.append('LIFECYCLE_OWNED_QUANTITY_INSUFFICIENT')
    if not quantity and previous is None:
        reasons.append('LIFECYCLE_PREVIOUS_ALLOCATION_REQUIRED')
    value=dict(round_id=round_id,basket_id=current['basket_id'],context=entry.context.model_dump(mode='json'),
        resource_version=current['resource_version'],event={**proof.event.model_dump(mode='json'),'event_ref':proof.event.revision_ref},
        previous_event_ref=previous.event.revision_ref if previous else None,
        previous_attributions=[item.model_dump(mode='json') for item in previous.attributions if permitted(item)] if previous else [],
        lots=lots,can_allocate=not reasons,reasons=reasons)
    value['review_hash']=digest([subject,value])
    return dict(**value,account_as_of=proof.account_as_of,observed_at=proof.observed_at)


async def allocate_lifecycle(service, round_id, request, subject, command_id):
    current=await service.repository.round(round_id,subject)
    body={'round_id':round_id,**request.model_dump(mode='json')}
    # Recover the original accepted intent before rereading a now-changed event.
    async with service.repository.sessions() as session:
        await service.repository.basket(session,current['basket_id'],subject,lock=True)
        prior=await service.repository.previous(session,current['basket_id'],subject,command_id,'LIFECYCLE',body)
        if prior is not None:
            return prior
    review=await review_lifecycle(service,round_id,subject,request.event_ref)
    if not (review['can_allocate'] and review['review_hash']==request.review_hash
        and review['previous_event_ref']==request.previous_event_ref
        and review['resource_version']==request.expected_version):
        raise OptionDomainError('LIFECYCLE_REVIEW_CHANGED','Lifecycle evidence or ownership changed; review the current revision again.',status=409)
    candidates={lot['lot_id']:lot['available_contracts'] for lot in review['lots']}
    require(all(choice.lot_id in candidates and choice.contracts<=candidates[choice.lot_id] for choice in request.allocations)
        and sum(choice.contracts for choice in request.allocations)==abs(review['event']['signed_option_contracts_delta']),
        'LIFECYCLE_ALLOCATION_INVALID','Selected owned lots must exactly cover the native option retirement quantity.')
    identity=service.repository.operation_id(current['basket_id'],subject,command_id)
    command=LifecycleAllocationRequest(context=request.context,command_id='lifecycle_review_'+identity,
        event_ref=request.event_ref,previous_event_ref=request.previous_event_ref,allocations=request.allocations)
    return await service.controls.enqueue(round_id,request,subject,command_id,'LIFECYCLE',dict(request=command.model_dump(mode='json')))
