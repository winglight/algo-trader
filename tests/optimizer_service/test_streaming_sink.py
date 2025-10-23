from __future__ import annotations

from pathlib import Path

import pytest

from src.optimizer_service.streaming_sink import (
    BatchContext,
    CombinationStreamingSink,
    load_streamed_combinations,
)


def test_streaming_sink_writes_chunked_parquet(tmp_path: Path) -> None:
    sink = CombinationStreamingSink(chunk_size=2, base_path=tmp_path / "sink")

    for index in range(5):
        sink.emit(
            {
                "index": index + 1,
                "feature": None if index % 2 == 0 else "alt",
                "parameters": {"alpha": index},
                "metrics": {
                    "sharpe_ratio": float(index),
                    "horizon_statistics": {
                        "5m": {"average_return": float(index) / 10.0, "hit_rate": 0.5}
                    },
                },
                "score": float(index),
            }
        )

    uri = sink.finalize()
    chunk_files = sorted((tmp_path / "sink").glob("*.parquet"))
    assert len(chunk_files) == 3

    combinations = load_streamed_combinations(uri)
    assert len(combinations) == 5
    assert combinations[0]["parameters"]["alpha"] == 0
    assert combinations[-1]["metrics"]["sharpe_ratio"] == pytest.approx(4.0)


def test_streaming_sink_flushes_when_batch_finalizes(tmp_path: Path) -> None:
    sink = CombinationStreamingSink(chunk_size=10, base_path=tmp_path / "sink-batch")

    for index in range(3):
        context = BatchContext(
            batch_id="chunk-001",
            chunk_index=1,
            position=index,
            size=3,
        )
        artifact = sink.emit(
            {
                "index": index + 1,
                "feature": "feature",
                "parameters": {"alpha": index},
                "metrics": {"sharpe_ratio": float(index)},
                "score": float(index),
            },
            batch=context,
        )
        if index < 2:
            assert artifact is None
        else:
            assert artifact is not None

    uri = sink.finalize()
    chunk_files = sorted((tmp_path / "sink-batch").glob("*.parquet"))
    assert len(chunk_files) == 1
    assert uri.startswith("file:")

