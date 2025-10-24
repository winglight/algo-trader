from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from src.optimizer_service import combinations_store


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
