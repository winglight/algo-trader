"""Restore read/reduction transport without rewriting a round's financial scope."""
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecovery
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.models import ExecutionTarget


class RecoverRoundConnection(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=1)


async def recover_connection(service, round_id, request, subject, key):
    body = dict(round_id=round_id, **request.model_dump(mode='json'))
    async with service.worker_lock('round:' + round_id):
        current = await service.repository.round(round_id, subject)
        entry = OptionEntryRequest.model_validate(current['entry_request'])
        recovery = OptionConnectionRecovery(original=entry.context, current=request.context)
        await service.guard.guard(request.context)
        async with service.repository.sessions() as session:
            prior = await service.repository.previous(session, current['basket_id'], subject, key, 'RECOVER_CONNECTION', body)
        require(prior is not None or current['resource_version'] == request.expected_version,
                'RESOURCE_VERSION_CONFLICT', 'Refresh the retained round version before restoring its connection.')
        require(current.get('preparation') is not None and current.get('entry_counted') is True,
                'RECOVERY_POSITION_REQUIRED', 'Connection recovery requires an existing prepared round with an actual entry.')
        require(current['state'] not in {'CLOSED', 'CANCELED'}, 'ROUND_TERMINAL', 'This round no longer needs a position connection.')
        receipt = (await service.guard.client.recover_option_context(recovery)).model_dump(mode='json')
        if prior is not None:
            require(prior['connection_id'] == receipt['connection_id'], 'EXECUTION_TARGET_CHANGED',
                    'The physical connection changed since this recovery; refresh context and use a new command.')
            return prior
        async with service.repository.sessions() as session:
            await service.repository.basket(session, current['basket_id'], subject, lock=True)
            await service.repository.receipt(session, current['basket_id'], subject, key, 'RECOVER_CONNECTION', body, receipt)
        return receipt
