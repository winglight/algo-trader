"""Autoformer surrogate that operates on multi-asset minute data."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class AutoformerConfig:
    """Configuration for the Autoformer style surrogate."""

    lookback: int = 60
    forecast_horizon: int = 12
    seasonal_window: int = 24
    regularisation: float = 1e-3
    seed: int = 0


def _build_config(config_mapping: Mapping[str, object] | None) -> AutoformerConfig:
    base = AutoformerConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return AutoformerConfig(**base)


def _decompose_series(series: np.ndarray, seasonal_window: int) -> tuple[np.ndarray, np.ndarray]:
    if series.shape[0] < seasonal_window:
        raise ValueError("series is too short for the requested seasonal_window")
    trend = np.convolve(series, np.ones(seasonal_window) / seasonal_window, mode="valid")
    pad = series.shape[0] - trend.shape[0]
    if pad > 0:
        trend = np.pad(trend, (pad // 2, pad - pad // 2), mode="edge")
    seasonal = series - trend
    return trend, seasonal


def _build_windows(
    series_matrix: Sequence[Sequence[float]],
    targets: Sequence[float],
    lookback: int,
    forecast_horizon: int,
    seasonal_window: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    matrix = np.asarray(series_matrix, dtype=np.float32)
    if matrix.ndim != 2:
        raise ValueError("series_matrix must be [time, features]")
    target_array = np.asarray(targets, dtype=np.float32).reshape(-1)
    if matrix.shape[0] != target_array.shape[0]:
        raise ValueError("targets must align with matrix rows")
    total = lookback + forecast_horizon
    if matrix.shape[0] < total:
        raise ValueError("series_matrix too short for requested windows")
    num_windows = matrix.shape[0] - total + 1
    trend_features = []
    seasonal_features = []
    horizon_targets = np.empty((num_windows, forecast_horizon), dtype=np.float32)
    for index in range(num_windows):
        window = matrix[index : index + lookback]
        target_slice = target_array[index + lookback : index + lookback + forecast_horizon]
        trend_parts = []
        seasonal_parts = []
        for asset in window.T:
            trend, seasonal = _decompose_series(asset, seasonal_window)
            trend_parts.append(trend[-lookback:])
            seasonal_parts.append(seasonal[-lookback:])
        trend_features.append(np.concatenate(trend_parts))
        seasonal_features.append(np.concatenate(seasonal_parts))
        horizon_targets[index] = target_slice
    return (
        np.asarray(trend_features, dtype=np.float32),
        np.asarray(seasonal_features, dtype=np.float32),
        horizon_targets,
    )


def train_autoformer_model(
    series_matrix: Sequence[Sequence[float]],
    targets: Sequence[float],
    *,
    config_mapping: Mapping[str, object] | None = None,
    model_name: str = "autoformer",
) -> PredictionResult:
    """Train the surrogate Autoformer and produce metrics/artifacts."""

    config = _build_config(config_mapping)
    trend_features, seasonal_features, horizon_targets = _build_windows(
        series_matrix,
        targets,
        config.lookback,
        config.forecast_horizon,
        config.seasonal_window,
    )

    combined_features = np.concatenate([trend_features, seasonal_features], axis=1)
    design = np.concatenate([combined_features, np.ones((combined_features.shape[0], 1), dtype=np.float32)], axis=1)
    eye = np.eye(design.shape[1], dtype=np.float32) * float(config.regularisation)
    eye[-1, -1] = 0.0
    rhs = design.T @ horizon_targets
    weights = np.linalg.solve(design.T @ design + eye, rhs)
    predictions = design @ weights

    errors = predictions - horizon_targets
    mse = float(np.mean(np.square(errors)))
    mae = float(np.mean(np.abs(errors)))
    confidence = 1.0 / (1.0 + mae)

    final_prediction = (design[-1:] @ weights).flatten().tolist()
    seasonal_contrib = np.mean(np.abs(weights[: seasonal_features.shape[1]]), axis=1).tolist()
    trend_contrib = np.mean(np.abs(weights[seasonal_features.shape[1] : -1]), axis=1).tolist()

    return PredictionResult(
        model=model_name,
        predictions=final_prediction,
        probabilities=None,
        confidence=confidence,
        artifacts={
            "config": config.__dict__,
            "metrics": {"mse": mse, "mae": mae},
            "seasonal_contribution": seasonal_contrib,
            "trend_contribution": trend_contrib,
        },
    )


__all__ = ["AutoformerConfig", "train_autoformer_model"]
