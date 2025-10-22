from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from src.optimizer_service.plan_store import OptimizerPlan, OptimizerPlanStore
from src.optimizer_service import combinations_store


class RepositoryWithIds:
    def __init__(self) -> None:
        self.plans: dict[str, OptimizerPlan] = {}
        self._counter = 0

    async def list_plans(self) -> list[OptimizerPlan]:
        return list(self.plans.values())

    async def create(self, plan: OptimizerPlan) -> OptimizerPlan:
        if not plan.id:
            self._counter += 1
            plan.id = f"plan-{self._counter}"
        self.plans[plan.id] = plan
        return plan

    async def update(self, plan: OptimizerPlan) -> OptimizerPlan:
        if not plan.id:
            raise ValueError("plan must have an id before update")
        self.plans[plan.id] = plan
        return plan

    async def delete(self, plan_id: str) -> bool:
        return self.plans.pop(plan_id, None) is not None


@pytest.mark.anyio("asyncio")
async def test_complete_task_persists_combinations_and_cleanup(tmp_path, monkeypatch) -> None:
    pytest.importorskip("pyarrow")
    from pyarrow import parquet as pq

    repository = RepositoryWithIds()
    store = OptimizerPlanStore(repository)
    await store.startup()

    monkeypatch.setattr(combinations_store, "OPTIMIZER_DATA_ROOT", tmp_path)

    plan = await store.create_plan(
        {
            "name": "Persistence Plan",
            "symbol": "ES",
            "algorithm": "grid",
            "parameters": {"base": {"alpha": [0.1, 0.2]}},
        }
    )

    report = await store.run_plan(plan.id, job_id="job-123")

    combinations = [
        {
            "index": 1,
            "parameters": {"alpha": 0.1},
            "score": 0.88,
            "metrics": {
                "sharpe_ratio": 1.2,
                "max_drawdown": -0.05,
                "total_return": 0.25,
                "win_rate": 0.6,
                "horizon_statistics": {
                    "5m": {"average_return": 0.02, "total_return": 0.14},
                    "1h": {"average_return": 0.03, "total_return": 0.30},
                },
            },
        },
        {
            "index": 2,
            "parameters": {"alpha": 0.2},
            "metrics": {
                "sharpe_ratio": 1.0,
                "max_drawdown": -0.03,
                "total_return": 0.35,
                "win_rate": 0.55,
                "horizon_statistics": {
                    "5m": {"average_return": 0.018, "total_return": 0.12},
                    "1h": {"average_return": 0.028, "total_return": 0.24},
                },
            },
        },
    ]

    result = {
        "summary": {
            "best_score": 0.95,
            "combination_count": len(combinations),
        },
        "combinations": combinations,
        "completed_at": datetime.now(timezone.utc),
    }

    await store.complete_task(
        report.task_id,
        state="completed",
        job_id="job-123",
        result=result,
    )

    target_path = tmp_path / plan.id / f"{report.task_id}.parquet"
    assert target_path.exists()

    table = pq.read_table(target_path)
    rows = table.to_pylist()
    assert len(rows) == 2

    first = rows[0]
    assert first["plan_id"] == plan.id
    assert first["job_id"] == "job-123"
    assert first["summary_best_score"] == pytest.approx(0.95)
    assert first["task_best_score"] == pytest.approx(0.95)
    assert first["metric_score"] == pytest.approx(0.88)
    assert first["metric_hit_rate"] == pytest.approx(0.6)
    assert first["5m-average_return"] == pytest.approx(0.02)
    assert first["1h-total_return"] == pytest.approx(0.30)

    params = json.loads(first["parameters_json"])
    assert params == {"alpha": 0.1}

    await store.delete_plan(plan.id)
    assert not (tmp_path / plan.id).exists()


@pytest.mark.anyio("asyncio")
async def test_complete_task_preserves_zero_metric_summary(tmp_path, monkeypatch) -> None:
    pytest.importorskip("pyarrow")
    from pyarrow import parquet as pq

    repository = RepositoryWithIds()
    store = OptimizerPlanStore(repository)
    await store.startup()

    monkeypatch.setattr(combinations_store, "OPTIMIZER_DATA_ROOT", tmp_path)

    plan = await store.create_plan(
        {
            "name": "Zero Metric Plan",
            "symbol": "ES",
            "algorithm": "grid",
            "parameters": {"base": {"alpha": [0.1]}},
        }
    )

    report = await store.run_plan(plan.id, job_id="job-zero")

    result = {
        "summary": {
            "sharpe_ratio": 0.0,
            "max_drawdown": 0.0,
            "combination_count": 1,
            "best_score": 0.0,
        },
        "combinations": [
            {
                "index": 1,
                "parameters": {"alpha": 0.1},
                "metrics": {
                    "sharpe_ratio": 0.0,
                    "max_drawdown": 0.0,
                },
            }
        ],
        "samples": 1,
        "completed_at": datetime.now(timezone.utc),
    }

    await store.complete_task(
        report.task_id,
        state="completed",
        job_id="job-zero",
        result=result,
    )

    stored_reports = await store.list_reports(plan.id)
    stored_report = next(item for item in stored_reports if item.task_id == report.task_id)
    assert stored_report.report is not None
    assert stored_report.report["summary"]["best_sharpe"] == pytest.approx(0.0)
    assert stored_report.report["summary"]["best_max_drawdown"] == pytest.approx(0.0)

    target_path = tmp_path / plan.id / f"{report.task_id}.parquet"
    assert target_path.exists()
    table = pq.read_table(target_path)
    rows = table.to_pylist()
    assert rows[0]["summary_best_sharpe"] == pytest.approx(0.0)
    assert rows[0]["summary_best_max_drawdown"] == pytest.approx(0.0)


@pytest.mark.anyio("asyncio")
async def test_complete_task_deleted_removes_persisted_file(tmp_path, monkeypatch) -> None:
    repository = RepositoryWithIds()
    store = OptimizerPlanStore(repository)
    await store.startup()

    monkeypatch.setattr(combinations_store, "OPTIMIZER_DATA_ROOT", tmp_path)

    plan = await store.create_plan(
        {
            "name": "Deletion Plan",
            "symbol": "ES",
            "algorithm": "grid",
            "parameters": {"base": {"alpha": [0.1, 0.2]}},
        }
    )

    report = await store.run_plan(plan.id, job_id="job-123")

    plan_directory = tmp_path / plan.id
    plan_directory.mkdir(parents=True, exist_ok=True)
    target_path = plan_directory / f"{report.task_id}.parquet"
    target_path.write_text("placeholder")

    assert target_path.exists()

    await store.complete_task("job-123", state="deleted", job_id="job-123")

    assert not target_path.exists()
    if plan_directory.exists():
        assert list(plan_directory.iterdir()) == []
