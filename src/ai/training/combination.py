"""Ensemble combination strategies for predictive model outputs."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

import yaml

from .trainer import CombinationStageResult, PredictionResult


@dataclass
class CombinationConfig:
    """Configuration describing how to combine model predictions."""

    strategy: str
    weights: Mapping[str, float]
    metadata: Mapping[str, object]


class CombinationEngine:
    """Parses ensemble definitions and executes combination strategies."""

    def __init__(self, config_dir: Path | str = Path("config/ensembles")) -> None:
        self._config_dir = Path(config_dir)

    # ------------------------------------------------------------------
    # Configuration helpers
    def load_config(self, name_or_path: str | Mapping[str, object]) -> Mapping[str, object]:
        """Load a configuration mapping from a name, path or direct mapping."""

        if isinstance(name_or_path, Mapping):
            return dict(name_or_path)

        path = Path(name_or_path)
        if not path.is_absolute():
            path = self._config_dir / path
        if not path.exists():  # pragma: no cover - defensive guard
            raise FileNotFoundError(f"Ensemble config not found: {path}")
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, Mapping):
            raise TypeError("Ensemble configuration must be a mapping")
        return dict(data)

    # ------------------------------------------------------------------
    # Combination strategies
    def combine(
        self,
        prediction_cache: Mapping[str, PredictionResult],
        config_or_name: Mapping[str, object] | str,
    ) -> CombinationStageResult:
        if not prediction_cache:
            raise ValueError("prediction_cache cannot be empty")

        config = self.load_config(config_or_name)
        strategy = str(config.get("strategy", "weighted_sum")).lower()

        if strategy == "weighted_sum":
            return self._combine_weighted_sum(prediction_cache, config)
        if strategy == "stacking_regression":
            return self._combine_stacking(prediction_cache, config)
        if strategy == "majority_vote":
            return self._combine_majority_vote(prediction_cache, config)
        raise ValueError(f"Unsupported combination strategy: {strategy}")

    def _combine_weighted_sum(
        self,
        prediction_cache: Mapping[str, PredictionResult],
        config: Mapping[str, object],
    ) -> CombinationStageResult:
        weights = {
            key.lower(): float(value)
            for key, value in (config.get("weights") or {}).items()
        }
        if not weights:
            equal_weight = 1.0 / len(prediction_cache)
            weights = {name: equal_weight for name in prediction_cache}

        total_weight = sum(weights.get(name, 0.0) for name in prediction_cache)
        if total_weight == 0:
            raise ValueError("At least one model must have a positive weight")

        length = self._resolve_length(prediction_cache.values())
        predictions = []
        for index in range(length):
            value = 0.0
            for name, result in prediction_cache.items():
                weight = weights.get(name, 0.0)
                result_values = list(result.predictions)
                value += weight * float(result_values[index])
            predictions.append(value / total_weight)

        confidences = [result.confidence for result in prediction_cache.values() if result.confidence is not None]
        combined_confidence = None
        if confidences:
            combined_confidence = sum(confidences) / len(confidences)

        return CombinationStageResult(
            strategy="weighted_sum",
            predictions=predictions,
            confidence=combined_confidence,
            details={"weights": weights, "total_weight": total_weight},
        )

    def _combine_stacking(
        self,
        prediction_cache: Mapping[str, PredictionResult],
        config: Mapping[str, object],
    ) -> CombinationStageResult:
        stacker = config.get("stacker") or {}
        intercept = float(stacker.get("intercept", 0.0))
        coefficients = {
            name.lower(): float(value)
            for name, value in (stacker.get("coefficients") or {}).items()
        }
        length = self._resolve_length(prediction_cache.values())

        predictions = []
        for index in range(length):
            value = intercept
            for name, result in prediction_cache.items():
                coef = coefficients.get(name, 0.0)
                value += coef * float(list(result.predictions)[index])
            predictions.append(value)

        confidence = stacker.get("confidence")
        if confidence is not None:
            confidence = float(confidence)

        return CombinationStageResult(
            strategy="stacking_regression",
            predictions=predictions,
            confidence=confidence,
            details={"intercept": intercept, "coefficients": coefficients},
        )

    def _combine_majority_vote(
        self,
        prediction_cache: Mapping[str, PredictionResult],
        config: Mapping[str, object],
    ) -> CombinationStageResult:
        length = self._resolve_length(prediction_cache.values())
        threshold = float(config.get("threshold", 0.5))
        predictions = []
        confidences = []
        for index in range(length):
            votes = []
            for result in prediction_cache.values():
                value = float(list(result.predictions)[index])
                votes.append(1 if value >= threshold else 0)
            majority = 1 if sum(votes) >= (len(votes) / 2) else 0
            predictions.append(float(majority))
            confidences.append(sum(votes) / len(votes))

        confidence = statistics.mean(confidences) if confidences else None
        return CombinationStageResult(
            strategy="majority_vote",
            predictions=predictions,
            confidence=confidence,
            details={"threshold": threshold},
        )

    @staticmethod
    def _resolve_length(results: Iterable[PredictionResult]) -> int:
        length = {len(list(result.predictions)) for result in results}
        if len(length) != 1:
            raise ValueError("All prediction sequences must share the same length")
        return length.pop()


__all__ = ["CombinationConfig", "CombinationEngine"]
