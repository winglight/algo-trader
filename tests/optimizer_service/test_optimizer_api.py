from __future__ import annotations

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


class StubOptimizerService:
    def __init__(self, snapshot: OptimizerJobSnapshot) -> None:
        self.snapshot = snapshot

    async def get_job(self, job_id: str) -> OptimizerJobSnapshot | None:
        if job_id == self.snapshot.id:
            return self.snapshot
        return None


def _create_client(snapshot: OptimizerJobSnapshot) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.optimizer_service = StubOptimizerService(snapshot)
    return TestClient(app)


def _build_snapshot() -> OptimizerJobSnapshot:
    now = datetime(2024, 6, 2, 15, 45, tzinfo=timezone.utc)
    parameter_space = OptimizerParameterSpace()
    top_combinations: list[dict[str, Any]] = [
        {"index": 1, "parameters": {"alpha": 0.1}, "score": 1.1},
        {"index": 2, "parameters": {"alpha": 0.2}, "score": 1.0},
    ]
    result = OptimizerJobResult(
        id="job-api",
        best_parameters={"alpha": 0.1},
        summary={
            "score": 2.5,
            "combination_count": 2,
            "top_combinations": list(top_combinations),
        },
        combinations=list(top_combinations),
        combinations_uri="file://plan-api/job-api.parquet",
        samples=2,
        completed_at=now,
    )
    chunk_payload = {
        "count": 2,
        "completed": 2,
        "completed_chunks": [1, 2],
        "results": {
            "1": {
                "best_parameters": {"alpha": 0.1},
                "summary": {"score": 1.1},
                "samples": 1,
                "completed_at": now.isoformat(),
                "combinations_uri": "file://chunk-1.parquet",
                "top_combinations": [top_combinations[0]],
            },
            "2": {
                "best_parameters": {"alpha": 0.2},
                "summary": {"score": 1.0},
                "samples": 1,
                "completed_at": now.isoformat(),
                "combinations_uri": "file://chunk-2.parquet",
                "top_combinations": [top_combinations[1]],
            },
        },
        "staging": {
            "summary": {"score": 2.5},
            "combinations_uri": [
                "file://chunk-1.parquet",
                "file://chunk-2.parquet",
            ],
            "top_combinations": list(top_combinations),
        },
    }
    return OptimizerJobSnapshot(
        id="job-api",
        plan_id="plan-api",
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


def test_get_job_includes_top_combinations_and_combinations_uri() -> None:
    snapshot = _build_snapshot()
    client = _create_client(snapshot)

    response = client.get(f"/optimizer/tasks/{snapshot.id}")
    assert response.status_code == 200

    payload = response.json()
    job = payload["job"]
    result = job["result"]

    assert result["summary"]["score"] == pytest.approx(2.5)
    assert len(result["summary"]["top_combinations"]) == 2
    assert result["summary"]["top_combinations"][0]["score"] == pytest.approx(1.1)
    assert result["combinations_uri"] == "file://plan-api/job-api.parquet"

    chunks = job.get("chunks")
    assert isinstance(chunks, dict)
    assert chunks["results"]["1"]["combinations_uri"] == "file://chunk-1.parquet"
    assert chunks["staging"]["combinations_uri"] == [
        "file://chunk-1.parquet",
        "file://chunk-2.parquet",
    ]
