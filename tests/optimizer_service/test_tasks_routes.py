import json
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.optimizer_service.models import (
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)
from src.optimizer_service.routes.tasks import router


class DeleteJobStubService:
    def __init__(self) -> None:
        self.behaviour: dict[str, object] = {}

    async def delete_job(self, job_id: str) -> bool:
        outcome = self.behaviour.get(job_id)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, bool):
            return outcome
        return True


class OptimizerJobStubService(DeleteJobStubService):
    def __init__(self, snapshot: OptimizerJobSnapshot | None = None) -> None:
        super().__init__()
        self.snapshot = snapshot

    async def get_job(self, job_id: str) -> OptimizerJobSnapshot | None:
        if self.snapshot and self.snapshot.id == job_id:
            return self.snapshot
        return None


def _create_app(service: DeleteJobStubService) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.optimizer_service = service
    return TestClient(app)


def _build_snapshot(chunk_payload: dict[str, Any]) -> OptimizerJobSnapshot:
    now = datetime(2024, 6, 2, 12, 30, tzinfo=timezone.utc)
    parameter_space = OptimizerParameterSpace()
    result = OptimizerJobResult(
        id="job-1",
        best_parameters={"alpha": 0.1},
        summary={"best_score": 1.0},
        combinations=[
            {"index": 1, "parameters": {"alpha": 0.1}, "metrics": {"score": 1.0}},
            {"index": 2, "parameters": {"alpha": 0.2}, "metrics": {"score": 0.9}},
        ],
        samples=2,
        completed_at=now,
    )
    return OptimizerJobSnapshot(
        id="job-1",
        plan_id="plan-1",
        strategy_id="grid",
        objective="sharpe",
        status=OptimizerJobStatus.COMPLETED,
        progress=1.0,
        created_at=now,
        updated_at=now,
        metadata={"_chunks": chunk_payload},
        parameter_space=parameter_space,
        result=result,
        error=None,
        legacy_job_id=None,
    )


def test_delete_job_returns_deleted_response() -> None:
    service = DeleteJobStubService()
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/job-1")
    assert response.status_code == 200
    payload = response.json()
    assert payload == {"deleted": True, "status": "deleted"}


def test_delete_job_not_found_returns_404() -> None:
    service = DeleteJobStubService()
    service.behaviour["missing"] = False
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/missing")
    assert response.status_code == 404
    assert response.json()["detail"] == "Optimizer job not found"


def test_delete_job_running_returns_conflict() -> None:
    service = DeleteJobStubService()
    service.behaviour["running"] = ValueError("job running")
    client = _create_app(service)

    response = client.delete("/optimizer/tasks/running")
    assert response.status_code == 409
    assert response.json()["detail"] == "job running"


def test_list_job_chunks_returns_normalised_entries() -> None:
    chunk_payload = {
        "count": 3,
        "completed": 1,
        "completed_chunks": [1],
        "results": {
            "1": {
                "index": 1,
                "summary": {"best_score": "0.95", "tested_combinations": 10},
                "samples": 42,
                "download": {
                    "uri": "https://example.com/chunk-1.json",
                    "id": "chunk-1",
                    "chunk": 1,
                },
                "completed_at": "2024-06-02T12:00:00Z",
            },
        },
        "progress": {
            "2": {
                "chunk": "2",
                "percent": 0.5,
                "samples": "18",
                "status": "running",
                "updated_at": "2024-06-02T12:15:00Z",
            }
        },
        "staging": {"summary": {"tested_combinations": 18}},
    }
    snapshot = _build_snapshot(chunk_payload)
    service = OptimizerJobStubService(snapshot)
    client = _create_app(service)

    response = client.get("/optimizer/tasks/job-1/chunks")
    assert response.status_code == 200
    payload = response.json()

    assert payload["jobId"] == "job-1"
    assert payload["planId"] == "plan-1"
    assert payload["totalChunks"] == 3
    assert payload["completed"] == 1
    assert payload["completedChunks"] == [1]
    assert payload.get("staging", {}).get("summary", {}).get("tested_combinations") == 18

    assert len(payload["chunks"]) == 3
    first_chunk = payload["chunks"][0]
    assert first_chunk["chunkId"] == 1
    assert first_chunk["status"] == "completed"
    assert float(first_chunk["result"]["summary"]["best_score"]) == pytest.approx(0.95)

    second_chunk = payload["chunks"][1]
    assert second_chunk["chunkId"] == 2
    assert second_chunk["status"] == "running"
    assert second_chunk["detail"]["percent"] == pytest.approx(0.5)

    third_chunk = payload["chunks"][2]
    assert third_chunk["chunkId"] == 3
    assert third_chunk["status"] == "pending"


def test_download_chunk_combinations_streams_json_payload() -> None:
    chunk_payload = {
        "count": 2,
        "completed": 2,
        "completed_chunks": [1, 2],
        "results": {
            "1": {
                "index": 1,
                "summary": {"best_score": 0.9},
                "combinations": [
                    {"index": 1, "parameters": {"alpha": 0.1}, "metrics": {"score": 0.9}},
                    {"index": 2, "parameters": {"alpha": 0.2}, "metrics": {"score": 0.85}},
                ],
            }
        },
    }
    snapshot = _build_snapshot(chunk_payload)
    service = OptimizerJobStubService(snapshot)
    client = _create_app(service)

    response = client.get("/optimizer/tasks/job-1/chunks/1/download")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["content-disposition"].endswith('"optimizer-job-job-1-chunk-1.json"')

    data = json.loads(response.content)
    assert isinstance(data, list)
    assert len(data) == 2
    assert data[0]["parameters"]["alpha"] == pytest.approx(0.1)


def test_download_chunk_combinations_missing_results_returns_not_found() -> None:
    chunk_payload = {
        "count": 1,
        "completed": 1,
        "completed_chunks": [1],
        "results": {
            "1": {
                "index": 1,
                "summary": {},
                "combinations": [],
            }
        },
    }
    snapshot = _build_snapshot(chunk_payload)
    service = OptimizerJobStubService(snapshot)
    client = _create_app(service)

    response = client.get("/optimizer/tasks/job-1/chunks/1/download")
    assert response.status_code == 404
    assert response.json()["detail"] == "Chunk combinations not available"


def test_download_chunk_combinations_unsupported_scheme_returns_error() -> None:
    chunk_payload = {
        "count": 1,
        "completed": 1,
        "completed_chunks": [1],
        "results": {
            "1": {
                "index": 1,
                "summary": {},
                "combinations": [],
                "combinations_uri": "s3://bucket/chunk-1",
            }
        },
    }
    snapshot = _build_snapshot(chunk_payload)
    service = OptimizerJobStubService(snapshot)
    client = _create_app(service)

    response = client.get("/optimizer/tasks/job-1/chunks/1/download")
    assert response.status_code == 400
    assert "Unsupported URI scheme" in response.json()["detail"]
