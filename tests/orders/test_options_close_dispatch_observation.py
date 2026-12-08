from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch
import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from src.orders.options_dispatch import OptionGroupDispatchRepository


@pytest.mark.asyncio
@pytest.mark.parametrize('account', [None, N(complete=False)])
async def test_issued_close_permit_is_not_revoked_by_its_own_pending_account_observation(account):
    @asynccontextmanager
    async def sessions():
        yield 'transaction'
    now = datetime.now(timezone.utc)
    expires = utc_string(now+timedelta(seconds=2))
    target = object()
    command = N(order_group=N(execution_target=target), payload_hash='exact-command', expires_at=expires)
    market = N(executable=True, expires_at=expires)
    details = N(account_evidence=account, spec=object(), market_evidence=None,
        close_authorization=N(guardian_instance_id='guardian', market=market),
        session=N(lease_expires_at=expires))
    permit = N(expires_at=expires)
    repository = OptionGroupDispatchRepository(sessions)
    repository._current = AsyncMock(return_value=({'status':'SENDING', 'admission_phase':'AUTHORIZED'}, now))
    approval = N(check=Mock())
    checkpoint = {'ownership_sequence': 3, 'account_sequence': 3}
    with patch('src.orders.options_dispatch.lock_account', new=AsyncMock(return_value=checkpoint)) as lock, \
         patch('src.orders.options_dispatch.OptionDispatchApproval', return_value=approval):
        assert await repository.authorize(command, details, permit) is approval
    lock.assert_awaited_once_with('transaction', target)
    repository._current.assert_awaited_once_with('transaction', command, 'guardian', checkpoint)
    approval.check.assert_called_once_with(command, now)
