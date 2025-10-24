"""Evaluation helpers for the news sentiment training pipeline."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .dataset import NewsDataset
from .model import SentimentModelWrapper
from .tokenizer import SimpleTokenizer


@dataclass(frozen=True)
class EvaluationReport:
    """Aggregated evaluation metrics for a trained model."""

    accuracy: float
    precision: float
    recall: float
    f1_score: float
    coverage: float

    def as_dict(self) -> dict[str, float]:
        return {
            "accuracy": self.accuracy,
            "precision": self.precision,
            "recall": self.recall,
            "f1_score": self.f1_score,
            "coverage": self.coverage,
        }


class SentimentEvaluator:
    """Compute validation metrics for trained sentiment models."""

    def evaluate(self, model: SentimentModelWrapper, tokenizer: SimpleTokenizer, dataset: NewsDataset) -> EvaluationReport:
        validation_vectors = tokenizer.transform(dataset.validation.texts)
        labels = np.asarray(dataset.validation.labels, dtype=np.float32)
        predictions = model.predict(validation_vectors).astype(np.float32)

        accuracy = float((predictions == labels).mean()) if len(labels) else 0.0
        true_positive = float(((predictions == 1) & (labels == 1)).sum())
        false_positive = float(((predictions == 1) & (labels == 0)).sum())
        false_negative = float(((predictions == 0) & (labels == 1)).sum())

        precision = true_positive / (true_positive + false_positive) if (true_positive + false_positive) else 0.0
        recall = true_positive / (true_positive + false_negative) if (true_positive + false_negative) else 0.0
        if precision + recall:
            f1_score = 2 * precision * recall / (precision + recall)
        else:
            f1_score = 0.0

        coverage = 1.0 if len(labels) else 0.0
        return EvaluationReport(
            accuracy=round(accuracy, 4),
            precision=round(precision, 4),
            recall=round(recall, 4),
            f1_score=round(f1_score, 4),
            coverage=round(coverage, 4),
        )


__all__ = ["EvaluationReport", "SentimentEvaluator"]
