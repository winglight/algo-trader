import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.optimizer_service import combinations_store
from src.optimizer_service.routes import include_routes


@pytest.mark.skipif(not combinations_store.is_pyarrow_available(), reason="pyarrow is required")
def test_plan_combinations_route_returns_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyarrow = pytest.importorskip("pyarrow")
    pyarrow_dataset = pytest.importorskip("pyarrow.dataset")
    pyarrow_parquet = pytest.importorskip("pyarrow.parquet")

    monkeypatch.setattr(combinations_store, "OPTIMIZER_DATA_ROOT", tmp_path)

    plan_id = "plan-route"
    plan_dir = tmp_path / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    rows_task_one = [
        {
            "plan_id": plan_id,
            "task_id": "task-1",
            "job_id": "job-1",
            "combination_index": 1,
            "parameters_json": json.dumps({"alpha": 0.1, "beta": 2}),
            "metric_score": 0.91,
            "metric_sharpe_ratio": 1.24,
            "metric_total_return": 0.33,
            "metric_hit_rate": 0.6,
            "completed_at": datetime(2024, 6, 1, tzinfo=timezone.utc),
            "summary_best_score": 1.05,
            "summary_successful_combinations": 8,
            "5m-sharpe": 1.18,
            "5m-total_return": 0.24,
        },
        {
            "plan_id": plan_id,
            "task_id": "task-1",
            "job_id": "job-1",
            "combination_index": 2,
            "parameters_json": json.dumps({"alpha": 0.2}),
            "metric_score": 0.75,
            "metric_sharpe_ratio": 1.05,
            "completed_at": datetime(2024, 6, 1, tzinfo=timezone.utc),
            "summary_best_score": 1.05,
            "summary_successful_combinations": 8,
            "5m-sharpe": 1.02,
        },
    ]

    rows_task_two = [
        {
            "plan_id": plan_id,
            "task_id": "task-2",
            "job_id": "job-2",
            "feature": "alpha",
            "combination_index": 3,
            "parameters_json": json.dumps({"alpha": 0.3}),
            "metric_total_return": 0.41,
            "summary_best_sharpe": 1.4,
            "summary_tested_combinations": 10,
            "task_best_score": 0.82,
            "completed_at": datetime(2024, 6, 2, tzinfo=timezone.utc),
            "1h-sharpe": 1.08,
            "1h-total_return": 0.31,
        }
    ]

    pyarrow_parquet.write_table(pyarrow.Table.from_pylist(rows_task_one), plan_dir / "task-1.parquet")
    pyarrow_parquet.write_table(pyarrow.Table.from_pylist(rows_task_two), plan_dir / "task-2.parquet")

    dataset = pyarrow_dataset.dataset(plan_dir, format="parquet")
    assert list(dataset.get_fragments())

    app = FastAPI()
    include_routes(app)

    with TestClient(app) as client:
        response = client.get(f"/optimize/plans/{plan_id}/combinations")
        assert response.status_code == 200
        payload = response.json()

        assert payload["planId"] == plan_id
        assert payload["total"] == 3
        assert len(payload["entries"]) == 3

        first = payload["entries"][0]
        assert first["taskId"] == "task-1"
        assert first["metrics"]["score"] == pytest.approx(0.91)
        assert first["horizons"]["5m"]["sharpe"] == pytest.approx(1.18)
        assert "5m-sharpe" in first["horizonColumns"]
        assert first["parameters"]["alpha"] == pytest.approx(0.1)
        assert first["parameters"]["beta"] == 2

        last = payload["entries"][-1]
        assert last["taskId"] == "task-2"
        assert last["score"] == pytest.approx(0.82)
        assert "1h" in last["horizons"]
        assert "1h-total_return" in last["horizonColumns"]

        assert "5m" in payload["horizonFields"]
        assert "sharpe" in payload["horizonFields"]["5m"]

        paged = client.get(
            f"/optimize/plans/{plan_id}/combinations",
            params={"offset": 1, "limit": 1, "sort": "score", "order": "asc"},
        )
        assert paged.status_code == 200
        paged_payload = paged.json()
        assert paged_payload["total"] == 3
        assert len(paged_payload["entries"]) == 1
        assert paged_payload["entries"][0]["combinationIndex"] == 1
