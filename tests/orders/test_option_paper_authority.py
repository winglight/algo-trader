from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_group_service import OptionGroupService


@pytest.mark.asyncio
async def test_automatic_open_checks_its_revocable_authority_at_final_dispatch():
    service = OptionGroupService.__new__(OptionGroupService)
    service.guard = object()
    group = SimpleNamespace(action='OPEN', execution_target=object(), round_id='auto_exact_order')
    command = SimpleNamespace(order_group=group)
    now = datetime.now(timezone.utc)
    approval = SimpleNamespace(spec=SimpleNamespace(confirmation=SimpleNamespace(
        manual_override_reason='LOCAL_PAPER_AUTOMATION_GRANT')), valid_until=utc_string(now+timedelta(seconds=10)), model_copy=Mock())
    service.dispatches = SimpleNamespace(authorize_confirmed_open=AsyncMock(return_value=approval))
    authority_deadline = now+timedelta(seconds=1)
    service.paper_authority = SimpleNamespace(verify=AsyncMock(return_value=authority_deadline))
    assert await service.authorize_dispatch(command) is approval.model_copy.return_value
    service.paper_authority.verify.assert_awaited_once_with(group.round_id, group.execution_target)
    approval.model_copy.assert_called_once_with(update={'valid_until': utc_string(authority_deadline)})

    service.paper_authority.verify.side_effect = OptionDomainError('PAPER_GRANT_REVOKED', 'Revoked authority')
    with pytest.raises(OptionDomainError, match='PAPER_GRANT_REVOKED'):
        await service.authorize_dispatch(command)

    approval.spec.confirmation.manual_override_reason = 'USER_FIXED_PER_LEG_LIMIT_PRICES'
    service.paper_authority.verify.reset_mock()
    assert await service.authorize_dispatch(command) is approval
    service.paper_authority.verify.assert_not_awaited()
