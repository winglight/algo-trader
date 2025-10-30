import json
from pathlib import Path

import pytest

from src.ai.evaluation import (
    EvaluationMetrics,
    evaluate_classification,
    evaluate_rl,
    evaluate_timeseries,
    persist_report,
)


def test_evaluate_timeseries_metrics():
    predictions = [100.0, 102.0, 101.0, 99.0]
    targets = [101.0, 100.0, 102.0, 98.0]
    intervals = {
        "lower_bounds": [99.0, 99.0, 100.0, 97.0],
        "upper_bounds": [103.0, 105.0, 104.0, 100.0],
    }

    metrics = evaluate_timeseries(predictions, targets, intervals)

    assert metrics["mae"] == pytest.approx(1.25, rel=1e-6)
    assert metrics["rmse"] == pytest.approx(1.3228756555, rel=1e-6)
    assert metrics["mape"] == pytest.approx(0.0124772483, rel=1e-6)
    assert metrics["smape"] == pytest.approx(0.0124391825, rel=1e-6)
    assert metrics["coverage"] == pytest.approx(1.0, rel=1e-6)


def test_evaluate_classification_metrics():
    probabilities = [0.9, 0.6, 0.4, 0.7, 0.2]
    labels = [1, 0, 0, 1, 1]

    metrics = evaluate_classification(probabilities, labels, threshold=0.5)

    assert metrics["precision"] == pytest.approx(2 / 3, rel=1e-6)
    assert metrics["recall"] == pytest.approx(2 / 3, rel=1e-6)
    assert metrics["f1"] == pytest.approx(2 / 3, rel=1e-6)
    assert metrics["roc_auc"] == pytest.approx(2 / 3, rel=1e-6)


def test_evaluate_rl_metrics():
    trade_log = [
        {"return": 0.01},
        {"return": -0.02},
        {"return": 0.015},
        {"return": 0.005},
    ]

    metrics = evaluate_rl(trade_log)

    assert metrics["hit_rate"] == pytest.approx(0.75, rel=1e-6)
    assert metrics["max_drawdown"] == pytest.approx(0.02, rel=1e-6)
    assert metrics["sharpe_ratio"] == pytest.approx(0.185, rel=1e-2)
    assert metrics["sortino_ratio"] == pytest.approx(0.125, rel=1e-2)


def test_persist_report_writes_metadata(tmp_path: Path):
    metrics = EvaluationMetrics(
        timeseries_metrics={"mae": 0.5},
        classification_metrics={"precision": 0.9},
        rl_metrics={"sharpe_ratio": 1.2},
    )

    metadata = {
        "model_family": "timeseries",
        "dependency_versions": {"numpy": "1.26"},
        "reward_config": {"gamma": 0.99},
        "ensemble_weights": [0.7, 0.3],
    }
    artifacts = {"prediction_paths": ["/tmp/preds.csv"]}

    report_path = tmp_path / "report.json"
    persist_report(report_path, metrics, metadata=metadata, artifacts=artifacts)

    with report_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    assert payload["metrics"]["timeseries_metrics"]["mae"] == 0.5
    assert payload["metrics"]["classification_metrics"]["precision"] == 0.9
    assert payload["metrics"]["rl_metrics"]["sharpe_ratio"] == 1.2
    assert payload["metadata"]["model_family"] == "timeseries"
    assert payload["metadata"]["dependency_versions"] == {"numpy": "1.26"}
    assert payload["metadata"]["reward_config"] == {"gamma": 0.99}
    assert payload["metadata"]["ensemble_weights"] == [0.7, 0.3]
    assert payload["artifacts"]["prediction_paths"] == ["/tmp/preds.csv"]

    csv_path = report_path.with_suffix(".csv")
    assert csv_path.exists(), "CSV export should be created alongside the JSON report"
