"""Tests for the combination engine strategies."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.ai.training.combination import CombinationEngine
from src.ai.training.trainer import PredictionResult


@pytest.fixture
def engine(tmp_path: Path) -> CombinationEngine:
    config_dir = tmp_path / "ensembles"
    config_dir.mkdir()
    (config_dir / "weighted.yaml").write_text(
        """strategy: weighted_sum\nweights:\n  a: 0.7\n  b: 0.3\n""",
        encoding="utf-8",
    )
    (config_dir / "stacking.yaml").write_text(
        """strategy: stacking_regression\nstacker:\n  intercept: 0.2\n  coefficients:\n    a: 0.5\n    b: 0.5\n""",
        encoding="utf-8",
    )
    (config_dir / "majority.yaml").write_text(
        """strategy: majority_vote\nthreshold: 0.4\n""",
        encoding="utf-8",
    )
    return CombinationEngine(config_dir=config_dir)


@pytest.fixture
def prediction_cache() -> dict[str, PredictionResult]:
    return {
        "a": PredictionResult(model="a", predictions=[0.2, 0.4, 0.6], confidence=0.8),
        "b": PredictionResult(model="b", predictions=[0.1, 0.6, 0.8], confidence=0.6),
    }


def test_weighted_sum(engine: CombinationEngine, prediction_cache: dict[str, PredictionResult]) -> None:
    result = engine.combine(prediction_cache, "weighted.yaml")
    assert result.strategy == "weighted_sum"
    assert result.predictions == pytest.approx([0.17, 0.46, 0.66])
    assert result.details["weights"]["a"] == pytest.approx(0.7)


def test_stacking_regression(engine: CombinationEngine, prediction_cache: dict[str, PredictionResult]) -> None:
    result = engine.combine(prediction_cache, "stacking.yaml")
    assert result.strategy == "stacking_regression"
    assert result.predictions == pytest.approx([
        0.2 + 0.5 * 0.2 + 0.5 * 0.1,
        0.2 + 0.5 * 0.4 + 0.5 * 0.6,
        0.2 + 0.5 * 0.6 + 0.5 * 0.8,
    ])


def test_majority_vote(engine: CombinationEngine, prediction_cache: dict[str, PredictionResult]) -> None:
    result = engine.combine(prediction_cache, "majority.yaml")
    assert result.strategy == "majority_vote"
    assert result.predictions == [0.0, 1.0, 1.0]
    assert 0 <= result.confidence <= 1
