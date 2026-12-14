from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_guardian import OptionGuardian
from ati_shared_sdk.common.options.models import ExecutionTarget


@pytest.mark.asyncio
async def test_expired_unaccepted_successor_is_proved_absent_before_replacing_prior_terminal_group():
    now = datetime.now(timezone.utc)
    state = N(guardian_owner='guardian', guardian_epoch=3, lease_expires_at=utc_string(now+timedelta(seconds=20)),
        protection_session_id='session', execution_target=ExecutionTarget(account_id='synthetic',broker='IBKR',
            environment='PAPER',profile_id='paper',expected_generation=1), status='EXIT_WORKING',
        actual_legs=[N(signed_contracts=1)], active_close_group_id='previous')
    command = N(expires_at=utc_string(now-timedelta(seconds=1)), order_group=N(order_group_id='never-accepted'))
    current = N(session=state, reservation_id='reservation', orders_evidence=N(groups=[N(order_group=N(order_group_id='previous',
        action='CLOSE',status='CANCELED'))]), close_authorization=N(command=command),
        entry_authorization=None, residual_exit=False, active_close_intent_id='close',
        close_reason='STOP', spec=N(groups=1))
    async def retire(*args, **kwargs):
        current.close_authorization = None
        return current
    proof = object()
    repository = N(retire_unaccepted_close=AsyncMock(side_effect=retire),get=AsyncMock(return_value=current))
    orders = N(prove_unaccepted_close=AsyncMock(return_value=proof))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.observe = AsyncMock(return_value=current)
    guardian.evaluate = AsyncMock(return_value=current)
    guardian.enforce_expiry_deadline = AsyncMock(return_value=current)
    guardian.replace_close = AsyncMock()
    guardian.close = AsyncMock()
    await guardian.advance(current)
    orders.prove_unaccepted_close.assert_awaited_once_with(command)
    repository.retire_unaccepted_close.assert_awaited_once_with(proof, owner='guardian', epoch=3)
    guardian.replace_close.assert_awaited_once_with(current)
    guardian.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('after_expiry', ['absent', 'native_attempt', 'PENDING', 'SENDING', 'SUBMISSION_UNKNOWN'])
async def test_retained_successor_expires_during_permit_check_then_obeys_orders_evidence(after_expiry):
    now = datetime.now(timezone.utc)
    clock = [now]
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    state = N(guardian_owner='guardian', guardian_epoch=2, lease_expires_at=utc_string(now + timedelta(seconds=30)),
        protection_session_id='session', execution_target=target, round_id='round', plan_hash='0'*64,
        status='RECOVERING', actual_legs=[N(signed_contracts=1)], active_close_group_id='prior')
    group = N(order_group_id='successor', action='CLOSE', status='PENDING')
    command = N(order_group=group, expires_at=utc_string(now + timedelta(seconds=1)))
    retained = N(command=command, permit=N(permit_id='permit'), replaces_group_id='prior')
    prior = N(order_group=N(order_group_id='prior', action='CLOSE', status='CANCELED'))
    current = N(session=state, reservation_id=None, orders_evidence=N(groups=[prior]), close_authorization=retained,
        entry_authorization=None, residual_exit=False, active_close_intent_id='user-close',
        close_reason='USER', spec=N(groups=1, basket_id='basket', legs=[]), selected_leg_ids=None, managed_leg_exits=False)
    async def expires_at_check(*args):
        clock[0] += timedelta(seconds=2)
        raise OptionDomainError('CLOSE_PERMIT_EXPIRED', 'Expired under the Risk lock')
    proof = object()
    replacement = N(order_group=N(order_group_id='replacement', intent_id='user-close', execution_target=target))
    async def retire(received, **kwargs):
        assert received is proof and current.close_authorization is retained
        current.close_authorization = None
        return current
    repository = N(get=AsyncMock(return_value=current), close_permit=AsyncMock(side_effect=expires_at_check),
        input_failure=AsyncMock(), retire_unaccepted_close=AsyncMock(side_effect=retire),
        authorize_replacement=AsyncMock(return_value=N(command=replacement)))
    orders = N(prove_unaccepted_close=AsyncMock(return_value=proof), cancel_group=AsyncMock(),
        reconcile_replacement=AsyncMock(), submit_group=AsyncMock())
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.observe = AsyncMock(return_value=current)
    guardian.enforce_expiry_deadline = AsyncMock(return_value=current)
    guardian.exit_inputs = AsyncMock(return_value=(object(), object()))
    with patch('src.risk_service.options_guardian.datetime') as dt:
        dt.now.side_effect = lambda _: clock[0]
        await guardian.advance(current)
        repository.close_permit.assert_awaited_once_with('user-close', 'permit', target)
        assert repository.input_failure.await_args.kwargs['reason'] == 'CLOSE_PERMIT_EXPIRED'
        orders.prove_unaccepted_close.assert_not_awaited()
        orders.submit_group.assert_not_awaited()

        if after_expiry == 'native_attempt':
            orders.prove_unaccepted_close.side_effect = OptionDomainError('ORDER_MAY_HAVE_BEEN_SENT', 'Native ledger row exists')
        elif after_expiry in {'PENDING', 'SENDING', 'SUBMISSION_UNKNOWN'}:
            group.status = after_expiry
            state.active_close_group_id = group.order_group_id
            current.orders_evidence.groups.append(N(order_group=group, resource_version=7))
        await guardian.advance(current)
    repository.close_permit.assert_awaited_once()
    assert current.active_close_intent_id == 'user-close'
    if after_expiry in {'absent', 'native_attempt'}:
        orders.prove_unaccepted_close.assert_awaited_once_with(command)
    else:
        orders.prove_unaccepted_close.assert_not_awaited()
    if after_expiry == 'absent':
        repository.retire_unaccepted_close.assert_awaited_once_with(proof, owner='guardian', epoch=2)
        orders.reconcile_replacement.assert_awaited_once()
        orders.submit_group.assert_awaited_once_with(replacement)
    else:
        assert current.close_authorization is retained
        repository.retire_unaccepted_close.assert_not_awaited()
        orders.reconcile_replacement.assert_not_awaited()
        orders.submit_group.assert_not_awaited()
    if after_expiry == 'PENDING':
        identity, request = orders.cancel_group.await_args.args
        assert (identity, request.expected_version, request.reason) == ('successor', 7, 'EXPIRED_BEFORE_SEND')
    else:
        orders.cancel_group.assert_not_awaited()
