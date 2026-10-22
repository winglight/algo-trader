from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch
import pytest
from src.orders.options_progress import project_progress


@pytest.mark.asyncio
@pytest.mark.parametrize('history_size', [1, 100])
async def test_progress_read_query_count_does_not_grow_with_terminal_history(history_size):
    states = [dict(group_id=str(i), status='CANCELED', progress_reasons='[]') for i in range(history_size)]
    legs = [dict(group_id=str(i), leg_id='L1', target_contracts=1, filled_contracts=0) for i in range(history_size)]
    facts = [dict(group_id=str(i), status='CANCELED') for i in range(history_size)]
    read = AsyncMock(side_effect=[states, legs, facts])
    session = N(execute=AsyncMock())
    target = N(broker='ALPACA', environment='PAPER', account_id='fixture')
    with patch('src.orders.options_ownership.rows', read):
        await project_progress(session, target)
    assert read.await_count == 3
    session.execute.assert_not_awaited()
