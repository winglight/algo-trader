"""Unit tests for predictive model stages."""

from __future__ import annotations

import math
from pathlib import Path

import json
import pytest

from src.ai.training.stages.autoformer_stage import AutoformerStage
from src.ai.training.stages.deeplob_stage import DeepLOBStage
from src.ai.training.stages.nhits_stage import NHitsStage
from src.ai.training.stages.patchtst_stage import PatchTSTStage
from src.ai.training.stages.tft_stage import TFTStage
from src.ai.training.trainer import PredictionResult


class DummyCheckpointManager:
    def __init__(self) -> None:
        self.saved = []


@pytest.fixture
def payload() -> dict[str, object]:
    minutes = range(0, 120)
    series = [math.sin(minute / 10.0) + minute * 0.01 for minute in minutes]
    lob_series = [value * 1.5 for value in series]
    return {
        "data": {
            "common": series,
            "lob": lob_series,
        }
    }


def test_tft_stage(tmp_path: Path, payload: dict[str, object]) -> None:
    (tmp_path / "tft.yaml").write_text(
        """
encoder_length: 48
prediction_length: 12
batch_size: 16
epochs: 2
learning_rate: 0.005
seed: 7
dataset_key: common
""",
        encoding="utf-8",
    )
    stage = TFTStage(config_dir=tmp_path, artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("job-1", payload, DummyCheckpointManager(), {})
    assert isinstance(result, PredictionResult)
    assert result.model == "tft"
    assert len(result.predictions) == 12
    assert result.confidence is not None
    assert result.artifacts["metrics"]["mae"] >= 0.0
    metadata_path = tmp_path / "tft" / "job-1" / "metadata.json"
    assert metadata_path.exists()
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["num_predictions"] == 12


def test_deeplob_stage_uses_lob_dataset(tmp_path: Path, payload: dict[str, object]) -> None:
    stage = DeepLOBStage(config_dir=Path("config/models"), artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("lob-job", payload, DummyCheckpointManager(), {})
    assert len(result.predictions) == len(payload["data"]["lob"])  # type: ignore[index]
    assert result.predictions[0] == pytest.approx(payload["data"]["lob"][0] * 1.5)  # type: ignore[index]


def test_autoformer_stage_requires_dataset(tmp_path: Path) -> None:
    stage = AutoformerStage(config_dir=Path("config/models"), artifacts_dir=tmp_path)
    with pytest.raises(KeyError):
        stage.setup({"data": {}})


def test_patchtst_stage(tmp_path: Path, payload: dict[str, object]) -> None:
    (tmp_path / "patchtst.yaml").write_text(
        """
encoder_length: 64
prediction_length: 8
patch_length: 8
stride: 4
batch_size: 8
epochs: 2
learning_rate: 0.003
seed: 3
dataset_key: common
""",
        encoding="utf-8",
    )
    stage = PatchTSTStage(config_dir=tmp_path, artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("patch-job", payload, DummyCheckpointManager(), {})
    assert isinstance(result, PredictionResult)
    assert len(result.predictions) == 8
    assert result.artifacts["metrics"]["mse"] >= 0.0


def test_nhits_stage(tmp_path: Path, payload: dict[str, object]) -> None:
    (tmp_path / "nhits.yaml").write_text(
        """
encoder_length: 48
prediction_length: 6
hidden_size: 16
num_blocks: 2
batch_size: 12
epochs: 2
learning_rate: 0.002
seed: 5
dataset_key: common
""",
        encoding="utf-8",
    )
    stage = NHitsStage(config_dir=tmp_path, artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("nhits-job", payload, DummyCheckpointManager(), {})
    assert isinstance(result, PredictionResult)
    assert len(result.predictions) == 6
    assert result.artifacts["metrics"]["mae"] >= 0.0
