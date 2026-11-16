from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from src.risk_service.options_guardian import OptionGuardian
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.schedule import ny_date


@pytest.mark.asyncio
async def test_expired_unsent_entry_cancels_then_finalizes_flat_terminal_group():
    now = datetime.now(timezone.utc)
    state = NS(guardian_owner='guardian', lease_expires_at=utc_string(now+timedelta(seconds=30)),
        protection_session_id='session', execution_target=ExecutionTarget(broker='IBKR', environment='PAPER',
            account_id='paper', profile_id='ibkr_paper', expected_generation=1), actual_legs=[], status='PREPARED')
    group = NS(action='OPEN', status='PENDING', order_group_id='group')
    current = NS(session=state, reservation_id='reservation', orders_evidence=NS(groups=[NS(order_group=group, resource_version=1)],
        ownership=NS(as_of=utc_string(now))), active_close_intent_id=None, close_reason=None,
        entry_authorization=NS(command=NS(expires_at=utc_string(now-timedelta(seconds=1)), order_group=NS(order_group_id='group'))),
        spec=NS(entry_policy=NS(schedule=None,trade_date=ny_date(now),valid_from=utc_string(now-timedelta(hours=1)),
            entry_deadline=utc_string(now+timedelta(hours=1)))), residual_exit=False, close_authorization=None)
    repository = NS(active=AsyncMock(return_value=[current]))
    orders = NS(cancel_group=AsyncMock())
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.recover_once=AsyncMock()
    guardian.observe=AsyncMock(return_value=current)
    guardian.finalize=AsyncMock()
    await guardian.observe_once()
    orders.cancel_group.assert_awaited_once()
    guardian.finalize.assert_not_awaited()
    group.status='CANCELED'
    await guardian.observe_once()
    guardian.finalize.assert_awaited_once_with(current)
