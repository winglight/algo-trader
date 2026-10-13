"""Current option reads reuse the main page's already selected broker account."""
from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.broker_runner.test_options_context_mariadb import runtime


@pytest.mark.asyncio
async def test_current_account_does_not_require_an_extra_options_setup_step():
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='acct_'+'1'*64,profile_id='profile-a',expected_generation=1)
    repository=SimpleNamespace(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,_,adapter,_,_,_=runtime(repository,'f'*64)
    assert await context.current_target()==target
    assert await context.current_target()==target
    assert adapter.summary_calls==1
    repository.activate.assert_awaited_once()


@pytest.mark.asyncio
async def test_current_account_refreshes_after_reconnection_without_changing_selection():
    first=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='acct_'+'1'*64,profile_id='profile-a',expected_generation=1)
    second=first.model_copy(update={'expected_generation':2})
    repository=SimpleNamespace(activate=AsyncMock(side_effect=[first,second]),guard=AsyncMock())
    context,_,adapter,_,_,_=runtime(repository,'f'*64)
    assert await context.current_target()==first
    context.connection_changed()
    assert await context.current_target()==second
    assert await context.current_target()==second
    assert adapter.summary_calls==2
    assert repository.activate.await_count==2
