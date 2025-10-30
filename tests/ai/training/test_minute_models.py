import math
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml

from scripts.train_trend_model import _build_training_payload, _load_model_config
from src.ai.training.combination import CombinationEngine
from src.ai.training.trainer import PredictionResult
from src.ai.evaluation.evaluator import evaluate_timeseries, evaluate_rl
from src.ai.rl_agents.finrl_adapter import FinRLTradingEnv


@pytest.mark.minute_models
def test_minute_pipeline_configuration_structure() -> None:
    path = Path("pipelines/minute_models.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert data["name"] == "minute_models"
    step_names = [step["name"] for step in data["steps"]]
    assert step_names == [
        "install-dependencies",
        "environment-check",
        "data-validation",
        "train-model",
        "deploy",
    ]

    train_step = next(step for step in data["steps"] if step["name"] == "train-model")
    assert "minute_tft" in train_step["args"]
    assert Path(train_step["script"]).name == "train_trend_model.py"


@pytest.mark.minute_models
def test_minute_training_payload_includes_minute_overrides() -> None:
    model_config, _ = _load_model_config("minute_tft", None)
    args = SimpleNamespace(
        model="minute_tft",
        config=None,
        symbol="BTC-USDT",
        timeframe="5m",
        rows=128,
    )

    payload = _build_training_payload(args, model_config, job_id="job-123")

    assert payload["timeframe"] == "1m"
    assert payload["synthetic_rows"] == model_config["synthetic_rows"]
    assert payload["ensemble"]["config"] == "minute_triple.yaml"
    assert payload["rl"]["algorithm"] == "apex"
    assert payload["rl"]["episodes"] == 12
    assert pytest.approx(payload["risk"]["metrics"]["max_drawdown"], rel=1e-6) == 0.15
    fusion = payload["fusion"]
    assert fusion["enable_news_features"] is True
    assert fusion["news_weight"] == pytest.approx(0.6)


@pytest.mark.minute_models
def test_minute_ensemble_combination_respects_weights() -> None:
    engine = CombinationEngine(config_dir=Path("config/ensembles"))
    prediction_cache = {
        "tft": PredictionResult(model="tft", predictions=[0.6, 0.55], confidence=0.72),
        "informer": PredictionResult(model="informer", predictions=[0.5, 0.52], confidence=0.68),
        "lightgbm": PredictionResult(model="lightgbm", predictions=[0.55, 0.5], confidence=0.65),
    }

    combination = engine.combine(prediction_cache, "minute_triple.yaml")

    weights = {"tft": 0.5, "informer": 0.3, "lightgbm": 0.2}
    total_weight = sum(weights.values())
    expected = []
    for index in range(2):
        weighted_sum = sum(weights[name] * prediction_cache[name].predictions[index] for name in prediction_cache)
        expected.append(weighted_sum / total_weight)

    assert list(combination.predictions) == pytest.approx(expected)
    assert combination.strategy == "weighted_sum"
    assert combination.details["weights"] == pytest.approx(weights)


@pytest.mark.minute_models
def test_minute_evaluation_and_rl_reward_metrics() -> None:
    predictions = [101.0, 102.0, 103.5, 104.0]
    targets = [100.0, 101.5, 103.0, 103.5]
    intervals = [(99.0, 102.0), (100.0, 103.0), (102.5, 104.5), (103.0, 105.0)]

    metrics = evaluate_timeseries(predictions, targets, {"prediction_intervals": intervals})

    assert metrics["mae"] > 0
    assert metrics["rmse"] >= metrics["mae"]
    assert metrics["coverage"] == pytest.approx(1.0)

    trade_log = [
        {"return": 0.02},
        {"pnl": -0.01},
        {"reward": 0.03},
        {"return": 0.015},
    ]
    rl_metrics = evaluate_rl(trade_log, {"risk_free_rate": 0.0})
    assert rl_metrics["hit_rate"] == pytest.approx(0.75)
    assert rl_metrics["max_drawdown"] >= 0.0

    env = FinRLTradingEnv([0.1, -0.05], {"max_drawdown": 0.2}, confidence=0.75, initial_balance=1.0)
    state, reward, done, info = env.step(1)

    assert not done
    assert reward == pytest.approx(0.1 - 0.25)
    assert math.isclose(info["risk_penalty"], 0.25, rel_tol=1e-6)
    assert len(state) == 5
