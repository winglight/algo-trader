"""Trend probability modeling package."""

from importlib import import_module
from typing import Any

__all__ = [
    "DatasetManager",
    "DatasetSplit",
    "FeatureExtractor",
    "KalmanFilterEngine",
    "BNNModel",
    "BNNConfig",
    "RLConfig",
    "TrainingLoopConfig",
    "RLAgent",
    "TrendModelRegistry",
    "Evaluator",
    "EvaluationReport",
    "Trainer",
]

_MODULE_MAP = {
    "DatasetManager": "src.ai.trend_probability.data.dataset_manager",
    "DatasetSplit": "src.ai.trend_probability.data.dataset_manager",
    "FeatureExtractor": "src.ai.trend_probability.data.feature_extractor",
    "KalmanFilterEngine": "src.ai.trend_probability.data.kalman",
    "BNNModel": "src.ai.trend_probability.models.bnn",
    "BNNConfig": "src.ai.trend_probability.models.config",
    "RLConfig": "src.ai.trend_probability.models.config",
    "TrainingLoopConfig": "src.ai.trend_probability.models.config",
    "RLAgent": "src.ai.trend_probability.models.rl",
    "TrendModelRegistry": "src.ai.trend_probability.registry",
    "Evaluator": "src.ai.trend_probability.training.evaluator",
    "EvaluationReport": "src.ai.trend_probability.training.evaluator",
    "Trainer": "src.ai.trend_probability.training.trainer",
}


def __getattr__(name: str) -> Any:
    if name not in _MODULE_MAP:
        raise AttributeError(name)
    module = import_module(_MODULE_MAP[name])
    value = getattr(module, name)
    globals()[name] = value
    return value
