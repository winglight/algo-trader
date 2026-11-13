from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from src.strategy_spec_service.service import StrategySpecService


@pytest.mark.asyncio
@pytest.mark.parametrize("issues", [[], [{"reason": "missing_required_market_bars"}]])
async def test_control_plane_timeout_only_falls_back_to_valid_native_cache(monkeypatch, issues):
    service = StrategySpecService(
        market_data_client=SimpleNamespace(
            list_history_cache_status=AsyncMock(side_effect=TimeoutError())
        )
    )
    service._build_history_cache_targets = lambda *a: [
        SimpleNamespace(symbol="MNQ", timeframe="5m")
    ]
    workflow = SimpleNamespace(workflow_id="test")
    service._build_workflow_definition = lambda *a: workflow
    service._build_workflow_runtime_inputs = AsyncMock(return_value={"bars": [{"volume": 100}]})
    service._workflow_market_input_issues = lambda **kw: issues

    async def checks(*a, **kw):
        yield None

    monkeypatch.setattr("src.strategy_spec_service.history_events.history_checks", checks)
    if issues:
        with pytest.raises(RuntimeError, match="startup_history_cache_status_unavailable"):
            await service._wait_for_startup_history_ready({"deployment_id": 7}, object())
    else:
        await service._wait_for_startup_history_ready({"deployment_id": 7}, object())
    assert service._build_workflow_runtime_inputs.await_count >= 1


@pytest.mark.asyncio
async def test_ready_strategy_inputs_do_not_wait_for_other_owners_global_warm_status():
    reader = AsyncMock(return_value=[{"status": "warming"}])
    service = StrategySpecService(
        market_data_client=SimpleNamespace(list_history_cache_status=reader)
    )
    service._build_workflow_definition = lambda *a: object()
    service._build_workflow_runtime_inputs = AsyncMock(return_value={"bars": [{"volume": 100}]})
    service._workflow_market_input_issues = lambda **kwargs: []
    await service._wait_for_startup_history_ready({"deployment_id": 7}, object())
    reader.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_history_registration_respects_explicit_warm_intent(warm):
    sync = AsyncMock(return_value={"status": "accepted"})
    service = StrategySpecService(
        market_data_client=SimpleNamespace(sync_history_cache_targets=sync)
    )
    service._build_history_cache_targets = lambda *a: []
    await service._sync_history_cache_targets(
        {"deployment_id": 7, "version_id": 24}, object(), wait_for_warm=warm
    )
    assert sync.await_args.args[0].wait_for_warm is warm
