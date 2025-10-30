"""Unified evaluation helpers for AI models."""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean
from typing import Any, Mapping, MutableMapping, Optional, Sequence


@dataclass(frozen=True)
class EvaluationMetrics:
    """Container for evaluation metrics across multiple modalities."""

    timeseries_metrics: Mapping[str, float] = field(default_factory=dict)
    classification_metrics: Mapping[str, float] = field(default_factory=dict)
    rl_metrics: Mapping[str, float] = field(default_factory=dict)

    def to_mapping(self) -> Mapping[str, Mapping[str, float]]:
        """Return a mapping representation suitable for persistence."""

        return {
            "timeseries_metrics": dict(self.timeseries_metrics),
            "classification_metrics": dict(self.classification_metrics),
            "rl_metrics": dict(self.rl_metrics),
        }


def _safe_mean(values: Sequence[float]) -> float:
    return float(fmean(values)) if values else 0.0


def evaluate_timeseries(
    predictions: Sequence[float],
    targets: Sequence[float],
    config: Optional[Mapping[str, Any]] = None,
) -> Mapping[str, float]:
    """Compute standard timeseries metrics.

    Parameters
    ----------
    predictions:
        Model predictions for the target series.
    targets:
        Ground truth values for the target series.
    config:
        Optional configuration containing prediction intervals. Supported keys:
        ``prediction_intervals`` (sequence of ``(lower, upper)`` tuples) or
        ``lower_bounds``/``upper_bounds`` sequences. Additional keys are ignored.
    """

    if len(predictions) != len(targets):
        raise ValueError("Predictions and targets must have identical length")

    if not predictions:
        return {
            "mae": 0.0,
            "rmse": 0.0,
            "mape": 0.0,
            "smape": 0.0,
            "coverage": 0.0,
        }

    errors = [abs(p - t) for p, t in zip(predictions, targets)]
    squared_errors = [(p - t) ** 2 for p, t in zip(predictions, targets)]
    mae = _safe_mean(errors)
    rmse = math.sqrt(_safe_mean(squared_errors))

    percentage_errors: list[float] = []
    symmetric_errors: list[float] = []
    for p, t in zip(predictions, targets):
        denominator = t if t != 0 else 1e-8
        percentage_errors.append(abs(p - t) / abs(denominator))
        symmetric_denominator = (abs(p) + abs(t)) or 1e-8
        symmetric_errors.append(2 * abs(p - t) / symmetric_denominator)
    mape = _safe_mean(percentage_errors)
    smape = _safe_mean(symmetric_errors)

    coverage = 0.0
    interval_source = (config or {}).get("prediction_intervals") if config else None
    if interval_source is None and config:
        lower_bounds = config.get("lower_bounds")
        upper_bounds = config.get("upper_bounds")
        if lower_bounds is not None and upper_bounds is not None:
            interval_source = list(zip(lower_bounds, upper_bounds))
    if interval_source is not None:
        hits = 0
        total = min(len(targets), len(interval_source))
        for target, interval in zip(targets, interval_source):
            lower, upper = interval
            if lower <= target <= upper:
                hits += 1
        coverage = hits / total if total else 0.0

    return {
        "mae": float(mae),
        "rmse": float(rmse),
        "mape": float(mape),
        "smape": float(smape),
        "coverage": float(coverage),
    }


def evaluate_classification(
    probabilities: Sequence[float],
    labels: Sequence[int],
    *,
    threshold: float = 0.5,
) -> Mapping[str, float]:
    """Compute classification metrics from probabilities and ground truth labels."""

    if len(probabilities) != len(labels):
        raise ValueError("Probabilities and labels must have identical length")

    if not probabilities:
        return {
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "roc_auc": 0.5,
        }

    predictions = [1 if prob >= threshold else 0 for prob in probabilities]
    tp = sum(1 for pred, label in zip(predictions, labels) if pred == 1 and label == 1)
    fp = sum(1 for pred, label in zip(predictions, labels) if pred == 1 and label == 0)
    fn = sum(1 for pred, label in zip(predictions, labels) if pred == 0 and label == 1)

    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    positives = [prob for prob, label in zip(probabilities, labels) if label == 1]
    negatives = [prob for prob, label in zip(probabilities, labels) if label == 0]
    if not positives or not negatives:
        roc_auc = 0.5
    else:
        wins = 0.0
        for pos in positives:
            for neg in negatives:
                if pos > neg:
                    wins += 1
                elif pos == neg:
                    wins += 0.5
        roc_auc = wins / (len(positives) * len(negatives))

    return {
        "precision": float(precision),
        "recall": float(recall),
        "f1": float(f1),
        "roc_auc": float(roc_auc),
    }


def evaluate_rl(
    trade_log: Sequence[Mapping[str, Any]],
    config: Optional[Mapping[str, Any]] = None,
) -> Mapping[str, float]:
    """Compute reinforcement learning trading metrics from a trade log."""

    if not trade_log:
        return {
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "max_drawdown": 0.0,
            "hit_rate": 0.0,
        }

    config = config or {}
    return_key = config.get("return_key", "return")
    risk_free_rate = config.get("risk_free_rate", 0.0)

    returns: list[float] = []
    for entry in trade_log:
        if return_key in entry:
            returns.append(float(entry[return_key]))
        elif "pnl" in entry:
            returns.append(float(entry["pnl"]))
        elif "reward" in entry:
            returns.append(float(entry["reward"]))
        else:
            returns.append(0.0)

    if not returns:
        returns = [0.0]

    mean_return = _safe_mean(returns)
    variance = _safe_mean([(r - mean_return) ** 2 for r in returns])
    sharpe_ratio = mean_return / math.sqrt(variance) if variance > 0 else 0.0

    downside = [min(0.0, r - risk_free_rate) for r in returns]
    downside_squared = [d ** 2 for d in downside if d < 0]
    downside_variance = _safe_mean(downside_squared)
    sortino_ratio = mean_return / math.sqrt(downside_variance) if downside_variance > 0 else 0.0

    cumulative: list[float] = [1.0]
    for r in returns:
        cumulative.append(cumulative[-1] * (1 + r))
    peak = cumulative[0]
    max_drawdown = 0.0
    for value in cumulative[1:]:
        peak = max(peak, value)
        drawdown = (value - peak) / peak if peak else 0.0
        max_drawdown = min(max_drawdown, drawdown)
    max_drawdown = abs(max_drawdown)

    hit_rate = sum(1 for r in returns if r > 0) / len(returns)

    return {
        "sharpe_ratio": float(sharpe_ratio),
        "sortino_ratio": float(sortino_ratio),
        "max_drawdown": float(max_drawdown),
        "hit_rate": float(hit_rate),
    }


def persist_report(
    path: Path | str,
    metrics: EvaluationMetrics,
    *,
    metadata: Optional[MutableMapping[str, Any]] = None,
    artifacts: Optional[MutableMapping[str, Any]] = None,
) -> Path:
    """Persist the evaluation report with metadata and artifact references."""

    report_path = Path(path)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    metadata = dict(metadata or {})
    artifacts = dict(artifacts or {})

    metadata.setdefault("generated_at", datetime.now(timezone.utc).isoformat())
    metadata.setdefault("model_family", metadata.get("model_family", "unknown"))
    metadata.setdefault("dependency_versions", metadata.get("dependency_versions", {}))
    metadata.setdefault("reward_config", metadata.get("reward_config", {}))
    metadata.setdefault("ensemble_weights", metadata.get("ensemble_weights", []))

    artifacts.setdefault("prediction_paths", artifacts.get("prediction_paths", []))

    payload = {
        "metrics": metrics.to_mapping(),
        "metadata": metadata,
        "artifacts": artifacts,
    }

    with report_path.open("w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=2, sort_keys=True)

    csv_path = report_path.with_suffix(".csv")
    flat_rows: list[dict[str, Any]] = []
    for section, section_metrics in metrics.to_mapping().items():
        for name, value in section_metrics.items():
            flat_rows.append(
                {
                    "section": section,
                    "metric": name,
                    "value": value,
                }
            )

    if flat_rows:
        with csv_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=["section", "metric", "value"])
            writer.writeheader()
            writer.writerows(flat_rows)

    return report_path
