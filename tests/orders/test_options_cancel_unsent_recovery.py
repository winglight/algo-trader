from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.cancel import OptionCancelRequest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchNoEffect, native_no_effect_snapshot_hash
from src.orders.options_group_service import OptionGroupService


def service(*, expired=True, environment='PAPER', found=False):
    target=N(environment=environment)
    command=N(order_group=N(order_group_id='group',action='OPEN',execution_target=target),
        expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=-1 if expired else 60)))
    details=N(entry_authorization=N(command=command))
    result=N()
    runner=N(submit_option_group=AsyncMock(return_value=result) if found else AsyncMock(
        side_effect=OptionDomainError('OPTION_DISPATCH_NOT_FOUND','Exact native attempt is absent.')))
    current=N(sessions=None,details=AsyncMock(return_value={'order_group':{'protection_session_id':'session'}}))
    source=OptionGroupService(current,guard=N(guard=AsyncMock()),risk=N(get=AsyncMock(return_value=details)),runner=runner)
    source.cancels=N(request=AsyncMock(side_effect=OptionDomainError('CANCEL_NATIVE_ORDER_UNRESOLVED','No native parent.')))
    source.dispatches=N(expire_not_started=AsyncMock(return_value=True),finish=AsyncMock())
    return source,command,N(context=target),result


@pytest.mark.asyncio
async def test_expired_unsent_opening_is_recovered_read_only_before_refreshing_cancel_cas():
    source,command,request,_=service()
    with pytest.raises(OptionDomainError,match='VERSION_CONFLICT'):
        await source.cancel('group',request,issuer='risk')
    source.runner.submit_option_group.assert_awaited_once_with(command,recover=True)
    source.dispatches.expire_not_started.assert_awaited_once_with(command)
    source.dispatches.finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_native_receipt_never_uses_the_local_unsent_path():
    source,command,request,receipt=service(found=True)
    with pytest.raises(OptionDomainError,match='VERSION_CONFLICT'):
        await source.cancel('group',request,issuer='risk')
    source.dispatches.finish.assert_awaited_once_with(command,receipt)
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('kwargs',[{'expired':False},{'environment':'LIVE'}])
async def test_unexpired_or_live_cancel_does_not_enter_paper_absence_recovery(kwargs):
    source,_,request,_=service(**kwargs)
    with pytest.raises(OptionDomainError,match='CANCEL_NATIVE_ORDER_UNRESOLVED'):
        await source.cancel('group',request,issuer='risk')
    source.runner.submit_option_group.assert_not_awaited()
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_transport_failure_never_proves_no_order_or_releases_a_send():
    source,_,request,_=service()
    source.runner.submit_option_group.side_effect=OptionDomainError('BROKER_CONNECTION_UNAVAILABLE','No receipt read.')
    with pytest.raises(OptionDomainError,match='BROKER_CONNECTION_UNAVAILABLE'):
        await source.cancel('group',request,issuer='risk')
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
async def test_runner_no_effect_proof_retires_an_unexpired_confirmed_open():
    source, command, _, _ = service(expired=False)
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='account',
        profile_id='paper', expected_generation=3)
    command.order_group.execution_target = target
    command.order_group.reservation_id = None
    command.payload_hash = 'b' * 64
    source.repository.details.return_value = {'resource_version': 5}
    source.cancels.request = AsyncMock()
    failure = OptionDomainError('ENTRY_QUOTE_UNAVAILABLE', 'The quote expired at the send gate.')

    await source._expire_recovered_dispatch(command, OptionDispatchNoEffect('No send', 'f' * 64),
        opening_refusal=failure)

    source.cancels.request.assert_awaited_once_with('group', OptionCancelRequest(context=target,
        command_id='retire-'+command.payload_hash, expected_version=5, reason=failure.code),
        issuer='options', details=None, preflight_rejected=True, entry_preflight=None, no_effect_snapshot_hash='f' * 64)
    source.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['exact', 'changed', 'acknowledged', 'missing'])
async def test_local_retirement_rechecks_the_durable_runner_proof_under_the_group_lock(monkeypatch, case):
    from src.orders import options_cancel, options_unsent

    @asynccontextmanager
    async def sessions():
        yield object()

    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='account',
        profile_id='paper', expected_generation=3)
    original = N(payload_hash='a' * 64, order_group=N(guardian_epoch=1, action='OPEN', reservation_id=None))
    request = OptionCancelRequest(context=target, command_id='retire-exact', expected_version=5, reason='QUOTE_EXPIRED')
    state = dict(request={}, resource_version=5, status='SUBMISSION_UNKNOWN', admission_phase='AUTHORIZED')
    attempt = dict(phase='UNKNOWN', command_hash=original.payload_hash, request_payload='{}', native_payload='{}',
        prepared_native_payload=None, prepared_native_hash=None, no_effect_proof='{}', no_effect_hash='b' * 64,
        receipt_payload=None, created_at=datetime.now(timezone.utc).replace(tzinfo=None))
    proof_hash = native_no_effect_snapshot_hash(attempt)
    if case == 'changed':
        attempt['no_effect_hash'] = 'c' * 64
    if case == 'acknowledged':
        attempt['receipt_payload'] = '{}'
    if case == 'missing':
        attempt = None

    monkeypatch.setattr(options_cancel.OptionOrderGroupCommand, 'model_validate', lambda _body: original)
    monkeypatch.setattr(options_cancel, 'lock_account', AsyncMock())
    monkeypatch.setattr(options_cancel, 'row', AsyncMock(side_effect=[None, state, None, attempt]))
    cancel = AsyncMock()
    monkeypatch.setattr(options_unsent, 'cancel_unsent', cancel)
    repository = options_cancel.OptionCancelRepository(sessions)
    if case == 'exact':
        accepted = await repository.request('group', request, issuer='options', details=None,
            preflight_rejected=True, no_effect_snapshot_hash=proof_hash)
        assert accepted.resource_version == 6 and cancel.await_args.kwargs['proved_unsent'] is True
    else:
        with pytest.raises(OptionDomainError, match='ORDER_MAY_HAVE_BEEN_SENT'):
            await repository.request('group', request, issuer='options', details=None,
                preflight_rejected=True, no_effect_snapshot_hash=proof_hash)
        cancel.assert_not_awaited()
