"""Simplified PatchTST utilities implemented with numpy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class PatchTSTConfig:
    """Configuration for the PatchTST test implementation."""

    patch_length: int = 8
    stride: int = 4
    d_model: int = 32  # kept for compatibility with real implementations
    num_heads: int = 4
    dropout: float = 0.1
    encoder_length: int = 32
    prediction_length: int = 8
    batch_size: int = 8
    epochs: int = 5
    learning_rate: float = 1e-3
    seed: int = 0


class PatchTST:
    """Linear surrogate that operates on flattened patch embeddings."""

    def __init__(
        self,
        *,
        patch_length: int,
        stride: int,
        encoder_length: int,
        prediction_length: int,
    ) -> None:
        self.patch_length = patch_length
        self.stride = stride
        self.encoder_length = encoder_length
        self.prediction_length = prediction_length
        self._weights: np.ndarray | None = None
        self._bias: np.ndarray | None = None

    def _extract_patches(self, inputs: np.ndarray) -> np.ndarray:
        num_samples, _ = inputs.shape
        patches_per_sample = 1 + (self.encoder_length - self.patch_length) // self.stride
        features = np.empty((num_samples, patches_per_sample * self.patch_length), dtype=np.float32)
        for index, window in enumerate(inputs):
            patch_values: list[float] = []
            for start in range(0, self.encoder_length - self.patch_length + 1, self.stride):
                patch = window[start : start + self.patch_length]
                patch_values.extend(patch.tolist())
            features[index] = np.asarray(patch_values, dtype=np.float32)
        return features

    def fit(self, inputs: np.ndarray, targets: np.ndarray, *, regularisation: float) -> None:
        features = self._extract_patches(inputs)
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
        features = self._extract_patches(inputs)
        return features @ self._weights + self._bias


def _build_windows(
    series: Sequence[float], encoder_length: int, prediction_length: int
) -> tuple[np.ndarray, np.ndarray]:
    values = np.asarray(series, dtype=np.float32)
    total_length = encoder_length + prediction_length
    if values.size < total_length:
        raise ValueError("Series is too short for the requested horizons")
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


def _build_config(config_mapping: Mapping[str, object] | None) -> PatchTSTConfig:
    base = PatchTSTConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return PatchTSTConfig(**base)


def train_patchtst_model(
    series: Sequence[float],
    config_mapping: Mapping[str, object] | None = None,
    *,
    model_name: str = "patchtst",
) -> PredictionResult:
    """Train PatchTST on the provided series and emit a prediction result."""

    config = _build_config(config_mapping)
    inputs, targets = _build_windows(series, config.encoder_length, config.prediction_length)
    model = PatchTST(
        patch_length=config.patch_length,
        stride=config.stride,
        encoder_length=config.encoder_length,
        prediction_length=config.prediction_length,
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
