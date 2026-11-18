from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence
from src.orders.options_terminal import after_terminal_slots_released, release_close_allocations
from tests.orders.test_options_compact_close_authority import replacement_source


def allocation(lot, *, released, consumed=0, released_consumed=None):
    return dict(group_id='close', lot_id=lot, released=released,
                consumed_contracts=consumed, released_consumed_contracts=released_consumed)


@pytest.mark.asyncio
async def test_repeated_release_is_read_only_and_keeps_consumed_proof():
    session = SimpleNamespace(execute=AsyncMock())
    rows = [allocation('lot', released=True, consumed=1, released_consumed=1)]
    assert not await release_close_allocations(session, rows)
    session.execute.assert_not_awaited()
    assert rows[0]['released_consumed_contracts'] == 1


@pytest.mark.asyncio
async def test_first_release_changes_only_unreleased_lots():
    session = SimpleNamespace(execute=AsyncMock())
    rows = [allocation('old', released=True, consumed=1, released_consumed=1),
            allocation('new', released=False, consumed=0)]
    assert await release_close_allocations(session, rows)
    assert session.execute.await_count == 1
    assert session.execute.await_args.args[1] == {'id': 'close', 'lot': 'new'}


@pytest.mark.asyncio
async def test_late_execution_after_release_still_blocks_replacement():
    session = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(OptionDomainError) as error:
        await release_close_allocations(session, [allocation('lot', released=True, consumed=2, released_consumed=1)])
    assert error.value.code == 'EXECUTION_AFTER_ALLOCATION_RELEASE'
    session.execute.assert_not_awaited()


def test_terminal_receipt_projects_the_released_slot_without_changing_financial_evidence():
    _, receipt = replacement_source()
    base = receipt.orders
    wire = base.model_dump(mode='json', exclude={'checkpoint'})
    wire['groups'][0]['active_close'] = True
    before = ProtectionOrdersEvidence.model_validate({**wire, 'checkpoint': digest(wire)})
    released = after_terminal_slots_released(before, {before.groups[0].order_group.order_group_id: 2})
    assert before.groups[0].active_close and before.groups[0].resource_version == 1
    assert not released.groups[0].active_close and released.groups[0].resource_version == 2
    assert released.ownership == before.ownership
    assert (released.financial_sequence, released.raw_sequence) == (before.financial_sequence, before.raw_sequence)
