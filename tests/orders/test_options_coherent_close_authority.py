from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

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
