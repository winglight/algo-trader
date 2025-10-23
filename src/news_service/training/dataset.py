"""Dataset utilities for the news sentiment training pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from random import Random
from typing import Iterable, Sequence


@dataclass(frozen=True)
class LabeledNewsRecord:
    """A single labeled news item used for sentiment training."""

    text: str
    label: int
    language: str = "en"

    def normalized(self) -> "LabeledNewsRecord":
        """Return a normalised copy with trimmed text and lower-cased language."""

        return LabeledNewsRecord(text=self.text.strip(), label=int(self.label), language=self.language.lower())


@dataclass(frozen=True)
class DatasetSplit:
    """Container for a dataset split."""

    texts: list[str]
    labels: list[int]
    languages: list[str]

    def __len__(self) -> int:  # pragma: no cover - trivial
        return len(self.labels)


@dataclass(frozen=True)
class NewsDataset:
    """Training and validation dataset container."""

    train: DatasetSplit
    validation: DatasetSplit

    def label_distribution(self) -> dict[int, int]:
        """Return the combined label distribution across all splits."""

        counts: dict[int, int] = {}
        for label in (*self.train.labels, *self.validation.labels):
            counts[label] = counts.get(label, 0) + 1
        return counts


class NewsDatasetBuilder:
    """Construct deterministic train/validation splits for news records."""

    def __init__(self, validation_ratio: float = 0.2, seed: int = 42) -> None:
        if not 0 < validation_ratio < 1:
            raise ValueError("validation_ratio must be between 0 and 1")
        self._validation_ratio = float(validation_ratio)
        self._seed = seed

    def build(self, records: Sequence[LabeledNewsRecord]) -> NewsDataset:
        """Split the provided records into training and validation sets."""

        if not records:
            raise ValueError("at least one record is required to build a dataset")

        normalised = [record.normalized() for record in records]
        by_label: dict[int, list[LabeledNewsRecord]] = {}
        for record in normalised:
            by_label.setdefault(record.label, []).append(record)

        train_texts: list[str] = []
        train_labels: list[int] = []
        train_languages: list[str] = []
        val_texts: list[str] = []
        val_labels: list[int] = []
        val_languages: list[str] = []

        rng = Random(self._seed)
        for label, items in by_label.items():
            shuffled = items[:]
            rng.shuffle(shuffled)
            if len(shuffled) == 1:
                train_texts.append(shuffled[0].text)
                train_labels.append(shuffled[0].label)
                train_languages.append(shuffled[0].language)
                continue

            val_count = max(1, int(len(shuffled) * self._validation_ratio))
            if val_count >= len(shuffled):
                val_count = len(shuffled) - 1

            val_split = shuffled[:val_count]
            train_split = shuffled[val_count:]

            for record in train_split:
                train_texts.append(record.text)
                train_labels.append(record.label)
                train_languages.append(record.language)

            for record in val_split:
                val_texts.append(record.text)
                val_labels.append(record.label)
                val_languages.append(record.language)

        if not train_labels or not val_labels:
            raise ValueError("unable to create non-empty train/validation splits")

        return NewsDataset(
            train=DatasetSplit(texts=train_texts, labels=train_labels, languages=train_languages),
            validation=DatasetSplit(texts=val_texts, labels=val_labels, languages=val_languages),
        )

    @staticmethod
    def from_iterable(records: Iterable[LabeledNewsRecord], validation_ratio: float = 0.2, seed: int = 42) -> NewsDataset:
        """Convenience constructor building from an iterable."""

        builder = NewsDatasetBuilder(validation_ratio=validation_ratio, seed=seed)
        return builder.build(list(records))


__all__ = [
    "DatasetSplit",
    "LabeledNewsRecord",
    "NewsDataset",
    "NewsDatasetBuilder",
]
