from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.strategy_studio_service import backtest_api, simulation_api
from src.strategy_studio_service.backtest_schemas import (
    StudioBacktestBatchCreateRequest,
    StudioBacktestBatchResponse,
)
from src.strategy_studio_service.simulation_schemas import StudioSimulationRunCreateRequest


def _cloud_request() -> SimpleNamespace:
    return SimpleNamespace(
        headers={
            "x-cloud-tenant-id": "tenant_1",
            "x-cloud-user-id": "user_1",
            "x-cloud-roles": "studio_user",
            "x-cloud-async-max-concurrent-jobs": "2",
            "x-cloud-user-language": "zh",
        }
    )


@pytest.mark.asyncio
async def test_create_backtest_batch_injects_cloud_scope_into_each_item(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, StudioBacktestBatchCreateRequest] = {}

    class _Runner:
        async def create_batch(self, payload: StudioBacktestBatchCreateRequest) -> StudioBacktestBatchResponse:
            captured["payload"] = payload
            return StudioBacktestBatchResponse(batchId="batch_1", runIds=["run_1", "run_2"], status="queued", total=2)

    monkeypatch.setattr(backtest_api, "_runner", lambda request: _Runner())
    payload = StudioBacktestBatchCreateRequest.model_validate(
        {
            "workflowId": "wf_1",
            "items": [
                {
                    "workflowId": "wf_1",
                    "symbols": ["MNQ"],
                    "timeframe": "5m",
                    "startTime": "2026-01-01T00:00:00Z",
                    "endTime": "2026-01-02T00:00:00Z",
                    "workerContext": {"source": "test"},
                },
                {
                    "workflowId": "wf_1",
                    "symbols": ["NQ"],
                    "timeframe": "5m",
                    "startTime": "2026-01-01T00:00:00Z",
                    "endTime": "2026-01-02T00:00:00Z",
                },
            ],
        }
    )

    await backtest_api.create_backtest_batch(payload, _cloud_request())  # type: ignore[arg-type]

    contexts = [item["workerContext"] for item in captured["payload"].items]
    assert contexts[0]["source"] == "test"
    assert [context["__cloudTenantId__"] for context in contexts] == ["tenant_1", "tenant_1"]
    assert [context["__cloudUserId__"] for context in contexts] == ["user_1", "user_1"]
    assert [context["__cloudAsyncMaxConcurrentJobs__"] for context in contexts] == ["2", "2"]


def test_simulation_run_create_request_keeps_cloud_scope() -> None:
    payload = StudioSimulationRunCreateRequest.model_validate(
        {
            "workflowId": "wf_1",
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "startTime": "2026-01-01T00:00:00Z",
            "endTime": "2026-01-02T00:00:00Z",
            "workerContext": {"source": "simulation-test"},
        }
    )

    scoped = simulation_api._with_worker_context(payload, _cloud_request())  # type: ignore[arg-type]

    assert scoped.worker_context["source"] == "simulation-test"
    assert scoped.worker_context["__cloudTenantId__"] == "tenant_1"
    assert scoped.worker_context["__cloudUserId__"] == "user_1"
    assert scoped.worker_context["__cloudAsyncMaxConcurrentJobs__"] == "2"
