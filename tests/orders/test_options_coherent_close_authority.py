from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
from unittest.mock import patch
import asyncio

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_group_service import OptionGroupService


def fixture():
    now = datetime.now(timezone.utc)
    command = N(order_group=N(protection_session_id='session', execution_target=object(),
        intent_id='intent', close_permit_id='permit', order_group_id='close'))
    permit = N(permit_id='permit', guardian_epoch=1, expires_at=utc_string(now+timedelta(seconds=3)))
    authority = N(command=command, permit=permit, guardian_instance_id='guardian', replaces_group_id='prior')
    details = N(close_authorization=authority, active_close_intent_id='intent', session=N(
        guardian_owner='guardian', guardian_epoch=1, lease_expires_at=utc_string(now+timedelta(seconds=15)),
        status='EXIT_REQUESTED', active_close_group_id=None))
    risk = N(get=AsyncMock(return_value=details), close_permit=AsyncMock())
    return OptionGroupService(N(sessions=None), guard=None, risk=risk), command, details, permit


@pytest.mark.asyncio
async def test_current_exact_risk_response_supplies_one_coherent_permit_without_another_round_trip():
    service, command, details, permit = fixture()
    assert await service._authority(command) == (details, permit, 'risk')
    service.risk.get.assert_awaited_once()
    service.risk.close_permit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('case,code', [('expired', 'CLOSE_PERMIT_EXPIRED'), ('lease', 'WRITER_FENCED'),
    ('epoch', 'WRITER_FENCED'), ('owner', 'WRITER_FENCED'), ('closed', 'PROTECTION_CLOSED'),
    ('active', 'ACTIVE_CLOSE_EXISTS'), ('intent', 'CLOSE_PERMIT_NOT_FOUND'), ('command', 'CLOSE_PERMIT_MISMATCH')])
async def test_coherent_read_keeps_all_current_permit_fences(case, code):
    service, command, details, permit = fixture()
    past = utc_string(datetime.now(timezone.utc)-timedelta(seconds=1))
    if case == 'expired': permit.expires_at = past
    if case == 'lease': details.session.lease_expires_at = past
    if case == 'epoch': details.session.guardian_epoch = 2
    if case == 'owner': details.session.guardian_owner = 'another'
    if case == 'closed': details.session.status = 'CLOSED'
    if case == 'active': details.session.active_close_group_id = 'another'
    if case == 'intent': details.active_close_intent_id = 'another'
    if case == 'command': details.close_authorization.command = object()
    with pytest.raises(OptionDomainError, match=code):
        await service._authority(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('refused',[False,True])
async def test_close_admission_joins_current_authority_and_capabilities_before_atomic_acceptance(refused):
    service,command,details,permit=fixture()
    command.order_group.action='CLOSE'
    command.model_dump=lambda **kw:{}
    details.close_authorization.replaces_group_id=None
    details.spec=object()
    service.guard=N(guard=AsyncMock())
    service.repository.accepted=AsyncMock(return_value=None)
    service.repository.accept=AsyncMock(return_value='durable-acceptance')
    entered={key:asyncio.Event() for key in ('authority','capabilities')}
    finished=[]
    async def read(key,value):
        entered[key].set()
        await asyncio.gather(*(event.wait() for event in entered.values()))
        finished.append(key)
        if refused and key=='capabilities':raise OptionDomainError('CAPABILITY_EXPIRED','Original capability expired')
        return value
    async def authority(*a):return await read('authority',(details,permit,'risk'))
    async def capabilities(*a):return await read('capabilities','fixture-adapter')
    service._authority=AsyncMock(side_effect=authority)
    service._adapter_identity=AsyncMock(side_effect=capabilities)
    with patch('src.orders.options_group_service.OptionOrderGroupCommand.model_validate',return_value=command):
        async with asyncio.timeout(2):
            if refused:
                with pytest.raises(OptionDomainError,match='CAPABILITY_EXPIRED'):await service.accept_close(command)
                service.repository.accept.assert_not_awaited()
            else:
                assert await service.accept_close(command)=='durable-acceptance'
                service.repository.accept.assert_awaited_once_with(command,details.spec,issuer='risk',
                    guardian_instance_id='guardian',adapter_id='fixture-adapter',close_permit=permit,replacement_receipt=None)
    assert set(finished)=={'authority','capabilities'}


@pytest.mark.asyncio
@pytest.mark.parametrize('failed', [False, True])
async def test_durable_close_uses_existing_dispatch_path_before_ack_and_keeps_original_receipt_on_unknown(failed):
    service,command,details,permit=fixture()
    command.order_group.action='CLOSE'
    command.model_dump=lambda **kw:{}
    details.close_authorization.replaces_group_id=None
    details.spec=object()
    service.guard=N(guard=AsyncMock())
    service.runner=object()
    service.repository.accepted=AsyncMock(return_value=None)
    service.repository.accept=AsyncMock(return_value='original-durable-receipt')
    service._adapter_identity=AsyncMock(return_value='synthetic-adapter')
    async def send(actual):
        assert actual is command and service.repository.accept.await_count == 1
        if failed:raise OptionDomainError('OPTION_DISPATCH_RESPONSE_INVALID','Unknown native reply')
    service.dispatch=AsyncMock(side_effect=send)
    with patch('src.orders.options_group_service.OptionOrderGroupCommand.model_validate',return_value=command):
        assert await service.accept_close(command) == 'original-durable-receipt'
        service.dispatch.assert_awaited_once_with(command)
        service.repository.accepted.return_value='original-durable-receipt'
        assert await service.accept_close(command) == 'original-durable-receipt'
        assert service.dispatch.await_count == 1
