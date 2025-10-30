"""Composable training orchestration with dynamically selected predictive stages."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Mapping,
    MutableMapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from src.ai.rl_agents.finrl_adapter import FinRLTradingEnv, JSONPolicyPersistence
from src.ai.rl_agents.rllib_apex import ApexTrainer
from src.ai.rl_agents.elegantrl_sac import ElegantRLSACTrainer
from src.ai_model_ops.runtime.training_runner import StageDefinition
from src.ai_model_ops.runtime.checkpoint import CheckpointManager

if False:  # pragma: no cover - for type checking without runtime dependency loops
    from src.ai.training.combination import CombinationEngine


@dataclass
class PredictionResult:
    """Represents the output of a predictive model stage."""

    model: str
    predictions: Sequence[float]
    probabilities: Optional[Sequence[float]] = None
    confidence: Optional[float] = None
    artifacts: Mapping[str, object] = field(default_factory=dict)

    def as_mapping(self) -> Mapping[str, object]:
        """Return a serialisable mapping representation."""

        payload: Dict[str, object] = {
            "model": self.model,
            "predictions": list(self.predictions),
        }
        if self.probabilities is not None:
            payload["probabilities"] = list(self.probabilities)
        if self.confidence is not None:
            payload["confidence"] = float(self.confidence)
        if self.artifacts:
            payload["artifacts"] = dict(self.artifacts)
        return payload


class PredictiveModelStage(Protocol):
    """Protocol implemented by predictive stage handlers."""

    name: str

    def setup(self, payload: Mapping[str, object]) -> None:
        """Prepare internal state prior to executing the stage."""

    def run(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
        artifacts: MutableMapping[str, object],
    ) -> PredictionResult:
        """Execute the predictive workflow and return a prediction result."""


@dataclass
class CombinationStageResult:
    """Metadata returned from the combination stage."""

    strategy: str
    predictions: Sequence[float]
    confidence: Optional[float]
    details: Mapping[str, object] = field(default_factory=dict)

    def as_mapping(self) -> Mapping[str, object]:
        payload: Dict[str, object] = {
            "strategy": self.strategy,
            "predictions": list(self.predictions),
        }
        if self.confidence is not None:
            payload["confidence"] = float(self.confidence)
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class Trainer:
    """Coordinates dataset, predictive, combination, RL and evaluation stages."""

    def __init__(
        self,
        *,
        predictive_stage_factories: Mapping[str, Callable[[], PredictiveModelStage]],
        combination_engine: "CombinationEngine",
        data_stage: Optional[Callable[[str, Mapping[str, object], CheckpointManager], Mapping[str, object]]] = None,
        rl_stage: Optional[Callable[[str, Mapping[str, object], CheckpointManager], Mapping[str, object]]] = None,
        evaluation_stage: Optional[Callable[[str, Mapping[str, object], CheckpointManager], Mapping[str, object]]] = None,
        rl_artifacts_dir: Path | str = Path("artifacts/rl"),
    ) -> None:
        self._predictive_stage_factories = dict(predictive_stage_factories)
        self._combination_engine = combination_engine
        self._data_stage = data_stage or self._default_data_stage
        self._rl_stage = rl_stage or self._default_rl_stage
        self._evaluation_stage = evaluation_stage or self._default_evaluation_stage
        self.prediction_cache: MutableMapping[str, PredictionResult] = {}
        self._artifacts: MutableMapping[str, object] = {}
        self._rl_artifacts_dir = Path(rl_artifacts_dir)

    # ------------------------------------------------------------------
    # Stage lifecycle helpers
    def start_training(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> MutableMapping[str, Mapping[str, object]]:
        """Execute all configured stages for the provided payload."""

        stage_outputs: MutableMapping[str, Mapping[str, object]] = {}
        self.prediction_cache.clear()
        self._artifacts.clear()

        for stage in self._build_stage_definitions(payload):
            result = stage.handler(job_id, payload, checkpoint_manager)
            stage_outputs[stage.name] = dict(result)
        return stage_outputs

    def _build_stage_definitions(self, payload: Mapping[str, object]) -> Sequence[StageDefinition]:
        """Build the ordered stage plan based on the requested models."""

        models_value = payload.get("models", ())
        if models_value is None:
            models: Tuple[str, ...] = tuple()
        elif isinstance(models_value, (list, tuple)):
            if not all(isinstance(model, str) for model in models_value):
                raise TypeError("payload.models must contain only strings")
            models = tuple(model.lower() for model in models_value)
        else:
            raise TypeError("payload.models must be a sequence of strings")

        stage_definitions = [StageDefinition(name="data", handler=self._data_stage)]
        for model_name in models:
            if model_name not in self._predictive_stage_factories:
                available = ", ".join(sorted(self._predictive_stage_factories))
                raise KeyError(f"Unknown predictive model '{model_name}'. Available: {available}")
            stage_definitions.append(
                StageDefinition(
                    name=model_name,
                    handler=self._build_predictive_handler(model_name),
                )
            )

        stage_definitions.append(
            StageDefinition(name="combination", handler=self.run_combination_stage)
        )
        stage_definitions.append(StageDefinition(name="rl", handler=self._rl_stage))
        stage_definitions.append(
            StageDefinition(name="evaluation", handler=self._evaluation_stage)
        )
        return tuple(stage_definitions)

    def _build_predictive_handler(
        self, model_name: str
    ) -> Callable[[str, Mapping[str, object], CheckpointManager], Mapping[str, object]]:
        """Create a stage handler that executes a predictive model stage."""

        def handler(
            job_id: str,
            payload: Mapping[str, object],
            checkpoint_manager: CheckpointManager,
        ) -> Mapping[str, object]:
            stage = self._predictive_stage_factories[model_name]()
            stage.setup(payload)
            result = stage.run(job_id, payload, checkpoint_manager, self._artifacts)
            self.prediction_cache[model_name] = result
            return result.as_mapping()

        return handler

    # ------------------------------------------------------------------
    # Built-in stage handlers
    def _default_data_stage(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        dataset = payload.get("data")
        if dataset is None:
            raise KeyError("payload must include a 'data' section for training")
        self._artifacts["dataset"] = dataset
        return {"rows": len(dataset) if hasattr(dataset, "__len__") else None}

    def run_combination_stage(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        ensemble_payload = payload.get("ensemble") or {}
        if not self.prediction_cache:
            self._artifacts["combination"] = None
            return {"strategy": "skip", "reason": "no_models"}

        config_name = ensemble_payload.get("config") or ensemble_payload.get("name")
        if not config_name:
            config_name = ensemble_payload.get("path")
        if not config_name:
            weights = {
                name: 1.0 / len(self.prediction_cache)
                for name in self.prediction_cache
            }
            config = {
                "strategy": "weighted_sum",
                "weights": weights,
            }
        else:
            config = self._combination_engine.load_config(config_name)

        combination = self._combination_engine.combine(self.prediction_cache, config)
        self._artifacts["combination"] = combination
        return combination.as_mapping()

    def _default_rl_stage(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        combination = self._artifacts.get("combination")
        if not isinstance(combination, CombinationStageResult):
            return {"status": "skipped", "reason": "missing_combination"}

        rl_config = payload.get("rl") or {}
        if not isinstance(rl_config, Mapping):
            rl_config = {}
        algorithm = str(rl_config.get("algorithm", "apex")).lower()
        default_episodes = max(1, len(combination.predictions))
        try:
            episodes = int(rl_config.get("episodes", default_episodes))
        except (TypeError, ValueError):
            episodes = default_episodes
        try:
            initial_balance = float(rl_config.get("initial_balance", 1.0))
        except (TypeError, ValueError):
            initial_balance = 1.0

        risk_metrics = self._extract_risk_metrics(payload)
        environment = FinRLTradingEnv(
            combination.predictions,
            risk_metrics,
            confidence=combination.confidence,
            initial_balance=initial_balance,
        )
        persistence = JSONPolicyPersistence(self._rl_artifacts_dir)

        if algorithm in {"apex", "rllib_apex"}:
            trainer = ApexTrainer(persistence=persistence)
            rl_result = trainer.train(job_id, environment, episodes=episodes)
        elif algorithm in {"sac", "elegantrl_sac"}:
            trainer = ElegantRLSACTrainer(persistence=persistence)
            rl_result = trainer.train(job_id, environment, episodes=episodes)
        else:
            raise ValueError(f"Unsupported RL algorithm '{algorithm}'")

        result_payload = dict(rl_result)
        result_payload["environment"] = environment.describe()
        self._artifacts["rl"] = result_payload
        return result_payload

    @staticmethod
    def _extract_risk_metrics(payload: Mapping[str, object]) -> Mapping[str, float]:
        risk_section = payload.get("risk") or payload.get("risk_metrics") or {}
        if isinstance(risk_section, Mapping):
            metrics_candidate = risk_section.get("metrics")  # type: ignore[assignment]
            if isinstance(metrics_candidate, Mapping):
                risk_section = metrics_candidate
        if not isinstance(risk_section, Mapping):
            return {}

        metrics: Dict[str, float] = {}
        for key, value in risk_section.items():
            try:
                metrics[str(key)] = float(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        return metrics

    def _default_evaluation_stage(
        self,
        job_id: str,
        payload: Mapping[str, object],
        checkpoint_manager: CheckpointManager,
    ) -> Mapping[str, object]:
        combination = self._artifacts.get("combination")
        return {
            "status": "skipped",
            "received_combination": bool(combination),
        }


__all__ = [
    "CombinationStageResult",
    "PredictiveModelStage",
    "PredictionResult",
    "Trainer",
]
