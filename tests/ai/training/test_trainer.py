"""Tests for the dynamic trainer orchestration."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

import pytest

from src.ai.training.combination import CombinationEngine
from src.ai.training.stages.lightgbm_stage import LightGBMStage
from src.ai.training.stages.tft_stage import TFTStage
from src.ai.training.trainer import Trainer
from src.ai_model_ops.runtime.checkpoint import CheckpointManager


class DummyCheckpointManager(CheckpointManager):  # type: ignore[misc]
    def __init__(self) -> None:
        pass

    def reset(self, job_id: str) -> None:  # pragma: no cover - interface requirement
        return None

    def get_completed_stages(self, job_id: str):  # pragma: no cover
        return []

    def get_stage_metadata(self, job_id: str, stage: str):  # pragma: no cover
        return {}

    def mark_stage_complete(self, job_id: str, stage: str, metadata: Mapping[str, object]) -> None:  # pragma: no cover
        return None


@pytest.fixture
def trainer(tmp_path: Path) -> Trainer:
    combination_engine = CombinationEngine(config_dir=Path("config/ensembles"))
    predictive_factories = {
        "tft": lambda: TFTStage(config_dir=Path("config/models"), artifacts_dir=tmp_path),
        "lightgbm": lambda: LightGBMStage(config_dir=Path("config/models"), artifacts_dir=tmp_path),
    }
    return Trainer(predictive_stage_factories=predictive_factories, combination_engine=combination_engine)


def test_build_stage_definitions_validates_models(trainer: Trainer) -> None:
    stages = trainer._build_stage_definitions({"models": ["tft", "lightgbm"]})
    assert [stage.name for stage in stages] == ["data", "tft", "lightgbm", "combination", "rl", "evaluation"]


def test_build_stage_definitions_rejects_unknown_model(trainer: Trainer) -> None:
    with pytest.raises(KeyError):
        trainer._build_stage_definitions({"models": ["unknown"]})


def test_trainer_start_training_runs_all_stages(trainer: Trainer, tmp_path: Path) -> None:
    payload = {
        "models": ["tft", "lightgbm"],
        "data": {
            "common": [1.0, 2.0, 3.0],
        },
        "ensemble": {"config": "weighted_example.yaml"},
    }
    outputs = trainer.start_training("job-42", payload, DummyCheckpointManager())

    assert set(outputs) == {"data", "tft", "lightgbm", "combination", "rl", "evaluation"}
    assert trainer.prediction_cache["tft"].model == "tft"
    assert trainer.prediction_cache["lightgbm"].model == "lightgbm"
    assert outputs["combination"]["strategy"] == "weighted_sum"
    assert outputs["evaluation"]["received_combination"] is True
