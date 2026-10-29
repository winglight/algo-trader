"""A peer outage cannot hide Orders' facts or resubmit an accepted command."""
from pathlib import Path
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import OptionOrderGroupCommand
from src.orders.options_group_service import OptionGroupService
from src.orders.options_lease_service import OptionWriterLeaseService
from tests.orders.test_options_leases_api import TARGET, RECEIPT


@pytest.mark.asyncio
@pytest.mark.parametrize('index', [0, 1])
async def test_exact_accepted_open_or_close_receipt_remains_available_without_peers(index):
    wire = json.loads((Path(__file__).parent / 'fixtures/options-journal.json').read_text())
    command = OptionOrderGroupCommand.model_validate(wire['commands'][index])
    receipt = {'order_group_id': command.order_group.order_group_id, 'status': 'ACKNOWLEDGED'}
    repository = N(sessions=None, accepted=AsyncMock(return_value=receipt))
    service = OptionGroupService(repository, guard=None, risk=None, runner=None)
    operation = service.accept_open if index == 0 else service.accept_close
    assert await operation(command) is receipt
    repository.accepted.assert_awaited_once_with(command)


@pytest.mark.asyncio
async def test_missing_receipt_still_needs_authority_for_a_new_financial_command():
    wire = json.loads((Path(__file__).parent / 'fixtures/options-journal.json').read_text())
    command = OptionOrderGroupCommand.model_validate(wire['commands'][0])
    repository = N(sessions=None, accepted=AsyncMock(return_value=None))
    service = OptionGroupService(repository, guard=None, risk=None, runner=None)
    with pytest.raises(OptionDomainError, match='PROTECTION_UNAVAILABLE'):
        await service.accept_open(command)


@pytest.mark.asyncio
async def test_receipt_recovery_never_overrides_a_local_hash_conflict():
    wire = json.loads((Path(__file__).parent / 'fixtures/options-journal.json').read_text())
    command = OptionOrderGroupCommand.model_validate(wire['commands'][0])
    repository = N(sessions=None, accepted=AsyncMock(side_effect=OptionDomainError('CONTENT_HASH_CONFLICT', 'Changed command')))
    service = OptionGroupService(repository, guard=None, risk=None, runner=None)
    with pytest.raises(OptionDomainError, match='CONTENT_HASH_CONFLICT'):
        await service.accept_open(command)


@pytest.mark.asyncio
async def test_retained_writer_lease_read_does_not_depend_on_broker_connection_state():
    repository = N(get=AsyncMock(return_value=RECEIPT))
    guard = N(guard=AsyncMock(side_effect=ConnectionError('peer offline')))
    service = OptionWriterLeaseService(repository, guard)
    assert await service.get('session', TARGET) is RECEIPT
    repository.get.assert_awaited_once_with(TARGET, 'session')
    guard.guard.assert_not_awaited()
