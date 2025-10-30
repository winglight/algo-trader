from __future__ import annotations

import json
from pathlib import Path

from src.ai.training.combination import CombinationEngine
from src.ai.training.stages.lightgbm_stage import LightGBMStage
from src.ai.training.trainer import Trainer
from src.ai_model_ops.runtime.checkpoint import CheckpointManager


class DummyCheckpointManager(CheckpointManager):  # type: ignore[misc]
    def __init__(self, base_path: Path) -> None:
        super().__init__(base_path)


def _build_trainer(tmp_path: Path) -> Trainer:
    combination_engine = CombinationEngine(config_dir=Path("config/ensembles"))
    artifacts_dir = tmp_path / "artifacts"
    predictive_factories = {
        "lightgbm": lambda: LightGBMStage(
            config_dir=Path("config/models"),
            artifacts_dir=artifacts_dir,
        )
    }
    return Trainer(
        predictive_stage_factories=predictive_factories,
        combination_engine=combination_engine,
        rl_artifacts_dir=artifacts_dir / "rl",
    )


def _build_payload(algorithm: str) -> dict[str, object]:
    dataset = {
        "features": [[1.0, 0.1], [1.1, 0.2], [1.2, 0.15], [0.8, 0.05]],
        "labels": [0.2, 0.22, 0.19, 0.18],
        "feature_names": ["trend", "vol"],
    }
    return {
        "models": ["lightgbm"],
        "data": {"lightgbm": dataset},
        "risk": {"metrics": {"max_drawdown": 0.05, "volatility": 0.1}},
        "rl": {"algorithm": algorithm, "episodes": 2},
    }


def test_trainer_runs_apex_stage(tmp_path: Path) -> None:
    trainer = _build_trainer(tmp_path)
    payload = _build_payload("apex")
    checkpoint = DummyCheckpointManager(tmp_path / "checkpoints")

    outputs = trainer.start_training("job-apex", payload, checkpoint)
    rl_output = outputs["rl"]

    assert rl_output["agent"] == "rllib_apex"
    assert rl_output["episodes"] == 2
    assert Path(rl_output["policy_path"]).exists()
    env_meta = rl_output["environment"]
    assert env_meta["risk_metrics"] == {"max_drawdown": 0.05, "volatility": 0.1}

    persisted = Path(rl_output["policy_path"]).read_text(encoding="utf-8")
    assert json.loads(persisted)["agent"] == "rllib_apex"


def test_trainer_runs_sac_stage(tmp_path: Path) -> None:
    trainer = _build_trainer(tmp_path)
    payload = _build_payload("sac")
    checkpoint = DummyCheckpointManager(tmp_path / "checkpoints")

    outputs = trainer.start_training("job-sac", payload, checkpoint)
    rl_output = outputs["rl"]

    assert rl_output["agent"] == "elegantrl_sac"
    assert Path(rl_output["policy_path"]).exists()
    assert rl_output["environment"]["num_predictions"] == len(trainer.prediction_cache["lightgbm"].predictions)
