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
@pytest.mark.parametrize('refusal', [None, 'guard', 'authority', 'capabilities', 'receipt_guard'])
async def test_close_admission_waits_for_all_reads_and_checks_scope_before_return_without_runner(refusal):
    service,command,details,permit=fixture()
    command.order_group.action='CLOSE'
    command.model_dump=lambda **kw:{}
    details.close_authorization.replaces_group_id=None
    details.spec=object()
    service.repository.accepted=AsyncMock(return_value=None)
    service.repository.accept=AsyncMock(return_value='durable-acceptance')
    entered={key:asyncio.Event() for key in ('guard', 'authority', 'capabilities')}
    finished=[]
    async def read(key,value):
        entered[key].set()
        await asyncio.gather(*(event.wait() for event in entered.values()))
        service.repository.accept.assert_not_awaited()
        finished.append(key)
        if refusal == key:
            raise OptionDomainError('CHECK_REFUSED', key)
        return value
    async def guard(target):
        assert target is command.order_group.execution_target
        if service.repository.accept.await_count:
            if refusal == 'receipt_guard':
                raise OptionDomainError('BINDING_CHANGED', 'Binding changed after acceptance')
            return
        await read('guard', None)
    service.guard=N(guard=AsyncMock(side_effect=guard))
    async def authority(*a):return await read('authority',(details,permit,'risk'))
    async def capabilities(*a):return await read('capabilities','fixture-adapter')
    service._authority=AsyncMock(side_effect=authority)
    service._adapter_identity=AsyncMock(side_effect=capabilities)
    with patch('src.orders.options_group_service.OptionOrderGroupCommand.model_validate',return_value=command):
        async with asyncio.timeout(2):
            if refusal in entered:
                with pytest.raises(OptionDomainError,match='CHECK_REFUSED'):await service.accept_close(command)
                service.repository.accept.assert_not_awaited()
                assert service.guard.guard.await_count == 1
            elif refusal == 'receipt_guard':
                with pytest.raises(OptionDomainError,match='BINDING_CHANGED'):await service.accept_close(command)
                service.repository.accept.assert_awaited_once()
            else:
                assert await service.accept_close(command)=='durable-acceptance'
                service.repository.accept.assert_awaited_once_with(command,details.spec,issuer='risk',
                    guardian_instance_id='guardian',adapter_id='fixture-adapter',close_permit=permit,replacement_receipt=None)
                assert service.guard.guard.await_count == 2
    assert set(finished)==set(entered)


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
        service.guard.guard.assert_awaited_once_with(command.order_group.execution_target)
        if failed:raise OptionDomainError('OPTION_DISPATCH_RESPONSE_INVALID','Unknown native reply')
    service.dispatch=AsyncMock(side_effect=send)
    with patch('src.orders.options_group_service.OptionOrderGroupCommand.model_validate',return_value=command):
        assert await service.accept_close(command) == 'original-durable-receipt'
        service.dispatch.assert_awaited_once_with(command)
        assert service.guard.guard.await_count == 2
        service.repository.accepted.return_value='original-durable-receipt'
        assert await service.accept_close(command) == 'original-durable-receipt'
        assert service.dispatch.await_count == 1
        assert service.guard.guard.await_count == 2


@pytest.mark.asyncio
async def test_close_dispatch_rechecks_scope_after_admission_before_marking_or_sending():
    service, command, details, _ = fixture()
    command.order_group.action = 'CLOSE'
    target = N(broker='IBKR', environment='PAPER', account_id='account')
    command.order_group.execution_target = target
    command.expires_at = utc_string(datetime.now(timezone.utc) + timedelta(seconds=3))
    command.model_dump = lambda **kwargs: {}
    details.spec = object()
    details.close_authorization.replaces_group_id = None
    changed = OptionDomainError('SCOPE_CHANGED', 'The connection generation changed after admission')
    service.guard = N(guard=AsyncMock(side_effect=[None, changed, changed]))
    service._adapter_identity = AsyncMock(return_value='adapter')
    service.repository.accepted = AsyncMock(return_value=None)
    service.repository.accept = AsyncMock(return_value='retained-receipt')
    service.repository.dispatch_state = AsyncMock(return_value=dict(status='PENDING', admission_phase='PENDING'))
    service.dispatches.begin = AsyncMock()
    service.runner = N(submit_option_group=AsyncMock())
    with patch('src.orders.options_group_service.OptionOrderGroupCommand.model_validate', return_value=command):
        with pytest.raises(OptionDomainError, match='SCOPE_CHANGED'):
            await service.accept_close(command)
        service.repository.accept.assert_awaited_once()
        service.dispatches.begin.assert_not_awaited()
        service.runner.submit_option_group.assert_not_awaited()
        # A retry reads that same receipt without claiming or sending again.
        service.repository.accepted.return_value = 'retained-receipt'
        assert await service.accept_close(command) == 'retained-receipt'
        assert service.guard.guard.await_count == 3
        service.runner.submit_option_group.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('refusal', [None, 'guard', 'authority', 'both', 'after'])
async def test_final_close_joins_scope_and_risk_before_local_fences_and_rechecks_scope(refusal):
    service, command, details, permit = fixture()
    command.order_group.action = 'CLOSE'
    guarded, reading_risk = asyncio.Event(), asyncio.Event()
    approval = object()
    service.dispatches.authorize = AsyncMock(return_value=approval)

    async def guard(target):
        assert target is command.order_group.execution_target
        if service.dispatches.authorize.await_count:
            if refusal == 'after':
                raise OptionDomainError('SCOPE_CHANGED', 'Scope changed before returning the approval')
            return
        guarded.set()
        await reading_risk.wait()
        if refusal in {'guard', 'both'}:
            raise OptionDomainError('SCOPE_CHANGED', 'Scope changed before approval')

    async def risk(session, target):
        assert target is command.order_group.execution_target and session == command.order_group.protection_session_id
        reading_risk.set()
        await guarded.wait()
        service.dispatches.authorize.assert_not_awaited()
        if refusal in {'authority', 'both'}:
            raise OptionDomainError('WRITER_FENCED', 'The current writer changed')
        return details

    service.guard = N(guard=AsyncMock(side_effect=guard))
    service.risk.get = AsyncMock(side_effect=risk)
    async with asyncio.timeout(2):
        if refusal is None:
            assert await service.authorize_dispatch(command) is approval
        else:
            code = 'WRITER_FENCED' if refusal == 'authority' else 'SCOPE_CHANGED'
            with pytest.raises(OptionDomainError, match=code):
                await service.authorize_dispatch(command)
    if refusal in {None, 'after'}:
        service.dispatches.authorize.assert_awaited_once_with(command, details, permit)
        assert service.guard.guard.await_count == 2
    else:
        service.dispatches.authorize.assert_not_awaited()
        assert service.guard.guard.await_count == 1
