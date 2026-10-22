from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.entry_risk import OptionEntryRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.options_service.connection_recovery import recover_connection, RecoverRoundConnection
from tests.orders.test_options_groups_mariadb import inputs


@pytest.mark.asyncio
@pytest.mark.parametrize('prepared,entered', [(True, False), (True, True), (False, False)])
async def test_recovery_restores_read_cancel_reduce_transport_before_an_old_order_fills(prepared, entered):
    original=ExecutionTarget(account_id='paper',broker='ALPACA',environment='PAPER',profile_id='profile',expected_generation=1)
    current=original.model_copy(update=dict(expected_generation=2))
    spec,command=inputs(original)
    group=command.order_group
    entry=OptionEntryRequest(context=original,spec=spec,command_id=group.command_id,round_id=group.round_id,
        order_group_id=group.order_group_id,intent_id=group.intent_id)
    retained=dict(round_id=group.round_id,basket_id=spec.basket_id,entry_request=entry.model_dump(mode='json'),
        resource_version=1,preparation={'retained':'original'} if prepared else None,entry_counted=entered,state='OPEN_REQUESTED')
    before=deepcopy(retained)
    @asynccontextmanager
    async def transaction(*args):yield object()
    receipt=dict(original=original.model_dump(mode='json'),current=current.model_dump(mode='json'),
        connection_id='current-connection',registered_at='2026-10-22T14:00:00Z',reduce_only=True)
    repository=N(round=AsyncMock(return_value=retained),sessions=transaction,previous=AsyncMock(return_value=None),
        basket=AsyncMock(),receipt=AsyncMock())
    client=N(recover_option_context=AsyncMock(return_value=N(model_dump=lambda **kw:receipt)))
    service=N(repository=repository,worker_lock=transaction,guard=N(guard=AsyncMock(),client=client))
    request=RecoverRoundConnection(context=current,expected_version=1)
    if prepared:
        assert await recover_connection(service,group.round_id,request,'owner','stable-key')==receipt
        proof=client.recover_option_context.call_args.args[0]
        assert proof.original==original and proof.current==current
    else:
        with pytest.raises(OptionDomainError,match='RECOVERY_POSITION_REQUIRED'):
            await recover_connection(service,group.round_id,request,'owner','stable-key')
        client.recover_option_context.assert_not_awaited()
    assert retained==before
