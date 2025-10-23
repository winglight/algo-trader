"""Training orchestration for the news sentiment service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence, TYPE_CHECKING
from uuid import uuid4

import numpy as np

from .dataset import LabeledNewsRecord, NewsDataset, NewsDatasetBuilder
from .evaluator import EvaluationReport, SentimentEvaluator
from .model import SentimentModelWrapper
from .tokenizer import SimpleTokenizer

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .registry import RegisteredModel, SentimentModelRegistry


@dataclass(frozen=True)
class SentimentTrainingConfig:
    """Configuration for the sentiment trainer."""

    epochs: int = 20
    learning_rate: float = 0.1
    batch_size: int = 16


@dataclass(frozen=True)
class SentimentTrainingResult:
    """Outcome of a training run prior to registration."""

    model: SentimentModelWrapper
    tokenizer: SimpleTokenizer
    metrics: EvaluationReport

    def state_dict(self) -> dict[str, object]:
        return {
            "model": self.model.state_dict(),
            "tokenizer": self.tokenizer.state_dict().__dict__,
            "metrics": self.metrics.as_dict(),
        }


@dataclass(frozen=True)
class SentimentTrainingOutcome:
    """Final output of the training pipeline including registry metadata."""

    dataset: NewsDataset
    result: SentimentTrainingResult
    registered_model: "RegisteredModel"


class SentimentTrainer:
    """A minimal trainer implementing batch gradient descent for sentiment."""

    def __init__(self, tokenizer: SimpleTokenizer, evaluator: SentimentEvaluator) -> None:
        self._tokenizer = tokenizer
        self._evaluator = evaluator

    def train(self, dataset: NewsDataset, config: SentimentTrainingConfig | None = None) -> SentimentTrainingResult:
        training_config = config or SentimentTrainingConfig()
        features = self._tokenizer.fit_transform(dataset.train.texts)
        labels = np.asarray(dataset.train.labels, dtype=np.float32)

        model = SentimentModelWrapper.create(features.shape[1])
        batch_size = max(1, training_config.batch_size)
        for _ in range(max(1, training_config.epochs)):
            for start in range(0, len(labels), batch_size):
                end = start + batch_size
                batch_features = features[start:end]
                batch_labels = labels[start:end]
                model.update(batch_features, batch_labels, learning_rate=training_config.learning_rate)

        metrics = self._evaluator.evaluate(model, self._tokenizer, dataset)
        return SentimentTrainingResult(model=model, tokenizer=self._tokenizer, metrics=metrics)


class SentimentTrainingPipeline:
    """High-level orchestration that builds datasets, trains and registers models."""

    def __init__(
        self,
        dataset_builder: NewsDatasetBuilder,
        trainer: SentimentTrainer,
        registry: "SentimentModelRegistry",
    ) -> None:
        self._dataset_builder = dataset_builder
        self._trainer = trainer
        self._registry = registry

    def run(
        self,
        records: Sequence[LabeledNewsRecord],
        config: SentimentTrainingConfig | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> SentimentTrainingOutcome:
        dataset = self._dataset_builder.build(list(records))
        result = self._trainer.train(dataset, config=config)
        version = metadata.get("version") if metadata else None
        if not version:
            version = f"news-{uuid4().hex[:8]}"
        registration_metadata: dict[str, object] = dict(metadata or {})
        all_labels = (*dataset.train.labels, *dataset.validation.labels)
        score_min = float(min(all_labels)) if all_labels else 0.0
        score_max = float(max(all_labels)) if all_labels else 0.0
        registration_metadata.setdefault("embedding_dimension", result.tokenizer.vocabulary_size)
        registration_metadata.setdefault("score_min", score_min)
        registration_metadata.setdefault("score_max", score_max)
        if "latency_ms" not in registration_metadata:
            registration_metadata["latency_ms"] = 250
        registered = self._registry.register(
            version,
            result,
            additional_metadata=registration_metadata,
        )
        return SentimentTrainingOutcome(dataset=dataset, result=result, registered_model=registered)


__all__ = [
    "SentimentTrainer",
    "SentimentTrainingConfig",
    "SentimentTrainingOutcome",
    "SentimentTrainingPipeline",
]
