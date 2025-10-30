"""Simplified N-HiTS implementation using numpy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class NHitsConfig:
    """Configuration for the simplified N-HiTS model."""

    encoder_length: int = 24
    prediction_length: int = 6
    hidden_size: int = 32
    num_blocks: int = 3
    batch_size: int = 8
    epochs: int = 5
    learning_rate: float = 1e-3
    seed: int = 0


class NHits:
    """Linear surrogate that aggregates multi-scale statistics."""

    def __init__(
        self,
        *,
        encoder_length: int,
        prediction_length: int,
        hidden_size: int,
        num_blocks: int,
    ) -> None:
        self.encoder_length = encoder_length
        self.prediction_length = prediction_length
        self.hidden_size = hidden_size
        self.num_blocks = max(1, num_blocks)
        self._weights: np.ndarray | None = None
        self._bias: np.ndarray | None = None

    def _build_features(self, inputs: np.ndarray) -> np.ndarray:
        features = [inputs]
        segment_length = max(1, self.encoder_length // self.num_blocks)
        for block_index in range(self.num_blocks):
            start = block_index * segment_length
            end = min(self.encoder_length, start + segment_length)
            segment = inputs[:, start:end]
            if segment.size == 0:
                continue
            features.append(np.mean(segment, axis=1, keepdims=True))
            features.append(segment[:, -1:] - segment[:, :1])
        max_degree = max(2, min(4, self.hidden_size // 8))
        for degree in range(2, max_degree + 1):
            features.append(np.power(inputs, degree))
        return np.concatenate(features, axis=1)

    def fit(self, inputs: np.ndarray, targets: np.ndarray, *, regularisation: float) -> None:
        features = self._build_features(inputs)
        design = np.concatenate([features, np.ones((features.shape[0], 1), dtype=np.float32)], axis=1)
        eye = np.eye(design.shape[1], dtype=np.float32) * regularisation
        eye[-1, -1] = 0.0
        gram = design.T @ design + eye
        rhs = design.T @ targets
        solution = np.linalg.solve(gram, rhs)
        self._weights = solution[:-1]
        self._bias = solution[-1]

    def predict(self, inputs: np.ndarray) -> np.ndarray:
        if self._weights is None or self._bias is None:  # pragma: no cover
            raise RuntimeError("Model must be fitted before calling predict")
        features = self._build_features(inputs)
        return features @ self._weights + self._bias


def _build_windows(
    series: Sequence[float], encoder_length: int, prediction_length: int
) -> tuple[np.ndarray, np.ndarray]:
    values = np.asarray(series, dtype=np.float32)
    total_length = encoder_length + prediction_length
    if values.size < total_length:
        raise ValueError("Series is too short for the requested windows")
    num_windows = values.size - total_length + 1
    inputs = np.empty((num_windows, encoder_length), dtype=np.float32)
    targets = np.empty((num_windows, prediction_length), dtype=np.float32)
    for index in range(num_windows):
        window = values[index : index + total_length]
        inputs[index] = window[:encoder_length]
        targets[index] = window[encoder_length:]
    return inputs, targets


def _compute_metrics(predictions: np.ndarray, targets: np.ndarray) -> dict[str, float]:
    errors = predictions - targets
    mse = float(np.mean(np.square(errors)))
    mae = float(np.mean(np.abs(errors)))
    return {"mse": mse, "mae": mae}


def _build_config(config_mapping: Mapping[str, object] | None) -> NHitsConfig:
    base = NHitsConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return NHitsConfig(**base)


def train_nhits_model(
    series: Sequence[float],
    config_mapping: Mapping[str, object] | None = None,
    *,
    model_name: str = "nhits",
) -> PredictionResult:
    """Train the simplified N-HiTS model and emit prediction results."""

    config = _build_config(config_mapping)
    inputs, targets = _build_windows(series, config.encoder_length, config.prediction_length)
    model = NHits(
        encoder_length=config.encoder_length,
        prediction_length=config.prediction_length,
        hidden_size=config.hidden_size,
        num_blocks=config.num_blocks,
    )
    regularisation = max(config.learning_rate, 1e-6)
    model.fit(inputs, targets, regularisation=regularisation)
    predictions = model.predict(inputs)
    metrics = _compute_metrics(predictions, targets)
    horizon_pred = model.predict(inputs[-1:])[0]
    confidence = 1.0 / (1.0 + metrics["mae"])
    return PredictionResult(
        model=model_name,
        predictions=horizon_pred.tolist(),
        probabilities=None,
        confidence=confidence,
        artifacts={
            "config": config.__dict__,
            "loss_curve": [metrics["mse"]],
            "metrics": metrics,
        },
    )
