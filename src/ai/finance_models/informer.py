"""Simplified Informer forecaster for minute-level multi-asset matrices."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class InformerConfig:
    """Configuration for the surrogate Informer implementation."""

    lookback: int = 30
    forecast_horizon: int = 10
    regularisation: float = 1e-3
    seed: int = 0


def _build_config(config_mapping: Mapping[str, object] | None) -> InformerConfig:
    base = InformerConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return InformerConfig(**base)


def _build_windows(
    series_matrix: Sequence[Sequence[float]],
    targets: Sequence[float],
    lookback: int,
    forecast_horizon: int,
) -> tuple[np.ndarray, np.ndarray]:
    series = np.asarray(series_matrix, dtype=np.float32)
    if series.ndim != 2:
        raise ValueError("series_matrix must be a 2D array [time, features]")
    target_array = np.asarray(targets, dtype=np.float32).reshape(-1)
    if series.shape[0] != target_array.shape[0]:
        raise ValueError("targets must align with the number of time steps in series_matrix")
    total = lookback + forecast_horizon
    if series.shape[0] < total:
        raise ValueError("series_matrix does not contain enough rows for the requested windows")
    num_windows = series.shape[0] - total + 1
    feature_dim = series.shape[1] * lookback
    features = np.empty((num_windows, feature_dim), dtype=np.float32)
    horizon = np.empty((num_windows, forecast_horizon), dtype=np.float32)
    for index in range(num_windows):
        window = series[index : index + lookback]
        features[index] = window.reshape(-1)
        horizon[index] = target_array[index + lookback : index + lookback + forecast_horizon]
    return features, horizon


def _derive_attention(weight_slice: np.ndarray, num_assets: int, lookback: int) -> list[float]:
    reshaped = weight_slice.reshape(lookback, num_assets, -1)
    attention_scores = np.mean(np.abs(reshaped), axis=(1, 2))
    normalised = attention_scores / float(np.sum(attention_scores) or 1.0)
    return normalised.tolist()


def train_informer_model(
    series_matrix: Sequence[Sequence[float]],
    targets: Sequence[float],
    *,
    known_covariates: Sequence[Sequence[float]] | None = None,
    config_mapping: Mapping[str, object] | None = None,
    model_name: str = "informer",
) -> PredictionResult:
    """Train the surrogate Informer forecaster and produce evaluation metrics."""

    config = _build_config(config_mapping)
    series_array = np.asarray(series_matrix, dtype=np.float32)
    num_assets = series_array.shape[1] if series_array.ndim == 2 else 1
    features, horizon_targets = _build_windows(
        series_matrix,
        targets,
        config.lookback,
        config.forecast_horizon,
    )
    if known_covariates is not None:
        covariate_array = np.asarray(known_covariates, dtype=np.float32)
        if covariate_array.shape[0] != features.shape[0]:
            raise ValueError("known_covariates must have the same number of samples as generated windows")
        features = np.concatenate([features, covariate_array], axis=1)

    design = np.concatenate([features, np.ones((features.shape[0], 1), dtype=np.float32)], axis=1)
    eye = np.eye(design.shape[1], dtype=np.float32) * float(config.regularisation)
    eye[-1, -1] = 0.0
    rhs = design.T @ horizon_targets
    weights = np.linalg.solve(design.T @ design + eye, rhs)
    predictions = design @ weights

    errors = predictions - horizon_targets
    mse = float(np.mean(np.square(errors)))
    mae = float(np.mean(np.abs(errors)))
    confidence = 1.0 / (1.0 + mae)

    final_prediction = design[-1:] @ weights
    series_feature_dim = num_assets * config.lookback
    attention = _derive_attention(weights[:series_feature_dim], num_assets, config.lookback)

    return PredictionResult(
        model=model_name,
        predictions=final_prediction.flatten().tolist(),
        probabilities=None,
        confidence=confidence,
        artifacts={
            "config": config.__dict__,
            "metrics": {"mse": mse, "mae": mae},
            "attention": attention,
        },
    )


__all__ = ["InformerConfig", "train_informer_model"]
