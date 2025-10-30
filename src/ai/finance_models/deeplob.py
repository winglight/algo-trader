"""Simplified DeepLOB implementation for minute-level limit order book tensors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

import numpy as np

from src.ai.training.trainer import PredictionResult


@dataclass
class DeepLOBConfig:
    """Configuration describing the surrogate DeepLOB model."""

    num_classes: int = 3
    regularisation: float = 1e-3
    target_class: int = 2
    min_probability: float = 1e-5
    seed: int = 0


def _build_config(config_mapping: Mapping[str, object] | None) -> DeepLOBConfig:
    base = DeepLOBConfig().__dict__.copy()
    if config_mapping:
        for key, value in config_mapping.items():
            if key in base:
                base[key] = value
    return DeepLOBConfig(**base)


def _validate_inputs(lob_tensor: Sequence[Sequence[Sequence[Sequence[float]]]], labels: Sequence[int]) -> tuple[np.ndarray, np.ndarray]:
    lob_array = np.asarray(lob_tensor, dtype=np.float32)
    if lob_array.ndim != 4:
        raise ValueError("lob_tensor must be a 4D tensor: [samples, channels, depth, time]")
    label_array = np.asarray(labels, dtype=np.int64)
    if label_array.ndim != 1:
        raise ValueError("labels must be a 1D array")
    if lob_array.shape[0] != label_array.shape[0]:
        raise ValueError("lob_tensor and labels must contain the same number of samples")
    return lob_array, label_array


def _build_features(
    lob_tensor: np.ndarray,
    context_features: Sequence[Sequence[float]] | None,
) -> np.ndarray:
    # Aggregate along depth/time dimensions to derive summary statistics.
    means = lob_tensor.mean(axis=(2, 3))
    stds = lob_tensor.std(axis=(2, 3))
    last_snapshot = lob_tensor[:, :, :, -1].reshape(lob_tensor.shape[0], -1)
    aggregated = np.concatenate([means, stds, last_snapshot], axis=1)
    if context_features is not None:
        contextual = np.asarray(context_features, dtype=np.float32)
        if contextual.ndim != 2 or contextual.shape[0] != aggregated.shape[0]:
            raise ValueError("context_features must be 2D with the same number of samples as lob_tensor")
        aggregated = np.concatenate([aggregated, contextual], axis=1)
    return aggregated


def _one_hot(labels: np.ndarray, num_classes: int) -> np.ndarray:
    result = np.zeros((labels.shape[0], num_classes), dtype=np.float32)
    indices = np.clip(labels, 0, num_classes - 1)
    result[np.arange(labels.shape[0]), indices] = 1.0
    return result


def _softmax(logits: np.ndarray) -> np.ndarray:
    shifted = logits - np.max(logits, axis=1, keepdims=True)
    exp = np.exp(shifted)
    return exp / np.sum(exp, axis=1, keepdims=True)


def train_deeplob_model(
    lob_tensor: Sequence[Sequence[Sequence[Sequence[float]]]],
    labels: Sequence[int],
    *,
    context_features: Sequence[Sequence[float]] | None = None,
    config_mapping: Mapping[str, object] | None = None,
    model_name: str = "deeplob",
) -> PredictionResult:
    """Train the surrogate DeepLOB classifier and return structured predictions."""

    config = _build_config(config_mapping)
    lob_array, label_array = _validate_inputs(lob_tensor, labels)
    features = _build_features(lob_array, context_features)

    # Construct ridge regression style classifier in closed form.
    design = np.concatenate([features, np.ones((features.shape[0], 1), dtype=np.float32)], axis=1)
    num_classes = max(config.num_classes, int(label_array.max() + 1))
    eye = np.eye(design.shape[1], dtype=np.float32) * float(config.regularisation)
    eye[-1, -1] = 0.0  # do not regularise bias
    targets = _one_hot(label_array, num_classes)
    weights = np.linalg.solve(design.T @ design + eye, design.T @ targets)
    logits = design @ weights
    probabilities = _softmax(logits)

    # Expected directional movement in range [-1, 1]
    movement_scale = np.linspace(-1.0, 1.0, num_classes, dtype=np.float32)
    expected_move = probabilities @ movement_scale
    target_class = min(max(int(config.target_class), 0), num_classes - 1)
    up_probabilities = np.clip(probabilities[:, target_class], config.min_probability, 1.0)

    predicted_labels = np.argmax(probabilities, axis=1)
    accuracy = float(np.mean(predicted_labels == label_array))

    # Derive precision/recall for the chosen target class.
    positives = label_array == target_class
    predicted_positive = predicted_labels == target_class
    true_positive = float(np.sum(predicted_positive & positives))
    precision = true_positive / float(np.sum(predicted_positive) or 1.0)
    recall = true_positive / float(np.sum(positives) or 1.0)
    f1_score = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)

    metrics = {
        "accuracy": accuracy,
        "precision": precision,
        "recall": recall,
        "f1": f1_score,
    }
    feature_stats = {
        "mean_abs": np.mean(np.abs(features), axis=0).tolist(),
        "std": np.std(features, axis=0).tolist(),
    }

    confidence = float(np.mean(up_probabilities))

    return PredictionResult(
        model=model_name,
        predictions=expected_move.tolist(),
        probabilities=up_probabilities.tolist(),
        confidence=confidence,
        artifacts={
            "config": config.__dict__,
            "metrics": metrics,
            "class_probabilities": probabilities.tolist(),
            "feature_statistics": feature_stats,
        },
    )


__all__ = ["DeepLOBConfig", "train_deeplob_model"]
