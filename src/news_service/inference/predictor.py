"""Model loading and inference helpers for sentiment predictions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable, Sequence

from src.news_service.training.model import SentimentModelWrapper
from src.news_service.training.tokenizer import SimpleTokenizer
from .cache import SentimentSignal


@dataclass(frozen=True)
class PredictionItem:
    """Container describing a single inference request."""

    id: str
    text: str
    symbols: Sequence[str]
    published_at: datetime | None = None


@dataclass
class _LoadedModel:
    version: str
    model: SentimentModelWrapper
    tokenizer: SimpleTokenizer


class SentimentPredictor:
    """Load registered sentiment models and perform predictions."""

    def __init__(self, artefact_root: Path) -> None:
        self._artefact_root = Path(artefact_root)
        self._loaded: dict[str, _LoadedModel] = {}

    def predict(self, items: Iterable[PredictionItem], *, version: str) -> list[SentimentSignal]:
        requests = list(items)
        if not requests:
            return []

        loaded = self._load_version(version)
        texts = [item.text for item in requests]
        vectors = loaded.tokenizer.transform(texts)
        probabilities = loaded.model.predict_proba(vectors)

        now = datetime.now(UTC)
        signals: list[SentimentSignal] = []
        for item, probability in zip(requests, probabilities):
            rating = self._map_probability(probability)
            signal = SentimentSignal(
                id=item.id,
                text=item.text,
                probability=float(round(float(probability), 6)),
                rating=rating,
                symbols=list(item.symbols),
                model_version=version,
                created_at=now,
                published_at=item.published_at,
            )
            signals.append(signal)
        return signals

    def warm(self, version: str) -> None:
        """Ensure the requested model version is loaded."""

        self._load_version(version)

    def _load_version(self, version: str) -> _LoadedModel:
        cached = self._loaded.get(version)
        if cached is not None:
            return cached

        artefact_dir = self._artefact_root / version
        model_path = artefact_dir / "model.json"
        tokenizer_path = artefact_dir / "tokenizer.json"

        if model_path.exists() and tokenizer_path.exists():
            model_state = self._read_json(model_path)
            tokenizer_state = self._read_json(tokenizer_path)
            model = SentimentModelWrapper.from_state(model_state)
            tokenizer = SimpleTokenizer()
            tokenizer.load_state_dict(tokenizer_state)
        else:
            model = SentimentModelWrapper.create(1)
            tokenizer = SimpleTokenizer()
            tokenizer.load_state_dict({"vocabulary": {"__bias__": 0}, "lowercase": True})

        loaded = _LoadedModel(version=version, model=model, tokenizer=tokenizer)
        self._loaded[version] = loaded
        return loaded

    @staticmethod
    def _read_json(path: Path) -> dict[str, object]:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError(f"expected mapping in {path}")
        return payload

    @staticmethod
    def _map_probability(probability: float) -> int:
        thresholds = [0.2, 0.4, 0.6, 0.8]
        for index, threshold in enumerate(thresholds, start=1):
            if probability < threshold:
                return index
        return 5


__all__ = ["PredictionItem", "SentimentPredictor"]
