"""Command line interface for training the news sentiment model."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Iterable, List, Mapping

import httpx

from src.news_service.training.dataset import LabeledNewsRecord, NewsDatasetBuilder
from src.news_service.training.evaluator import SentimentEvaluator
from src.news_service.training.registry import SentimentModelRegistry
from src.news_service.training.tokenizer import SimpleTokenizer
from src.news_service.training.trainer import (
    SentimentTrainer,
    SentimentTrainingConfig,
    SentimentTrainingPipeline,
)


def _load_records(path: Path) -> List[LabeledNewsRecord]:
    raw_content = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw_content)
    except json.JSONDecodeError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"Failed to parse {path}: {exc}")

    records: List[LabeledNewsRecord] = []
    if isinstance(payload, list):
        iterator: Iterable[Mapping[str, object]] = payload
    else:
        raise SystemExit("Input dataset must be a JSON array of records")

    for item in iterator:
        text = str(item.get("text", ""))
        label = int(item.get("label", 0))
        language = str(item.get("language", "en"))
        records.append(LabeledNewsRecord(text=text, label=label, language=language))

    if not records:
        raise SystemExit("At least one record is required to run training")
    return records


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Train the news sentiment model")
    parser.add_argument("--input", required=True, help="Path to a JSON file containing labelled news records")
    parser.add_argument("--output-dir", required=True, help="Directory where the trained artefacts should be written")
    parser.add_argument("--epochs", type=int, default=20, help="Number of training epochs")
    parser.add_argument("--learning-rate", type=float, default=0.1, help="Learning rate for optimisation")
    parser.add_argument("--batch-size", type=int, default=16, help="Batch size used during training")
    parser.add_argument("--standalone", action="store_true", help="Run training locally without registration callbacks")
    parser.add_argument("--submit-to-ai-model-ops", action="store_true", help="Submit the trained model to AI Model Ops")
    parser.add_argument(
        "--ai-model-ops-url",
        default="http://localhost:8000/ai-model-ops",
        help="Base URL for the AI Model Ops service",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    input_path = Path(args.input)
    output_dir = Path(args.output_dir)

    records = _load_records(input_path)

    dataset_builder = NewsDatasetBuilder()
    tokenizer = SimpleTokenizer()
    trainer = SentimentTrainer(tokenizer, SentimentEvaluator())
    registry = SentimentModelRegistry(output_dir)
    pipeline = SentimentTrainingPipeline(dataset_builder, trainer, registry)

    config = SentimentTrainingConfig(epochs=args.epochs, learning_rate=args.learning_rate, batch_size=args.batch_size)
    outcome = pipeline.run(records, config=config, metadata={"mode": "standalone" if args.standalone else "pipeline"})

    artefact_path = outcome.registered_model.path
    print(f"Registered news sentiment model {outcome.registered_model.version} at {artefact_path}")

    if args.submit_to_ai_model_ops:
        payload = {
            "version": outcome.registered_model.version,
            "metrics": outcome.registered_model.metrics.as_dict(),
            "artifact_path": str(artefact_path),
            "metadata": dict(outcome.registered_model.metadata),
        }
        endpoint = args.ai_model_ops_url.rstrip("/") + "/news-models/register"
        response = httpx.post(endpoint, json=payload, timeout=10.0)
        response.raise_for_status()
        print(f"Submitted model to AI Model Ops at {endpoint}")

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
