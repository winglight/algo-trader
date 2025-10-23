"""Integration tests for the news sentiment training pipeline."""

from __future__ import annotations

from pathlib import Path

from src.news_service.training import (
    LabeledNewsRecord,
    NewsDatasetBuilder,
    SentimentEvaluator,
    SentimentModelRegistry,
    SentimentTrainer,
    SentimentTrainingConfig,
    SentimentTrainingPipeline,
    SimpleTokenizer,
)


def _sample_records() -> list[LabeledNewsRecord]:
    return [
        LabeledNewsRecord("Stocks rally as inflation eases", 1, "en"),
        LabeledNewsRecord("Analysts warn about slowing growth", 0, "en"),
        LabeledNewsRecord("Tech companies beat earnings expectations", 1, "en"),
        LabeledNewsRecord("Oil prices drop on oversupply concerns", 0, "en"),
        LabeledNewsRecord("Central bank signals supportive policy", 1, "en"),
        LabeledNewsRecord("Regulatory pressure increases on exchanges", 0, "en"),
        LabeledNewsRecord("Renewable sector sees new subsidies", 1, "en"),
        LabeledNewsRecord("Investors flee risk assets after sell-off", 0, "en"),
    ]


def test_training_pipeline_registers_model(tmp_path: Path) -> None:
    builder = NewsDatasetBuilder(validation_ratio=0.25, seed=123)
    trainer = SentimentTrainer(SimpleTokenizer(max_features=64), SentimentEvaluator())
    registry = SentimentModelRegistry(tmp_path)
    pipeline = SentimentTrainingPipeline(builder, trainer, registry)

    outcome = pipeline.run(_sample_records(), config=SentimentTrainingConfig(epochs=10, learning_rate=0.2, batch_size=4))

    assert outcome.result.metrics.accuracy >= 0.0
    assert outcome.result.metrics.coverage == 1.0
    artefact_dir = outcome.registered_model.path
    assert artefact_dir.exists()
    assert (artefact_dir / "model.json").exists()
    assert (artefact_dir / "tokenizer.json").exists()
    assert outcome.registered_model.version.startswith("news-")
    metadata = dict(outcome.registered_model.metadata)
    assert metadata["embedding_dimension"] >= 1
    assert metadata["score_min"] <= metadata["score_max"]
    assert "latency_ms" in metadata
