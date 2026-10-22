from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_terminal import release_close_allocations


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
