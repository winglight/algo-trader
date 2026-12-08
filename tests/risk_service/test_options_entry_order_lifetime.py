"""An expired send credential must not shorten a broker DAY order's life."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.schedule import ny_date
from src.risk_service.options_guardian import OptionGuardian


def scenario(status, *, deadline_passed=False, close_requested=False, successor=False):
    now = datetime.now(timezone.utc)
    wire = lambda seconds: utc_string(now + timedelta(seconds=seconds))
    target = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='paper',
        profile_id='ibkr_paper', expected_generation=1)
    state = N(guardian_owner='guardian', guardian_epoch=1, lease_expires_at=wire(30),
        protection_session_id='session', execution_target=target, actual_legs=[],
        status='PREPARED', active_close_group_id=None)
    group = N(action='OPEN', status=status, order_group_id='successor' if successor else 'entry')
    current = N(session=state, reservation_id='reservation', close_authorization=None,
        orders_evidence=N(groups=[N(order_group=group, resource_version=4, reprice_request=None)],
            ownership=N(as_of=wire(0))),
        active_close_intent_id='user-close' if close_requested else None,
        close_reason='USER' if close_requested else None,
        entry_authorization=N(command=N(expires_at=wire(-1), order_group=N(order_group_id='entry'))),
        spec=N(entry_policy=N(schedule=None, trade_date=ny_date(now), valid_from=wire(-3600),
            entry_deadline=wire(-1 if deadline_passed else 3600))), residual_exit=False)
    orders = N(cancel_group=AsyncMock())
    guardian = OptionGuardian(N(), orders=orders, instance_id='guardian')
    guardian.evaluate = AsyncMock(return_value=current)
    guardian.finalize = AsyncMock()
    return guardian, orders, current


@pytest.mark.parametrize('status', ['SENDING', 'SUBMISSION_UNKNOWN', 'ACKNOWLEDGED', 'PARTIALLY_FILLED'])
def test_sent_day_order_survives_send_authorization_expiry(status):
    guardian, orders, current = scenario(status)
    asyncio.run(guardian.advance(current, observe=False))
    orders.cancel_group.assert_not_awaited()
    guardian.finalize.assert_not_awaited()
    guardian.evaluate.assert_awaited_once_with(current, observation_only=False)


def test_expired_pending_attempt_is_retired_without_resending():
    guardian, orders, current = scenario('PENDING')
    asyncio.run(guardian.advance(current, observe=False))
    orders.cancel_group.assert_awaited_once()
    assert orders.cancel_group.await_args.args[1].reason == 'EXPIRED_BEFORE_SEND'
    guardian.finalize.assert_not_awaited()


def test_expired_predecessor_cannot_cancel_pending_successor():
    guardian, orders, current = scenario('PENDING', successor=True)
    asyncio.run(guardian.advance(current, observe=False))
    orders.cancel_group.assert_not_awaited()


@pytest.mark.parametrize('status', ['PENDING', 'SENDING', 'SUBMISSION_UNKNOWN', 'ACKNOWLEDGED', 'PARTIALLY_FILLED'])
def test_actual_entry_deadline_cancels_outstanding_openings(status):
    guardian, orders, current = scenario(status, deadline_passed=True)
    asyncio.run(guardian.advance(current, observe=False))
    orders.cancel_group.assert_awaited_once()
    assert orders.cancel_group.await_args.args[1].reason == 'ENTRY_DEADLINE'


def test_user_close_still_cancels_acknowledged_opening():
    guardian, orders, current = scenario('ACKNOWLEDGED', close_requested=True)
    asyncio.run(guardian.advance(current, observe=False))
    orders.cancel_group.assert_awaited_once()
    assert orders.cancel_group.await_args.args[1].reason == 'USER'


@pytest.mark.parametrize('case', ['full', 'selected', 'managed', 'profit_stage', 'partial'])
def test_retained_full_close_uses_fresh_exit_checks_without_rewriting_trigger_state(case):
    guardian, orders, current = scenario('FILLED', close_requested=True)
    current.session.actual_legs = [N(leg_id='L1', signed_contracts=1)]
    current.spec.legs = [N(leg_id='L1', contract=N(expiry=ny_date(datetime.now(timezone.utc)+timedelta(days=1))))]
    current.spec.groups = 2
    current.requested_groups = None
    current.selected_leg_ids = None
    current.managed_leg_exits = False
    if case == 'selected': current.selected_leg_ids = ['L1']
    if case == 'managed': current.managed_leg_exits = True
    if case == 'profit_stage': current.close_reason = 'PROFIT_STAGE'
    if case == 'partial': current.requested_groups = 1
    guardian.close = AsyncMock()
    guardian.require_exit_window = AsyncMock()
    guardian.repository.get = AsyncMock(return_value=current)
    asyncio.run(guardian.advance(current, observe=False))
    guardian.close.assert_awaited_once_with(current)
    if case == 'full': guardian.evaluate.assert_not_awaited()
    else: guardian.evaluate.assert_awaited_once_with(current, observation_only=False)
    orders.cancel_group.assert_not_awaited()
