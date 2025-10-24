"""Tests covering dataset artifact materialisation for AI Model Ops."""

from __future__ import annotations

import json
from pathlib import Path

from src.ai_model_ops.dependencies import AiModelOpsSettings, DataSettings
from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit


def test_dataset_manager_writes_artifacts(tmp_path: Path) -> None:
    settings = AiModelOpsSettings(
        namespace="ai_model_ops",
        progress_channel="progress",
        result_channel="result",
        artifact_base_path=str(tmp_path / "artifacts"),
        default_resource_template="standard",
        default_hyperparam_algorithm="bayesian",
        data=DataSettings(
            cache_path=str(tmp_path / "cache"),
            default_symbol="ETH-USDT",
            default_interval="1h",
            sequence_length=4,
        ),
    )

    manager = DatasetManager.from_settings(settings)

    raw_records = [
        {"timestamp": 1700000000, "open": 100, "high": 110, "low": 90, "close": 105, "volume": 50},
        {"timestamp": 1700003600, "open": 105, "high": 115, "low": 95, "close": 108, "volume": 60},
        {"timestamp": 1700007200, "open": 108, "high": 118, "low": 98, "close": 111, "volume": 70},
    ]

    features = manager.prepare_split(raw_records, DatasetSplit.TRAIN)
    artifact = manager.to_artifact("job-123", DatasetSplit.TRAIN)

    assert features[0]["symbol"] == "ETH-USDT"
    assert features[0]["news_sentiment"] == 0.0

    assert artifact.path.exists()
    assert artifact.split is DatasetSplit.TRAIN
    assert artifact.path.parent == Path(settings.artifact_base_path) / "job-123" / "datasets"

    with artifact.path.open("r", encoding="utf-8") as fh:
        stored = json.load(fh)

    assert stored[0]["symbol"] == "ETH-USDT"
    assert stored[0]["news_signal"] is None
    assert stored[-1]["return_rate"] != 0.0
