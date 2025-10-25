from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from typing import Mapping

import pytest

from src.optimizer_service import combinations_store


def _build_streaming_row(
    index: int,
    *,
    feature: str | None = None,
    parameters: Mapping[str, object] | None = None,
    metrics: Mapping[str, object] | None = None,
    score: float | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "index": index,
        "feature": feature,
        "parameters_json": json.dumps(parameters or {}, separators=(",", ":")),
        "metrics_json": json.dumps(metrics or {}, separators=(",", ":")),
    }
    if score is not None:
        payload["score"] = float(score)
    return payload


def _build_combination(index: int, score: float) -> dict[str, object]:
    return {
        "index": index,
        "parameters": {"alpha": score},
        "metrics": {"score": score},
    }


def test_write_task_combinations_persists_chunk_file(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    from pyarrow import parquet as pq

    plan_id = "plan-write"
    task_id = "task-001"
    combinations = [
        _build_combination(1, 0.9),
        _build_combination(2, 1.1),
    ]

    uri = combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        combinations=combinations,
        chunk_index=1,
        completed_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        summary={"best_score": 1.1, "tested_combinations": 2},
        score=1.1,
        base_path=tmp_path,
    )

    assert isinstance(uri, str)
    parsed = urlparse(uri)
    assert parsed.scheme == "file"
    chunk_path = Path(unquote(parsed.path))
    assert chunk_path.exists()
    assert chunk_path.name == f"{task_id}.chunk00001.parquet"
    final_path = tmp_path / plan_id / f"{task_id}.parquet"
    assert not final_path.exists()

    table = pq.read_table(chunk_path)
    rows = table.to_pylist()
    assert len(rows) == 2
    assert rows[0]["plan_id"] == plan_id
    assert rows[0]["task_id"] == task_id


def test_merge_task_combination_chunks_merges_into_final_dataset(tmp_path) -> None:
    pytest.importorskip("pyarrow")
    from pyarrow import parquet as pq

    plan_id = "plan-merge"
    task_id = "task-merge"
    summary = {"best_score": 2.0, "tested_combinations": 3}
    completed_at = datetime(2024, 1, 2, tzinfo=timezone.utc)

    combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        combinations=[_build_combination(1, 0.8)],
        chunk_index=1,
        completed_at=completed_at,
        summary=summary,
        score=0.8,
        base_path=tmp_path,
    )
    combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        combinations=[_build_combination(2, 1.2)],
        chunk_index=2,
        completed_at=completed_at,
        summary=summary,
        score=1.2,
        base_path=tmp_path,
    )

    merged_uri = combinations_store.merge_task_combination_chunks(
        plan_id,
        task_id,
        base_path=tmp_path,
    )

    assert isinstance(merged_uri, str)
    merged_path = Path(unquote(urlparse(merged_uri).path))
    assert merged_path.exists()

    table = pq.read_table(merged_path)
    rows = table.to_pylist()
    assert [row["combination_index"] for row in rows] == [1, 2]
    assert rows[0]["summary_tested_combinations"] == 3

    assert (
        combinations_store.get_task_chunk_count(plan_id, task_id, base_path=tmp_path)
        == 0
    )
    plan_directory = tmp_path / plan_id
    leftover_chunks = list(plan_directory.glob(f"{task_id}.chunk*.parquet"))
    assert leftover_chunks == []


def test_write_task_combinations_transforms_streamed_dataset(tmp_path) -> None:
    _ = pytest.importorskip("pyarrow")
    import pyarrow as pa
    from pyarrow import parquet as pq

    plan_id = "plan-stream"
    task_id = "task-stream"
    summary = {"best_score": 0.9, "tested_combinations": 1, "successful_combinations": 1}
    metrics = {
        "sharpe_ratio": 1.5,
        "max_drawdown": -0.12,
        "total_return": 0.42,
        "win_rate": 0.6,
        "objective": 0.75,
    }

    source_table = pa.Table.from_pylist(
        [
            _build_streaming_row(
                1,
                feature="alpha",
                parameters={"alpha": 0.1, "beta": 0.2},
                metrics=metrics,
                score=0.75,
            )
        ]
    )
    source_path = tmp_path / "stream.parquet"
    pq.write_table(source_table, source_path)

    target_uri = combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        job_id="job-stream",
        completed_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
        summary=summary,
        score=0.9,
        base_path=tmp_path,
        parquet_uri=str(source_path),
    )

    assert isinstance(target_uri, str)
    parsed = urlparse(target_uri)
    assert parsed.scheme == "file"
    target_path = Path(unquote(parsed.path))
    assert target_path.exists()

    stored_table = pq.read_table(target_path)
    rows = stored_table.to_pylist()
    assert len(rows) == 1
    row = rows[0]
    assert row["plan_id"] == plan_id
    assert row["task_id"] == task_id
    assert row["job_id"] == "job-stream"
    assert row["metric_score"] == pytest.approx(0.75)
    assert row["metric_sharpe_ratio"] == pytest.approx(metrics["sharpe_ratio"])
    assert row["metric_total_return"] == pytest.approx(metrics["total_return"])
    assert row["summary_best_score"] == pytest.approx(summary["best_score"])
    assert row["task_best_score"] == pytest.approx(0.9)


def test_write_task_combinations_reuses_canonical_dataset(tmp_path) -> None:
    _ = pytest.importorskip("pyarrow")
    import pyarrow as pa
    from pyarrow import parquet as pq

    plan_id = "plan-canonical"
    task_id = "task-canonical"
    summary = {"best_score": 1.0, "tested_combinations": 1, "successful_combinations": 1}
    metrics = {
        "score": 1.0,
        "sharpe_ratio": 1.25,
        "total_return": 0.55,
    }

    source_table = pa.Table.from_pylist([_build_streaming_row(1, metrics=metrics)])
    source_path = tmp_path / "stream.parquet"
    pq.write_table(source_table, source_path)

    first_uri = combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        job_id="job-canonical",
        completed_at=datetime(2024, 1, 4, tzinfo=timezone.utc),
        summary=summary,
        score=1.0,
        base_path=tmp_path,
        parquet_uri=str(source_path),
    )

    assert isinstance(first_uri, str)
    first_path = Path(unquote(urlparse(first_uri).path))
    assert first_path.exists()

    # Reuse the canonical dataset without rewriting metrics or indices.
    second_uri = combinations_store.write_task_combinations(
        plan_id,
        task_id,
        result={},
        base_path=tmp_path,
        parquet_uri=str(first_path),
    )

    assert isinstance(second_uri, str)
    assert second_uri == first_uri

    stored_table = pq.read_table(first_path)
    rows = stored_table.to_pylist()
    assert len(rows) == 1
    row = rows[0]
    assert row["metric_score"] == pytest.approx(1.0)
    assert row["metric_sharpe_ratio"] == pytest.approx(metrics["sharpe_ratio"])
    assert row["metric_total_return"] == pytest.approx(metrics["total_return"])
    assert row["combination_index"] == 1
