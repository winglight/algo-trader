"""A native cancel is the middle of repricing, not the end of its round."""
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from src.risk_service.options_guardian import OptionGuardian


@pytest.mark.asyncio
@pytest.mark.parametrize('reservation',[None,'original-risk-reservation'])
@pytest.mark.parametrize('case',['pending','user_close','deadline'])
async def test_only_current_open_reprice_preserves_unfilled_round_before_exit(reservation,case):
    now=datetime.now(timezone.utc)
    current=N(reservation_id=reservation,active_close_intent_id='USER' if case=='user_close' else None,
        close_authorization=None,
        session=N(guardian_owner='guardian',guardian_epoch=1,lease_expires_at=utc_string(now+timedelta(seconds=10)),
            execution_target=object(),protection_session_id='session',actual_legs=[N(signed_contracts=0)]),
        spec=N(entry_policy=N(entry_deadline=utc_string(now+timedelta(seconds=-1 if case=='deadline' else 60)))),
        orders_evidence=N(groups=[N(order_group=N(action='OPEN',status='CANCELED'),reprice_request=object())]))
    guardian=OptionGuardian(N(),instance_id='guardian')
    guardian.finalize=AsyncMock()
    guardian.evaluate=AsyncMock(side_effect=AssertionError('A pending successor must not fall through to exit evaluation'))
    await guardian.advance(current,observe=False)
    if case=='pending' and reservation is None:guardian.finalize.assert_not_awaited()
    else:guardian.finalize.assert_awaited_once_with(current)
