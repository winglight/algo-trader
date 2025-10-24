from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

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
    pyarrow = pytest.importorskip("pyarrow")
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

    source_rows = [
        {
            "plan_id": plan.id,
            "task_id": report.task_id,
            "job_id": "job-123",
            "combination_index": 1,
            "parameters_json": json.dumps({"alpha": 0.1}),
            "metric_score": 0.88,
            "metric_hit_rate": 0.6,
            "metric_sharpe_ratio": 1.2,
            "metric_total_return": 0.25,
            "summary_best_score": 0.95,
            "summary_successful_combinations": 2,
            "summary_tested_combinations": 2,
            "summary_best_sharpe": 1.2,
            "summary_best_max_drawdown": -0.05,
            "task_best_score": 0.95,
            "5m-average_return": 0.02,
            "1h-total_return": 0.30,
        },
        {
            "plan_id": plan.id,
            "task_id": report.task_id,
            "job_id": "job-123",
            "combination_index": 2,
            "parameters_json": json.dumps({"alpha": 0.2}),
            "metric_score": 0.8,
            "metric_sharpe_ratio": 1.0,
            "metric_total_return": 0.35,
            "summary_best_score": 0.95,
            "summary_successful_combinations": 2,
            "summary_tested_combinations": 2,
            "summary_best_sharpe": 1.2,
            "summary_best_max_drawdown": -0.05,
            "task_best_score": 0.95,
            "5m-average_return": 0.018,
            "1h-total_return": 0.24,
        },
    ]

    source_path = tmp_path / "aggregated.parquet"
    pq.write_table(pyarrow.Table.from_pylist(source_rows), source_path)

    result = {
        "summary": {
            "best_score": 0.95,
            "best_sharpe": 1.2,
            "best_max_drawdown": -0.05,
            "tested_combinations": 2,
            "successful_combinations": 2,
            "combination_count": 2,
        },
        "horizons": {
            "5m": {"average_return": 0.02},
            "1h": {"total_return": 0.3},
        },
        "combinations_uri": source_path.as_uri(),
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
    pyarrow = pytest.importorskip("pyarrow")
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

    source_rows = [
        {
            "plan_id": plan.id,
            "task_id": report.task_id,
            "job_id": "job-zero",
            "combination_index": 1,
            "parameters_json": json.dumps({"alpha": 0.1}),
            "metric_sharpe_ratio": 0.0,
            "metric_max_drawdown": 0.0,
            "summary_best_sharpe": 0.0,
            "summary_best_max_drawdown": 0.0,
            "summary_successful_combinations": 1,
            "summary_tested_combinations": 1,
        }
    ]

    source_path = tmp_path / "zero.parquet"
    pq.write_table(pyarrow.Table.from_pylist(source_rows), source_path)

    result = {
        "summary": {
            "best_sharpe": 0.0,
            "best_max_drawdown": 0.0,
            "best_score": 0.0,
            "tested_combinations": 1,
            "successful_combinations": 1,
            "combination_count": 1,
        },
        "samples": 1,
        "combinations_uri": source_path.as_uri(),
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
    chunk_path = plan_directory / f"{report.task_id}.chunk00001.parquet"
    chunk_path.write_text("chunk")

    assert target_path.exists()

    await store.complete_task("job-123", state="deleted", job_id="job-123")

    assert not target_path.exists()
    assert not chunk_path.exists()
    if plan_directory.exists():
        assert list(plan_directory.iterdir()) == []


@pytest.mark.anyio("asyncio")
async def test_complete_task_appends_and_merges_chunks(tmp_path, monkeypatch) -> None:
    pytest.importorskip("pyarrow")
    from pyarrow import parquet as pq

    repository = RepositoryWithIds()
    store = OptimizerPlanStore(repository)
    await store.startup()

    monkeypatch.setattr(combinations_store, "OPTIMIZER_DATA_ROOT", tmp_path)

    plan = await store.create_plan(
        {
            "name": "Chunk Plan",
            "symbol": "ES",
            "algorithm": "grid",
            "parameters": {"base": {"alpha": [0.1, 0.2]}},
        }
    )

    report = await store.run_plan(plan.id, job_id="chunk-job")

    first_combination = {
        "index": 1,
        "parameters": {"alpha": 0.1},
        "metrics": {"sharpe_ratio": 1.0},
    }
    first_result = {
        "summary": {
            "best_score": 0.5,
            "tested_combinations": 1,
            "successful_combinations": 1,
            "combination_count": 1,
        },
        "combinations": [first_combination],
        "chunk_index": 1,
        "chunk_count": 2,
        "completed_at": datetime.now(timezone.utc),
        "chunks": {
            "count": 2,
            "completed": 1,
            "completed_chunks": [1],
            "results": {
                "1": {
                    "summary": {"best_score": 0.5},
                    "samples": 1,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "combinations": [first_combination],
                }
            },
            "staging": {
                "summary": {
                    "best_score": 0.5,
                    "tested_combinations": 1,
                    "successful_combinations": 1,
                },
                "samples": 1,
                "combinations": [first_combination],
            },
        },
    }

    await store.complete_task(
        report.task_id,
        state="running",
        job_id="chunk-job",
        result=first_result,
    )

    chunk_dir = tmp_path / plan.id
    first_chunk = chunk_dir / f"{report.task_id}.chunk00001.parquet"
    assert first_chunk.exists()
    assert (
        combinations_store.get_task_chunk_count(
            plan.id, report.task_id, base_path=tmp_path
        )
        == 1
    )
    final_path = chunk_dir / f"{report.task_id}.parquet"
    assert not final_path.exists()

    interim_reports = await store.list_reports(plan.id)
    interim_report = next(item for item in interim_reports if item.task_id == report.task_id)
    assert interim_report.runtime is not None
    chunks_runtime = interim_report.runtime.get("chunks") if interim_report.runtime else None
    assert isinstance(chunks_runtime, dict)
    assert chunks_runtime.get("completed") == 1
    assert chunks_runtime.get("results", {}).get("1", {}).get("summary", {}).get("best_score") == pytest.approx(0.5)

    second_combination = {
        "index": 2,
        "parameters": {"alpha": 0.2},
        "metrics": {"sharpe_ratio": 1.5},
        "score": 0.8,
    }
    second_result = {
        "summary": {
            "best_score": 0.8,
            "tested_combinations": 2,
            "successful_combinations": 2,
            "combination_count": 2,
        },
        "combinations": [second_combination],
        "chunk_index": 2,
        "chunk_count": 2,
        "completed_at": datetime.now(timezone.utc),
        "chunks": {
            "count": 2,
            "completed": 2,
            "completed_chunks": [1, 2],
            "results": {
                "1": {
                    "summary": {"best_score": 0.5},
                    "samples": 1,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "combinations": [first_combination],
                },
                "2": {
                    "summary": {"best_score": 0.8},
                    "samples": 1,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "combinations": [second_combination],
                },
            },
            "staging": {
                "summary": {
                    "best_score": 0.8,
                    "tested_combinations": 2,
                    "successful_combinations": 2,
                },
                "samples": 2,
                "combinations": [first_combination, second_combination],
            },
        },
    }

    await store.complete_task(
        report.task_id,
        state="completed",
        job_id="chunk-job",
        result=second_result,
    )

    assert final_path.exists()
    assert not first_chunk.exists()
    table = pq.read_table(final_path)
    rows = table.to_pylist()
    assert len(rows) == 2
    assert rows[0]["metric_sharpe_ratio"] == pytest.approx(1.0)
    assert rows[1]["metric_sharpe_ratio"] == pytest.approx(1.5)
    assert (
        combinations_store.get_task_chunk_count(
            plan.id, report.task_id, base_path=tmp_path
        )
        == 0
    )
    assert (
        combinations_store.cleanup_task_chunk_files(
            plan.id, report.task_id, base_path=tmp_path
        )
        == 0
    )

    reports = await store.list_reports(plan.id)
    stored_report = next(item for item in reports if item.task_id == report.task_id)
    assert stored_report.state == "completed"
    assert stored_report.report is not None
    assert stored_report.report["summary"]["successful_combinations"] == 2
    assert stored_report.runtime is not None
    chunks_runtime = stored_report.runtime.get("chunks") if stored_report.runtime else None
    assert isinstance(chunks_runtime, dict)
    assert chunks_runtime.get("completed") == 2
    assert chunks_runtime.get("results", {}).get("2", {}).get("summary", {}).get("best_score") == pytest.approx(0.8)

    await store.startup()
    reloaded_reports = await store.list_reports(plan.id)
    reloaded_report = next(item for item in reloaded_reports if item.task_id == report.task_id)
    assert reloaded_report.runtime is not None
    reloaded_chunks = reloaded_report.runtime.get("chunks") if reloaded_report.runtime else None
    assert isinstance(reloaded_chunks, dict)
    assert reloaded_chunks.get("completed") == 2


def test_write_task_combinations_accepts_parquet_uri(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    import pyarrow as pa
    from pyarrow import parquet as pq

    source_table = pa.table(
        {
            "plan_id": ["plan-uri"],
            "task_id": ["task-001"],
            "metric_score": [1.23],
        }
    )
    source_path = tmp_path / "input.parquet"
    pq.write_table(source_table, source_path)

    target_uri = combinations_store.write_task_combinations(
        "plan-uri",
        "task-001",
        result={},
        parquet_uri=str(source_path),
        base_path=tmp_path,
    )

    assert isinstance(target_uri, str)
    parsed = urlparse(target_uri)
    assert parsed.scheme == "file"
    target_path = Path(unquote(parsed.path))
    assert target_path == tmp_path / "plan-uri" / "task-001.parquet"
    assert target_path.exists()
    stored = pq.read_table(target_path)
    assert stored.to_pylist() == source_table.to_pylist()
