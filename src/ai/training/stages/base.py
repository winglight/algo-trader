"""Base utilities for predictive training stages."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

from src.ai.training.trainer import PredictionResult, PredictiveModelStage
from src.ai_model_ops.runtime.checkpoint import CheckpointManager


@dataclass
class StageContext:
    """Holds runtime state shared across stage execution."""

    config: Mapping[str, object]
    dataset: object


class ModelStageBase(PredictiveModelStage):
    """Provides a lightweight implementation for YAML-driven stages."""

    model_name: str

    def __init__(
        self,
        *,
        config_dir: Path | str = Path("config/models"),
        artifacts_dir: Path | str = Path("data/artifacts"),
    ) -> None:
        self._config_dir = Path(config_dir)
        self._artifacts_dir = Path(artifacts_dir)
        self._context: StageContext | None = None

    @property
    def name(self) -> str:
        return self.model_name

    # ------------------------------------------------------------------
    # Protocol hooks
    def setup(self, payload: Mapping[str, object]) -> None:
        config = self.load_config()
        dataset = self.prepare_datasets(payload, config)
        self._context = StageContext(config=config, dataset=dataset)

    def run(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        if self._context is None:  # pragma: no cover - defensive guard
            raise RuntimeError("Stage must be setup() before run()")
        result = self.train(job_id, self._context, artifacts)
        self.save_artifacts(job_id, result)
        return result

    # ------------------------------------------------------------------
    # Overridable helpers
    def load_config(self) -> Mapping[str, object]:
        path = self._config_dir / f"{self.model_name}.yaml"
        if not path.exists():
            raise FileNotFoundError(f"Model config not found: {path}")
        import yaml

        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, Mapping):
            raise TypeError("Model configuration must be a mapping")
        return data

    def prepare_datasets(
        self,
        payload: Mapping[str, object],
        config: Mapping[str, object],
    ) -> Sequence[float]:
        data_section = payload.get("data", {})
        if not isinstance(data_section, Mapping):
            raise TypeError("payload['data'] must be a mapping")
        dataset_key = None
        if isinstance(config, Mapping):
            dataset_key = config.get("dataset_key")
            if dataset_key is not None:
                dataset_key = str(dataset_key)

        model_data = None
        if dataset_key:
            model_data = data_section.get(dataset_key)
        if model_data is None:
            model_data = data_section.get(self.model_name)
        if model_data is None:
            model_data = data_section.get("common")
        if model_data is None:
            raise KeyError(f"No dataset available for model '{self.model_name}'")
        if not isinstance(model_data, Sequence):
            raise TypeError("Dataset values must be a sequence of floats")
        return [float(value) for value in model_data]

    def train(
        self,
        job_id: str,
        context: StageContext,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        multiplier = float(context.config.get("multiplier", 1.0))
        bias = float(context.config.get("bias", 0.0))
        predictions = [value * multiplier + bias for value in context.dataset]
        confidence = context.config.get("confidence")
        if confidence is not None:
            confidence = float(confidence)

        result = PredictionResult(
            model=self.model_name,
            predictions=predictions,
            probabilities=None,
            confidence=confidence,
            artifacts={"config": dict(context.config)},
        )
        artifacts[self.model_name] = result
        return result

    def save_artifacts(self, job_id: str, result: PredictionResult) -> None:
        target_dir = self._artifacts_dir / self.model_name / job_id
        target_dir.mkdir(parents=True, exist_ok=True)
        metadata_path = target_dir / "metadata.json"
        payload = {
            "model": result.model,
            "confidence": result.confidence,
            "num_predictions": len(result.predictions),
            "config": result.artifacts.get("config", {}),
        }
        metadata_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


__all__ = ["ModelStageBase", "StageContext"]
