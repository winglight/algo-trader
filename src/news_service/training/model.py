"""Simple sentiment model wrapper used for tests and lightweight training."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np


@dataclass
class SentimentModelWrapper:
    """A tiny logistic regression style model with numpy weights."""

    weights: np.ndarray
    bias: float = 0.0

    @classmethod
    def create(cls, num_features: int) -> "SentimentModelWrapper":
        if num_features <= 0:
            raise ValueError("num_features must be positive")
        return cls(weights=np.zeros(num_features, dtype=np.float32), bias=0.0)

    def predict_proba(self, features: np.ndarray) -> np.ndarray:
        logits = features @ self.weights + self.bias
        return 1.0 / (1.0 + np.exp(-logits))

    def predict(self, features: np.ndarray) -> np.ndarray:
        probabilities = self.predict_proba(features)
        return (probabilities >= 0.5).astype(np.int64)

    def update(self, features: np.ndarray, labels: np.ndarray, *, learning_rate: float) -> None:
        if features.size == 0:
            return
        predictions = self.predict_proba(features)
        errors = predictions - labels
        gradient_w = (features.T @ errors) / features.shape[0]
        gradient_b = float(errors.mean())
        self.weights -= learning_rate * gradient_w
        self.bias -= learning_rate * gradient_b

    def state_dict(self) -> dict[str, object]:
        return {"weights": self.weights.tolist(), "bias": float(self.bias)}

    @staticmethod
    def from_state(state: dict[str, object]) -> "SentimentModelWrapper":
        weights = np.asarray(state.get("weights", []), dtype=np.float32)
        bias = float(state.get("bias", 0.0))
        return SentimentModelWrapper(weights=weights, bias=bias)

    def predict_labels(self, features: Iterable[np.ndarray]) -> list[int]:
        return [int(label) for label in self.predict(np.stack(list(features)))]


__all__ = ["SentimentModelWrapper"]
