"""Unit tests covering finance model surrogates and stage integration."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from src.ai.finance_models import (
    export_feature_importance,
    train_autoformer_model,
    train_deeplob_model,
    train_informer_model,
    train_lightgbm_model,
)
from src.ai.training.stages import (
    AutoformerStage,
    DeepLOBStage,
    InformerStage,
    LightGBMStage,
)
from src.ai.training.trainer import PredictionResult
from src.ai_model_ops.runtime.checkpoint import CheckpointManager


@pytest.fixture
def sample_lob_tensor() -> np.ndarray:
    rng = np.random.default_rng(42)
    return rng.normal(size=(12, 2, 3, 4)).astype(np.float32)


@pytest.fixture
def sample_labels() -> np.ndarray:
    return np.array([0, 1, 2, 1, 2, 0, 1, 2, 0, 1, 2, 0])


def test_train_deeplob_model_returns_metrics(sample_lob_tensor: np.ndarray, sample_labels: np.ndarray) -> None:
    context_features = np.arange(sample_lob_tensor.shape[0] * 2, dtype=np.float32).reshape(sample_lob_tensor.shape[0], 2)
    result = train_deeplob_model(
        sample_lob_tensor,
        sample_labels,
        context_features=context_features,
        config_mapping={"num_classes": 3, "regularisation": 1e-2},
    )
    assert isinstance(result, PredictionResult)
    assert len(result.predictions) == sample_lob_tensor.shape[0]
    assert result.probabilities is not None
    assert "metrics" in result.artifacts
    metrics = result.artifacts["metrics"]
    assert metrics["accuracy"] >= 0.0
    assert metrics["precision"] >= 0.0


def test_train_informer_model_produces_attention() -> None:
    rng = np.random.default_rng(1)
    series = rng.normal(size=(80, 4)).astype(np.float32)
    targets = series[:, 0] * 0.5 + series[:, 1] * 0.25
    covariates = rng.normal(size=(80 - (30 + 10) + 1, 2)).astype(np.float32)
    result = train_informer_model(
        series,
        targets,
        known_covariates=covariates,
        config_mapping={"lookback": 30, "forecast_horizon": 10},
    )
    assert isinstance(result, PredictionResult)
    assert len(result.predictions) == 10
    assert "attention" in result.artifacts
    attention = result.artifacts["attention"]
    assert pytest.approx(sum(attention), rel=1e-3) == 1.0


def test_train_autoformer_model_handles_seasonality() -> None:
    rng = np.random.default_rng(7)
    time = np.arange(120)
    seasonal = np.sin(time / 6.0)
    trend = time * 0.01
    series = np.stack([
        trend + seasonal + rng.normal(scale=0.05, size=time.shape),
        trend * 0.3 + rng.normal(scale=0.05, size=time.shape),
    ], axis=1)
    targets = series[:, 0]
    result = train_autoformer_model(
        series,
        targets,
        config_mapping={"lookback": 48, "forecast_horizon": 12, "seasonal_window": 24},
    )
    assert isinstance(result, PredictionResult)
    assert len(result.predictions) == 12
    assert "seasonal_contribution" in result.artifacts
    assert "trend_contribution" in result.artifacts


def test_train_lightgbm_model_exports_importance(tmp_path: Path) -> None:
    rng = np.random.default_rng(3)
    features = rng.normal(size=(50, 5)).astype(np.float32)
    coefficients = np.array([0.4, -0.3, 0.2, 0.1, -0.05])
    targets = features @ coefficients + 0.1
    result = train_lightgbm_model(
        features,
        targets,
        feature_names=[f"f{i}" for i in range(features.shape[1])],
        config_mapping={"l2": 1e-2},
    )
    assert isinstance(result, PredictionResult)
    assert result.artifacts["metrics"]["rmse"] >= 0.0
    importance_path = export_feature_importance(
        result.artifacts["feature_importance_names"],
        result.artifacts["feature_importance_values"],
        tmp_path / "importance.csv",
    )
    assert importance_path.exists()
    content = importance_path.read_text(encoding="utf-8")
    assert "feature,importance" in content.splitlines()[0]


def _write_config(tmp_path: Path, name: str, content: str) -> Path:
    config_dir = tmp_path / "config" / "models"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / f"{name}.yaml"
    path.write_text(content, encoding="utf-8")
    return config_dir


@pytest.mark.parametrize(
    "stage_cls, dataset, config_text",
    [
        (
            DeepLOBStage,
            {
                "lob_tensor": np.random.default_rng(0).normal(size=(6, 2, 3, 4)).tolist(),
                "labels": [0, 1, 2, 1, 2, 0],
                "context_features": np.random.default_rng(1).normal(size=(6, 2)).tolist(),
            },
            "num_classes: 3\nregularisation: 0.01\n",
        ),
        (
            InformerStage,
            {
                "series": np.random.default_rng(2).normal(size=(70, 3)).tolist(),
                "targets": np.random.default_rng(3).normal(size=(70,)).tolist(),
            },
            "lookback: 20\nforecast_horizon: 8\n",
        ),
        (
            AutoformerStage,
            {
                "series": np.random.default_rng(4).normal(size=(90, 2)).tolist(),
                "targets": np.random.default_rng(5).normal(size=(90,)).tolist(),
            },
            "lookback: 30\nforecast_horizon: 10\nseasonal_window: 20\n",
        ),
        (
            LightGBMStage,
            {
                "features": np.random.default_rng(6).normal(size=(40, 4)).tolist(),
                "labels": np.random.default_rng(7).normal(size=(40,)).tolist(),
                "feature_names": ["f0", "f1", "f2", "f3"],
            },
            "l2: 0.01\n",
        ),
    ],
)
def test_stage_integration(tmp_path: Path, stage_cls, dataset, config_text) -> None:
    config_dir = _write_config(tmp_path, stage_cls.model_name, config_text)
    artifacts_dir = tmp_path / "artifacts"
    stage = stage_cls(config_dir=config_dir, artifacts_dir=artifacts_dir)
    payload = {"data": {stage_cls.model_name: dataset}}
    stage.setup(payload)
    checkpoint_manager = CheckpointManager(tmp_path / "checkpoints")
    artifacts = {}
    result = stage.run("job-123", payload, checkpoint_manager, artifacts)
    assert isinstance(result, PredictionResult)
    assert stage_cls.model_name in artifacts
    metadata_path = artifacts_dir / stage_cls.model_name / "job-123" / "metadata.json"
    assert metadata_path.exists()
    assert "metrics" in result.artifacts
