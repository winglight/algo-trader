from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from src.ai.trend_probability.data.dataset_manager import (
    DatasetArtifact,
    DatasetManager,
    DatasetOutputMode,
    DatasetSplit,
)


@pytest.fixture
def manager(tmp_path: Path) -> DatasetManager:
    cache_path = tmp_path / "cache"
    artifact_path = tmp_path / "artifacts"
    records = [
        {"timestamp": 1, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
        {"timestamp": 2, "open": 100.5, "high": 101.5, "low": 99.5, "close": 101.0, "volume": 12.0},
        {"timestamp": 3, "open": 101.0, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 15.0},
        {"timestamp": 4, "open": 101.5, "high": 102.5, "low": 100.5, "close": 102.0, "volume": 18.0},
        {"timestamp": 5, "open": 102.0, "high": 103.0, "low": 101.0, "close": 102.5, "volume": 20.0},
    ]
    mgr = DatasetManager(
        cache_path=cache_path,
        artifact_base_path=artifact_path,
        default_symbol="BTC",
        default_interval="1m",
        sequence_length=5,
    )
    mgr.prepare_split(records, DatasetSplit.TRAIN)
    mgr.prepare_split(
        records,
        DatasetSplit.VALIDATION,
        output_mode=DatasetOutputMode.PATCH,
        patch_params={"patch_length": 3, "stride": 1, "feature_list": ("open", "close")},
    )
    lob_records = [
        {
            "bids": [(100.0 + idx, 1.0 + idx), (99.5 + idx, 0.5 + idx)],
            "asks": [(100.5 + idx, 1.1 + idx), (101.0 + idx, 0.6 + idx)],
        }
        for idx in range(5)
    ]
    mgr.prepare_split(
        records,
        DatasetSplit.TEST,
        output_mode=DatasetOutputMode.LOB,
        lob_records=lob_records,
        lob_depth=2,
        lob_time_steps=3,
    )
    return mgr


def test_cache_and_export_tabular_split(manager: DatasetManager, tmp_path: Path):
    cache_path = manager.cache_split(DatasetSplit.TRAIN)
    assert cache_path.exists()

    with cache_path.open("r", encoding="utf-8") as fh:
        data = fh.read()
    assert "return_rate" in data

    parquet_path = manager.cache_split(DatasetSplit.TRAIN, format="parquet")
    assert parquet_path.exists()
    table = pq.read_table(parquet_path)
    assert "return_rate" in table.column_names

    artifact = manager.to_artifact("job123", DatasetSplit.TRAIN)
    assert isinstance(artifact, DatasetArtifact)
    assert artifact.path.exists()
    assert artifact.path.suffix == ".json"


def test_patch_split_exports_npz(manager: DatasetManager, tmp_path: Path):
    export_dir = tmp_path / "exports"
    path = manager.export_split("job321", DatasetSplit.VALIDATION, "npz", export_dir)
    assert path.exists()
    loaded = np.load(path)
    try:
        assert "tensor" in loaded
        assert loaded["tensor"].shape[1] == 3
    finally:
        loaded.close()

    npz_cache = manager.cache_split(DatasetSplit.VALIDATION, format="npz")
    assert npz_cache.exists()


def test_lob_split_tensor_cache(manager: DatasetManager, tmp_path: Path):
    tensor = np.ones((2, 2, 4), dtype=np.float32)
    path = manager.cache_tensor_split("job999", DatasetSplit.TEST, tensor, kind="custom")
    assert path.exists()
    loaded = np.load(path)
    try:
        assert np.array_equal(loaded["tensor"], tensor)
    finally:
        loaded.close()

    artifact = manager.to_artifact("job777", DatasetSplit.TEST)
    assert artifact.path.suffix == ".npz"

    manager.cache_split(DatasetSplit.TRAIN)
    cached_splits = list(manager.iter_cached_splits())
    assert DatasetSplit.TRAIN in cached_splits
