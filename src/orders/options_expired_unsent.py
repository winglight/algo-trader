"""Permanent local abort only with an expired command and no native attempt."""
from datetime import timezone
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.canonical import digest,utc_datetime,utc_string
from ati_shared_sdk.common.options.models import CommandAccepted,OptionOrderGroupCommand
from ati_shared_sdk.common.options.errors import require
from .options_store import lock_account,row
from .options_ownership import payload,group_event
from .options_unsent import require_no_native_effect,cancel_unsent,retained_unsent_cancellation


async def retire(service,command):
    command=OptionOrderGroupCommand.model_validate(command.model_dump(mode='json'))
    group=command.order_group
    require(group.execution_target.environment=='PAPER' and group.action=='OPEN',
        'UNSENT_RETIREMENT_FORBIDDEN','This recovery is restricted to expired PAPER openings.')
    details=await service.risk.get(group.protection_session_id,group.execution_target)
    require(details.entry_authorization is not None and details.entry_authorization.command==command,
        'UNSENT_CANCELLATION_INVALID','Risk must retain the exact original prepared opening.')
    async with service.repository.sessions() as session:
        await lock_account(session,group.execution_target)
        state=await row(session,'SELECT * FROM option_order_group WHERE account_key=:key AND group_id=:id FOR UPDATE',
            dict(key=account_key(group.execution_target),id=group.order_group_id))
        require(state is not None and state['payload_hash']==command.payload_hash and payload(state['request'])==command.model_dump(mode='json'),
            'DISPATCH_COMMAND_MISMATCH','The original admitted command must match exactly.')
        if state['admission_phase']=='ABORTED':
            return await retained_unsent_cancellation(session,state)
        now=(await row(session,'SELECT UTC_TIMESTAMP(6) AS now',{}))['now'].replace(tzinfo=timezone.utc)
        require(now>=utc_datetime(command.expires_at),'ORDER_MAY_HAVE_BEEN_SENT','Unexpired commands cannot use this recovery.')
        await require_no_native_effect(session,state)
        native=await row(session,'SELECT group_id FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id',
            dict(key=state['account_key'],id=state['group_id']))
        siblings=await row(session,'SELECT COUNT(*) AS n FROM option_order_group WHERE account_key=:key AND session_id=:session',
            dict(key=state['account_key'],session=group.protection_session_id))
        require(native is None and siblings['n']==1,'ORDER_MAY_HAVE_BEEN_SENT','Native attempts or other round groups require full broker reconciliation.')
        require(state['status'] in {'PENDING','SENDING','SUBMISSION_UNKNOWN'} and state['admission_phase'] in {'PENDING','AUTHORIZED'},
            'DISPATCH_STATE_CHANGED','Only an unresolved original opening may be permanently aborted.')
        # Runner rechecks the expired command under its begin transaction.
        # A delayed request cannot acquire send authority after this boundary.
        state.update(status='PENDING',admission_phase='PENDING')
        await session.execute("UPDATE option_order_group SET status='PENDING',admission_phase='PENDING' WHERE group_id=:id",dict(id=state['group_id']))
        # Receipt recovery can already have recorded expiry at this version.
        # Retirement is a separate proof boundary; preserve both audit events.
        await group_event(session,state,'UNSENT_RETIREMENT_VERIFIED',dict(command_hash=command.payload_hash,expires_at=command.expires_at))
        request=OptionCancelRequest(context=group.execution_target,command_id='never-sent-'+digest(command.payload_hash),
            expected_version=state['resource_version'],reason='EXPIRED_BEFORE_NATIVE_ATTEMPT')
        accepted=CommandAccepted(command_id=request.command_id,status='ACCEPTED',resource_id=state['group_id'],
            resource_version=state['resource_version']+1,status_url='/internal/options/v1/order-groups/'+state['group_id'],
            correlation_id=digest([state['account_key'],request.command_id]))
        await cancel_unsent(session,state,command,request,issuer='risk',details=details,accepted=accepted,
            request_hash=digest([state['group_id'],'risk',request.model_dump(mode='json')]))
        state.update(status='CANCELED',admission_phase='ABORTED')
        return await retained_unsent_cancellation(session,state)
