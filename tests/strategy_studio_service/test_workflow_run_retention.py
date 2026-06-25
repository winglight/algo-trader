from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.strategy_studio_service.repository import StrategyStudioWorkflowRunStore
from src.strategy_studio_service.schemas import StrategyStudioWorkflowRunState


@pytest.mark.asyncio
async def test_workflow_run_store_purge_keeps_current_utc_day(tmp_path) -> None:
    store = StrategyStudioWorkflowRunStore(tmp_path / "runs.json")
    await store.initialize()
    now = datetime.now(UTC)
    today_start = datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC)
    stale_run = StrategyStudioWorkflowRunState(
        runId="workflow-run-yesterday",
        workflowId="wf_retention",
        status="queued",
        startedAt=(today_start - timedelta(seconds=1)).isoformat(),
        finishedAt=None,
        outputNodeId=None,
        output=None,
        nodeRuns=[],
        validationIssues=[],
        error=None,
    )
    current_run = StrategyStudioWorkflowRunState(
        runId="workflow-run-today",
        workflowId="wf_retention",
        status="completed",
        startedAt=(today_start + timedelta(minutes=1)).isoformat(),
        finishedAt=(today_start + timedelta(minutes=2)).isoformat(),
        outputNodeId=None,
        output=None,
        nodeRuns=[],
        validationIssues=[],
        error=None,
    )
    await store.save_run(stale_run)
    await store.save_run(current_run)

    deleted = await store.purge_runs_started_before(today_start)

    assert deleted == 1
    remaining = store.list_runs()
    assert set(remaining) == {"workflow-run-today"}
