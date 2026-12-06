import asyncio
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
async def test_deploy_hold_drains_active_pass_and_parks_recreated_service(tmp_path):
    hold = tmp_path / "deployment-hold"
    entered = asyncio.Event()
    finish = asyncio.Event()
    committed = asyncio.Event()

    async def evaluate(_deployment_id):
        entered.set()
        await finish.wait()
        committed.set()

    original = StrategySpecService()
    original._deployment_hold_path = hold
    original._evaluate_deployment_pass = AsyncMock(side_effect=evaluate)
    active = asyncio.create_task(original._run_deployment_once(1))
    await asyncio.wait_for(entered.wait(), timeout=2)
    hold.touch()
    assert original.deployment_drain_status() == {"held": True, "active_passes": 1}

    original._evaluate_deployment_pass.assert_awaited_once_with(1)
    finish.set()
    await asyncio.wait_for(active, timeout=2)
    assert committed.is_set()
    assert original.deployment_drain_status() == {"held": True, "active_passes": 0}

    replacement = StrategySpecService()
    replacement._deployment_hold_path = hold
    replacement._evaluate_deployment_pass = AsyncMock()
    parked = asyncio.create_task(replacement._run_deployment_once(1))
    await asyncio.sleep(0)
    assert replacement.deployment_drain_status() == {"held": True, "active_passes": 0}
    replacement._evaluate_deployment_pass.assert_not_awaited()

    hold.unlink()
    await asyncio.wait_for(parked, timeout=2)
    original._evaluate_deployment_pass.assert_awaited_once_with(1)
    replacement._evaluate_deployment_pass.assert_awaited_once_with(1)
    assert replacement.deployment_drain_status() == {"held": False, "active_passes": 0}
