"""No-send proof for a close which expired before durable Orders intake."""
from datetime import timezone
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.unaccepted_close import UnacceptedCloseProof
from .options_store import lock_account, row


async def prove(service, command):
    group = command.order_group
    require(group.action != 'OPEN', 'UNACCEPTED_CLOSE_INVALID', 'Only reduction absence can be proved.')
    details = await service.risk.get(group.protection_session_id, group.execution_target)
    require(details.close_authorization is not None and details.close_authorization.command == command,
        'CLOSE_PERMIT_MISMATCH', 'Risk must retain this exact close command.')
    async with service.repository.sessions() as session:
        await lock_account(session, group.execution_target)
        now = (await row(session, 'SELECT UTC_TIMESTAMP(6) AS now', {}))['now'].replace(tzinfo=timezone.utc)
        require(now >= utc_datetime(command.expires_at), 'ORDER_MAY_HAVE_BEEN_SENT', 'An unexpired intake can still arrive.')
        params = dict(key=account_key(group.execution_target), id=group.order_group_id)
        admitted = await row(session, 'SELECT group_id FROM option_order_group WHERE account_key=:key AND group_id=:id', params)
        attempted = await row(session, 'SELECT group_id FROM broker_option_dispatch WHERE account_key=:key AND group_id=:id', params)
        require(admitted is None and attempted is None, 'ORDER_MAY_HAVE_BEEN_SENT',
            'Admitted groups or native attempts require their existing reconciliation path.')
        # Intake checks command expiry under the same account lock. A delayed
        # request can never admit this command after the permanent proof.
        return UnacceptedCloseProof(original=command, checked_at=utc_string(now))
