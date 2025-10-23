"""Tokenizer implementation for sentiment training."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Mapping

import numpy as np


@dataclass(frozen=True)
class TokenizerState:
    """Serializable tokenizer state."""

    vocabulary: dict[str, int]
    lowercase: bool


class SimpleTokenizer:
    """A lightweight bag-of-words tokenizer for small sentiment datasets."""

    def __init__(self, *, lowercase: bool = True, max_features: int = 512, min_frequency: int = 1) -> None:
        if max_features <= 0:
            raise ValueError("max_features must be positive")
        if min_frequency <= 0:
            raise ValueError("min_frequency must be positive")
        self._lowercase = lowercase
        self._max_features = max_features
        self._min_frequency = min_frequency
        self._vocabulary: dict[str, int] = {}

    def _tokenise(self, text: str) -> list[str]:
        tokens = text.split()
        if self._lowercase:
            tokens = [token.lower() for token in tokens]
        return [token for token in tokens if token]

    def fit(self, texts: Iterable[str]) -> None:
        """Build a vocabulary from the provided texts."""

        counter: Counter[str] = Counter()
        for text in texts:
            counter.update(self._tokenise(text))

        filtered = [token for token, freq in counter.items() if freq >= self._min_frequency]
        filtered.sort(key=lambda token: (-counter[token], token))
        limited = filtered[: self._max_features]
        self._vocabulary = {token: index for index, token in enumerate(limited)}

    def transform(self, texts: Iterable[str]) -> np.ndarray:
        """Vectorise texts using the fitted vocabulary."""

        if not self._vocabulary:
            raise RuntimeError("tokenizer must be fitted before calling transform")

        vectors: list[np.ndarray] = []
        for text in texts:
            vector = np.zeros(len(self._vocabulary), dtype=np.float32)
            for token in self._tokenise(text):
                index = self._vocabulary.get(token)
                if index is not None:
                    vector[index] += 1.0
            vectors.append(vector)
        if not vectors:
            return np.zeros((0, len(self._vocabulary)), dtype=np.float32)
        return np.stack(vectors)

    def fit_transform(self, texts: Iterable[str]) -> np.ndarray:
        """Fit the tokenizer and return the transformed texts."""

        texts_list = list(texts)
        self.fit(texts_list)
        return self.transform(texts_list)

    def state_dict(self) -> TokenizerState:
        """Return a serialisable snapshot of the tokenizer."""

        return TokenizerState(vocabulary=dict(self._vocabulary), lowercase=self._lowercase)

    def load_state_dict(self, state: Mapping[str, object]) -> None:
        """Restore the tokenizer state from a mapping."""

        vocabulary = state.get("vocabulary")
        lowercase = state.get("lowercase", True)
        if not isinstance(vocabulary, Mapping):
            raise ValueError("tokenizer state missing vocabulary mapping")
        self._vocabulary = {str(token): int(index) for token, index in vocabulary.items()}
        self._lowercase = bool(lowercase)

    @property
    def vocabulary_size(self) -> int:
        return len(self._vocabulary)


__all__ = ["SimpleTokenizer", "TokenizerState"]
