from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.reprice import OptionReplaceRequest
from src.orders import options_reprice
from src.orders.options_group_service import OptionGroupService
from tests.orders.test_options_groups_mariadb import closing, inputs, rehash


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


def scheduled_open():
    target = ExecutionTarget(account_id='synthetic', broker='ALPACA', environment='PAPER',
                             profile_id='synthetic-profile', expected_generation=1)
    _, command = inputs(target)
    raw = command.model_dump(mode='json')
    order_id = 'auto_cp_' + 'a' * 48
    raw['order_group'].update(round_id=order_id, order_group_id=order_id + '_open', reservation_id=None)
    return rehash(raw)


@pytest.mark.asyncio
async def test_scheduled_dispatch_requires_the_frozen_plan_and_original_quantity_and_limit():
    command = scheduled_open()
    group = command.order_group
    service = OptionGroupService.__new__(OptionGroupService)
    service.guard = object()
    expiry = datetime.now(timezone.utc) + timedelta(seconds=1)
    spec = SimpleNamespace(groups=group.groups, order_policy=SimpleNamespace(entry_signed_limit=group.signed_limit),
        confirmation=SimpleNamespace(manual_override_reason='LOCAL_PAPER_AUTOMATION_GRANT'))
    approval = SimpleNamespace(spec=spec, valid_until=utc_string(expiry), model_copy=Mock())
    service.dispatches = SimpleNamespace(authorize_confirmed_open=AsyncMock(return_value=approval))
    service.paper_authority = SimpleNamespace(verify=AsyncMock(return_value=expiry+timedelta(seconds=1)))
    await service.authorize_dispatch(command)
    service.paper_authority.verify.assert_awaited_once_with(group.round_id, group.execution_target, plan_hash=group.plan_hash)
    approval.model_copy.assert_called_once_with(update={'valid_until': utc_string(expiry)})
    for changes in [dict(groups=group.groups+1), dict(signed_limit='9.9'), dict(order_group_id='another')]:
        with pytest.raises(OptionDomainError, match='PAPER_GRANT_REVOKED'):
            await service.authorize_dispatch(SimpleNamespace(order_group=group.model_copy(update=changes)))
    spec.confirmation.manual_override_reason = 'USER_FIXED_PER_LEG_LIMIT_PRICES'
    with pytest.raises(OptionDomainError, match='PAPER_GRANT_REVOKED'):
        await service.authorize_dispatch(command)
    assert service.paper_authority.verify.await_count == 1


@pytest.mark.asyncio
async def test_scheduled_open_reprice_cannot_cancel_but_guardian_close_reprice_is_independent(monkeypatch):
    opening = scheduled_open()
    target = opening.order_group.execution_target
    session = SimpleNamespace(execute=AsyncMock())

    @asynccontextmanager
    async def sessions():
        yield session

    monkeypatch.setattr(options_reprice, 'lock_account', AsyncMock())
    monkeypatch.setattr(options_reprice, 'group_event', AsyncMock())
    writer = AsyncMock()
    monkeypatch.setattr(options_reprice.OptionWriterLeaseRepository, 'assert_writer', writer)
    cancel = AsyncMock()
    monkeypatch.setattr(options_reprice.OptionCancelRepository, 'request', cancel)
    repo = options_reprice.OptionRepriceRepository(sessions)

    async def reprice(command, issuer, details):
        group = command.order_group
        state = dict(request=canonical_bytes(command.model_dump(mode='json')).decode(), resource_version=1, status='PENDING')
        monkeypatch.setattr(options_reprice, 'row', AsyncMock(side_effect=[None, state, None, state]))
        request = OptionReplaceRequest(command_id='synthetic-reprice', context=target, expected_version=1,
            quote_snapshot_hash=command.quote_snapshot_hash, new_signed_limit='1.1' if issuer == 'options' else '-1.1')
        return await repo.request(group.order_group_id, request, issuer=issuer, details=details)

    with pytest.raises(OptionDomainError, match='ENTRY_REPLACEMENT_BLOCKED'):
        await reprice(opening, 'options', None)
    cancel.assert_not_awaited()
    session.execute.assert_not_awaited()
    command, _ = closing(opening, target)
    group = command.order_group
    protection = SimpleNamespace(protection_session_id=group.protection_session_id, execution_target=target,
        status='ACTIVE', active_close_group_id=group.order_group_id, guardian_epoch=1, guardian_owner='guardian')
    details = SimpleNamespace(session=protection, close_cancel_group_id=None, health_reasons=[], market_evidence=None)
    assert (await reprice(command, 'risk', details)).status == 'ACCEPTED'
    writer.assert_awaited_once()
    cancel.assert_awaited_once()
    assert cancel.await_args.args[0] == group.order_group_id
