import asyncio
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
async def test_shutdown_finishes_active_pass_and_blocks_new_ones():
    entered = asyncio.Event()
    finish = asyncio.Event()
    committed = asyncio.Event()

    async def evaluate(_deployment_id):
        entered.set()
        await finish.wait()
        committed.set()

    original = StrategySpecService()
    original._evaluate_deployment_pass = AsyncMock(side_effect=evaluate)
    active = asyncio.create_task(original._run_deployment_once(1))
    await asyncio.wait_for(entered.wait(), timeout=2)

    shutdown = asyncio.create_task(original.shutdown())
    await asyncio.sleep(0)
    await original._run_deployment_once(2)
    original._evaluate_deployment_pass.assert_awaited_once_with(1)
    assert not shutdown.done()
    finish.set()
    await asyncio.wait_for(asyncio.gather(active, shutdown), timeout=2)
    assert committed.is_set()

    replacement = StrategySpecService()
    replacement._evaluate_deployment_pass = AsyncMock()
    await replacement._run_deployment_once(2)
    replacement._evaluate_deployment_pass.assert_awaited_once_with(2)
