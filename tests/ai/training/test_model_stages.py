"""Unit tests for predictive model stages."""

from __future__ import annotations

from pathlib import Path

import json
import pytest

from src.ai.training.stages.autoformer_stage import AutoformerStage
from src.ai.training.stages.deeplob_stage import DeepLOBStage
from src.ai.training.stages.tft_stage import TFTStage
from src.ai.training.trainer import PredictionResult


class DummyCheckpointManager:
    def __init__(self) -> None:
        self.saved = []


@pytest.fixture
def payload() -> dict[str, object]:
    return {
        "data": {
            "common": [1.0, 2.0, 3.0],
            "lob": [2.0, 4.0, 6.0],
        }
    }


def test_tft_stage(tmp_path: Path, payload: dict[str, object]) -> None:
    stage = TFTStage(config_dir=Path("config/models"), artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("job-1", payload, DummyCheckpointManager(), {})
    assert isinstance(result, PredictionResult)
    assert result.model == "tft"
    assert result.predictions == pytest.approx([1.2 + 0.1, 2.4 + 0.1, 3.6 + 0.1])
    metadata_path = tmp_path / "tft" / "job-1" / "metadata.json"
    assert metadata_path.exists()
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["num_predictions"] == 3


def test_deeplob_stage_uses_lob_dataset(tmp_path: Path, payload: dict[str, object]) -> None:
    stage = DeepLOBStage(config_dir=Path("config/models"), artifacts_dir=tmp_path)
    stage.setup(payload)
    result = stage.run("lob-job", payload, DummyCheckpointManager(), {})
    assert result.predictions == pytest.approx([3.0, 6.0, 9.0])


def test_autoformer_stage_requires_dataset(tmp_path: Path) -> None:
    stage = AutoformerStage(config_dir=Path("config/models"), artifacts_dir=tmp_path)
    with pytest.raises(KeyError):
        stage.setup({"data": {}})
