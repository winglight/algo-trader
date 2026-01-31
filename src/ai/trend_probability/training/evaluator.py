"""Evaluation helpers for the trend probability training workflow."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

from src.ai_model_ops.dependencies import RegistrySettings

from src.ai.trend_probability.registry import TrendModelRegistry


@dataclass(frozen=True)
class EvaluationReport:
    """Structured representation of evaluation metrics for persistence."""

    accuracy: float
    avg_probability: float
    volatility: float
    sharpe_like: float

    def to_mapping(self) -> Mapping[str, float]:
        return {
            "accuracy": float(round(self.accuracy, 6)),
            "avg_probability": float(round(self.avg_probability, 6)),
            "volatility": float(round(self.volatility, 6)),
            "sharpe_like": float(round(self.sharpe_like, 6)),
        }


class Evaluator:
    """Computes evaluation metrics and persists them via the model registry."""

    def __init__(self, registry: TrendModelRegistry, *, registry_settings: RegistrySettings) -> None:
        self._registry = registry
        self._settings = registry_settings

    def evaluate(
        self,
        probabilities: Sequence[float],
        validation_split: Sequence[Mapping[str, object]],
    ) -> EvaluationReport:
        if not probabilities:
            return EvaluationReport(accuracy=0.0, avg_probability=0.0, volatility=0.0, sharpe_like=0.0)

        returns = [float(row.get("return_rate", 0.0)) for row in validation_split[: len(probabilities)]]
        if not returns:
            returns = [0.0 for _ in probabilities]

        hits = 0
        for prob, realised in zip(probabilities, returns):
            if realised >= 0 and prob >= 0.5:
                hits += 1
            elif realised < 0 and prob < 0.5:
                hits += 1
        accuracy = hits / len(probabilities)

        avg_probability = statistics.fmean(probabilities)
        volatility = statistics.pstdev(returns) if len(returns) > 1 else 0.0
        sharpe_like = 0.0
        if volatility:
            sharpe_like = statistics.fmean(returns) / (volatility + 1e-6)

        return EvaluationReport(
            accuracy=accuracy,
            avg_probability=avg_probability,
            volatility=volatility,
            sharpe_like=sharpe_like,
        )

    def persist_report(
        self,
        job_id: str,
        report: EvaluationReport,
        *,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> str:
        version = self._registry.register_model(
            model_name=self._settings.model_name,
            job_id=job_id,
            metrics=report.to_mapping(),
            metadata=metadata,
        )

        return version
