from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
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
    guardian.replace_close = AsyncMock()
    guardian.close = AsyncMock()
    await guardian.advance(current)
    orders.prove_unaccepted_close.assert_awaited_once_with(command)
    repository.retire_unaccepted_close.assert_awaited_once_with(proof, owner='guardian', epoch=3)
    guardian.replace_close.assert_awaited_once_with(current)
    guardian.close.assert_not_awaited()
