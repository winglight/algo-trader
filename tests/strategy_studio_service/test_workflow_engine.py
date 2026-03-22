from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.schemas import (
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowValidateRequest,
)
from src.strategy_studio_service.service import StrategyStudioService


def _build_bars(count: int = 720) -> list[dict[str, object]]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    price = 100.0
    for index in range(count):
        if index < count - 120:
            price += 0.05
        else:
            price += 0.4
        timestamp = start + timedelta(minutes=5 * index)
        bars.append(
            {
                "timestamp": timestamp.isoformat(),
                "time": timestamp.isoformat(),
                "open": price - 0.15,
                "high": price + 0.25,
                "low": price - 0.25,
                "close": price,
                "volume": 1000 + (index % 15) * 20,
            }
        )
    return bars


@pytest.mark.asyncio
async def test_validate_default_trend_tracker_workflow(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace()

    response = service.validate_workflow(
        StrategyStudioWorkflowValidateRequest(
            workspace=workspace,
            workflowId="trend-tracker-v1",
        )
    )

    assert response.workflow_id == "trend-tracker-v1"
    assert response.ok is True
    assert not [item for item in response.issues if item.severity == "error"]


@pytest.mark.asyncio
async def test_run_trend_tracker_workflow_with_inline_bars(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )
    workspace = store.get_workspace()
    workflow = workspace.workflow_definitions[0].model_copy(deep=True)
    for node in workflow.nodes:
        if node.node_id == "trend-tracker":
            node.config.update(
                {
                    "useAdxFilter": False,
                    "autoSlopeThresh": False,
                    "capFloor": 1.0,
                    "minBarsBetweenSig": 0,
                    "cooldownBars": 0,
                    "maxSignalsDay": 20,
                }
            )

    response = await service.run_workflow(
        StrategyStudioWorkflowRunRequest(
            workspace=workspace,
            workflow=workflow,
            inputs={"bars": _build_bars()},
            variables={"symbol": "MNQ", "timeframe": "5m"},
        )
    )

    assert response.run.status == "completed"
    assert len(response.run.node_runs) == 3
    assert response.run.output is not None
    assert response.run.output["status"] == "ready"
    assert response.run.output["latestSignal"]["action"] == "BUY"

    persisted = service.get_workflow_run(response.run.run_id)
    assert persisted.run_id == response.run.run_id


@pytest.mark.asyncio
async def test_workflow_first_crud_uses_workflow_endpoints(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    service = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
        market_data_request_timeout=5.0,
    )

    catalog = service.list_workflows()
    assert catalog.items
    assert catalog.selected_workflow_id == "trend-tracker-v1"

    created = await service.create_workflow(name="Momentum Flow")
    assert created.workflow.name == "Momentum Flow"
    assert created.workflow.workflow_id.startswith("wf-")

    loaded = service.get_workflow(created.workflow.workflow_id)
    assert loaded.workflow.workflow_id == created.workflow.workflow_id
    assert loaded.binding.strategy_id is None

    updated_workflow = loaded.workflow.model_copy(deep=True)
    updated_workflow.description = "Workflow-first phase 1"
    updated = await service.save_workflow(
        updated_workflow,
        source_workspace_id=loaded.source_workspace_id,
    )
    assert updated.workflow.description == "Workflow-first phase 1"

    deleted = await service.delete_workflow(created.workflow.workflow_id)
    assert deleted is True
    with pytest.raises(KeyError):
        service.get_workflow(created.workflow.workflow_id)
