import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from src.options_service.market_views import _close_market_resources


@pytest.mark.asyncio
async def test_one_failed_close_cannot_skip_other_source_or_change_listener():
    first=N(aclose=AsyncMock(side_effect=RuntimeError('private source detail')))
    second=N(aclose=AsyncMock())
    changes=N(aclose=AsyncMock())
    pending=asyncio.create_task(asyncio.Event().wait())
    await _close_market_resources([('option',pending,first),('underlying',None,second),('changes',None,changes)])
    assert pending.cancelled()
    first.aclose.assert_awaited_once();second.aclose.assert_awaited_once();changes.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_scope_and_slow_source_close_are_bounded_and_independent():
    closed=[]
    async def stuck(): await asyncio.Event().wait()
    async def finishes():
        await anyio.sleep(0)
        closed.append('underlying')
    with patch('src.options_service.market_views.MARKET_CLEANUP_TIMEOUT_SECONDS',.02):
        with anyio.CancelScope() as scope:
            scope.cancel()
            await _close_market_resources([('option',None,N(aclose=stuck)),('underlying',None,N(aclose=finishes))])
            assert closed==['underlying']


@pytest.mark.asyncio
async def test_stateless_change_cursor_needs_pending_cancel_but_no_global_publisher_close():
    pending=asyncio.create_task(asyncio.Event().wait())
    await _close_market_resources([('changes',pending,N())])
    assert pending.cancelled()
