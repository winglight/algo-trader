from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["running", "starting", "stopped", "draft"])
async def test_delete_releases_active_runtime_before_removing_record(status):
    calls = []
    current = {"deployment_id": 9, "status": status}
    async def delete(deployment_id):
        calls.append("delete")
        return True
    async def stop(deployment_id):
        calls.append("stop")
    repository = SimpleNamespace(get_deployment=AsyncMock(return_value=current), delete_deployment=AsyncMock(side_effect=delete))
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock(side_effect=stop)
    service._sync_history_cache_targets = AsyncMock()
    await service.delete_deployment(9)
    assert calls == (["stop", "delete"] if status in {"running", "starting"} else ["delete"])
    service._sync_history_cache_targets.assert_awaited_once_with(current, clear=True)


@pytest.mark.asyncio
async def test_delete_keeps_record_when_runtime_cannot_be_stopped():
    repository = SimpleNamespace(
        get_deployment=AsyncMock(return_value={"deployment_id": 9, "status": "running"}),
        delete_deployment=AsyncMock(return_value=True),
    )
    service = StrategySpecService(repository=repository)
    service.stop_deployment = AsyncMock(side_effect=RuntimeError("stop failed"))
    with pytest.raises(RuntimeError, match="stop failed"):
        await service.delete_deployment(9)
    repository.delete_deployment.assert_not_awaited()
