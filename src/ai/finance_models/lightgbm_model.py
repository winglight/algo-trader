"""Lightweight LightGBM-style surrogate for structured factor tables."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class LightGBMConfig:
    """Configuration describing the surrogate LightGBM regressor."""

    learning_rate: float = 0.1
    l2: float = 1e-3
    min_gain_to_split: float = 0.0


def _build_config(config_mapping: Mapping[str, object] | None) -> LightGBMConfig:
    base = LightGBMConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return LightGBMConfig(**base)


def _validate_table(
    features: Sequence[Sequence[float]],
    targets: Sequence[float],
) -> tuple[np.ndarray, np.ndarray]:
    feature_array = np.asarray(features, dtype=np.float32)
    if feature_array.ndim != 2:
        raise ValueError("features must be a 2D array [samples, feature_dim]")
    target_array = np.asarray(targets, dtype=np.float32).reshape(-1)
    if feature_array.shape[0] != target_array.shape[0]:
        raise ValueError("features and targets must contain the same number of samples")
    return feature_array, target_array


def _ridge_regression(features: np.ndarray, targets: np.ndarray, l2: float) -> tuple[np.ndarray, float]:
    design = np.concatenate([features, np.ones((features.shape[0], 1), dtype=np.float32)], axis=1)
    eye = np.eye(design.shape[1], dtype=np.float32) * float(l2)
    eye[-1, -1] = 0.0
    weights = np.linalg.solve(design.T @ design + eye, design.T @ targets)
    return weights[:-1], float(weights[-1])


def _compute_metrics(predictions: np.ndarray, targets: np.ndarray) -> Mapping[str, float]:
    errors = predictions - targets
    mse = float(np.mean(np.square(errors)))
    rmse = float(np.sqrt(mse))
    mae = float(np.mean(np.abs(errors)))
    return {"rmse": rmse, "mae": mae}


def _feature_importance(coefficients: np.ndarray, feature_names: Sequence[str] | None) -> list[Mapping[str, float]]:
    magnitudes = np.abs(coefficients)
    total = float(np.sum(magnitudes) or 1.0)
    if feature_names is None:
        feature_names = [f"f{i}" for i in range(len(coefficients))]
    return [
        {"feature": name, "importance": float(mag / total)}
        for name, mag in zip(feature_names, magnitudes)
    ]


def export_feature_importance(
    feature_names: Sequence[str],
    importances: Sequence[float],
    destination: Path | str,
) -> Path:
    """Persist feature importances to a CSV file and return the path."""

    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "feature,importance\n"
    with path.open("w", encoding="utf-8") as handle:
        handle.write(header)
        for name, value in zip(feature_names, importances):
            handle.write(f"{name},{float(value)}\n")
    return path


def train_lightgbm_model(
    features: Sequence[Sequence[float]],
    targets: Sequence[float],
    *,
    feature_names: Sequence[str] | None = None,
    config_mapping: Mapping[str, object] | None = None,
    model_name: str = "lightgbm",
) -> PredictionResult:
    """Train the surrogate LightGBM model and compute artifacts."""

    config = _build_config(config_mapping)
    feature_array, target_array = _validate_table(features, targets)
    coefficients, bias = _ridge_regression(feature_array, target_array, config.l2)
    predictions = feature_array @ coefficients + bias
    metrics = _compute_metrics(predictions, target_array)
    confidence = 1.0 / (1.0 + metrics["rmse"])

    importance_rows = _feature_importance(coefficients, feature_names)
    importance_values = [row["importance"] for row in importance_rows]
    importance_names = [row["feature"] for row in importance_rows]

    artifacts = {
        "config": config.__dict__,
        "metrics": dict(metrics),
        "feature_importance": importance_rows,
        "coefficients": coefficients.tolist(),
        "bias": bias,
    }

    result = PredictionResult(
        model=model_name,
        predictions=predictions.tolist(),
        probabilities=None,
        confidence=confidence,
        artifacts=artifacts,
    )
    result.artifacts["feature_importance_names"] = importance_names
    result.artifacts["feature_importance_values"] = importance_values
    return result


__all__ = [
    "LightGBMConfig",
    "train_lightgbm_model",
    "export_feature_importance",
]
