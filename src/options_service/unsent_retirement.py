"""Explicit administrator recovery; never turns absence into a broker fill."""
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import require


class RetireUnsent(EvidenceModel):
    context: ExecutionTarget
    expected_version: int=Field(ge=1)


async def retain_closed_protection(service,current,entry,proof):
    retained=current.get('protection') or {}
    wire=proof.model_dump(mode='json')
    if retained.get('session',{}).get('status')=='CLOSED' and retained.get('never_sent_cancellation')==wire:
        return False
    details=await service.protection.get(proof.original.order_group.protection_session_id,entry.context)
    require(details.session.status=='CLOSED' and details.never_sent_cancellation==proof
        and not any(leg.signed_contracts for leg in details.session.actual_legs),
        'UNSENT_RETIREMENT_UNCONFIRMED','Risk must retain the exact no-send closure before Local projects it.')
    # Keep the immutable original preparation; project the independently read
    # current Risk receipt instead of leaving a terminal round RECOVERING.
    current['protection']=details.model_dump(mode='json')
    return True


async def retire(service,round_id,request,subject,key):
    async with service.worker_lock("round:" + round_id):
        current=await service.repository.round(round_id,subject)
        entry=OptionEntryRequest.model_validate(current['entry_request'])
        old,target=entry.context,request.context
        require(old.environment==target.environment=='PAPER'
            and (old.account_id,old.broker,old.profile_id)==(target.account_id,target.broker,target.profile_id)
            and target.expected_generation>=old.expected_generation,
            'EXECUTION_TARGET_CHANGED','Retirement requires the current same PAPER account and original immutable entry.')
        await service.guard.guard(target)
        previous=current.get('unsent_retirement_command')
        if previous and previous['command_id']==key:
            require(previous['request_hash']==digest(request.model_dump(mode='json')),
                'IDEMPOTENCY_CONFLICT','The original retirement key must keep its exact request.')
        if current.get('never_sent_cancellation'):
            from ati_shared_sdk.common.options.cancel import OptionUnsentCancellation
            proof=OptionUnsentCancellation.model_validate(current['never_sent_cancellation'])
            if await retain_closed_protection(service,current,entry,proof):
                await service.repository.transition(round_id,current['state'],current)
            return await service.repository.round(round_id,subject)
        require(current['resource_version']==request.expected_version,'RESOURCE_VERSION_CONFLICT','Refresh the original round version.')
        require(current.get('preparation') is not None,'ENTRY_PREPARATION_REQUIRED','Use the original unprepared cancellation path for a monitor.')
        proof=await service.risk.retire_expired_unsent(entry)
        await retain_closed_protection(service,current,entry,proof)
        current.update(state='CANCELED',entry_counted=False,reasons=['EXPIRED_BEFORE_NATIVE_ATTEMPT'],
            never_sent_cancellation=proof.model_dump(mode='json'),
            unsent_retirement_command=dict(command_id=key,request_hash=digest(request.model_dump(mode='json'))))
        current['grant']['status']='REVOKED'
        await service.repository.transition(round_id,(await service.repository.round(round_id,subject))['state'],current)
        return await service.repository.round(round_id,subject)
