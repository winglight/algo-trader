from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowRunRequest
from src.strategy_studio_service.service import StrategyStudioService


def _bars(count: int = 40) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        {
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 100.0 + index,
            "high": 101.0 + index,
            "low": 99.0 + index,
            "close": 100.5 + index,
            "volume": 1000 + index,
        }
        for index in range(count)
    ]


@pytest.mark.asyncio
async def test_async_workflow_run_dispatches_without_user_worker_queue(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workflow = StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-direct-async",
            "name": "Direct Async Workflow",
            "nodes": [
                {
                    "nodeId": "bars-source",
                    "type": "input.market_bars",
                    "title": "Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                }
            ],
            "edges": [],
            "outputNodeId": "bars-source",
            "outputContract": {"type": "market_bars", "publishable": False},
        }
    )
    queue_called = False

    async def fail_if_queued(**_: object) -> None:
        nonlocal queue_called
        queue_called = True
        raise AssertionError("workflow run should not use the per-user worker queue")

    service._user_worker_queue.enqueue = fail_if_queued  # type: ignore[method-assign]

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workspace=store.get_workspace(),
            workflow=workflow,
            inputs={"bars": _bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
            asyncMode=True,
        )
    )

    for _ in range(40):
        run = service.get_workflow_run(response.run.run_id)
        if run.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("async workflow run did not finish")

    assert queue_called is False
    assert run.status == "completed"
    assert [node.node_id for node in run.node_runs] == ["bars-source"]
