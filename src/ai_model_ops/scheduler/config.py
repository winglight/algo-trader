"""Configuration helpers for the AI Model Ops scheduler."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

try:
    import yaml
except ImportError:
    yaml = None


def _load_settings_from_file(path: Path) -> Mapping[str, Any]:
    if yaml is None:
        return {}

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    if not isinstance(data, Mapping):
        raise ValueError("ai_model_ops.yml must define a mapping at the top level")

    return data


@dataclass(frozen=True)
class SchedulerSettings:
    """Settings container describing Celery queues and timeouts."""

    broker_url: str = "redis://localhost:6379/0"
    result_backend: str = "redis://localhost:6379/1"
    train_queue: str = "ai_model_ops.train"
    optimize_queue: str = "ai_model_ops.optimize"
    task_soft_time_limit: int = 3600
    task_time_limit: int = 7200
    worker_concurrency: int = 1
    scheduled_training_enabled: bool = True
    training_cron: str = "0 */6 * * *"
    activation_metric: str = "accuracy"
    activation_min_delta: float = 0.01
    auto_activate: bool = False
    training_window_days: int = 30
    feedback_batch_limit: int = 1000
    feedback_sample_limit: int = 5000

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SchedulerSettings":
        scheduler_data = data.get("scheduler", {}) if isinstance(data, Mapping) else {}
        training_data = scheduler_data.get("scheduled_training", {}) if isinstance(scheduler_data, Mapping) else {}
        env_broker = os.getenv("AI_MODEL_OPS_BROKER_URL")
        env_backend = os.getenv("AI_MODEL_OPS_RESULT_BACKEND")
        env_redis_url = os.getenv("REDIS_URL")
        env_train_queue = os.getenv("AI_MODEL_OPS_TRAIN_QUEUE")
        env_optimize_queue = os.getenv("AI_MODEL_OPS_OPTIMIZE_QUEUE")
        env_soft_limit = os.getenv("AI_MODEL_OPS_TASK_SOFT_TIME_LIMIT")
        env_time_limit = os.getenv("AI_MODEL_OPS_TASK_TIME_LIMIT")
        env_worker_concurrency = os.getenv("AI_MODEL_OPS_WORKER_CONCURRENCY")
        env_training_enabled = os.getenv("AI_MODEL_OPS_SCHEDULED_TRAINING_ENABLED")
        env_training_cron = os.getenv("AI_MODEL_OPS_TRAINING_CRON")
        env_activation_metric = os.getenv("AI_MODEL_OPS_ACTIVATION_METRIC")
        env_activation_min_delta = os.getenv("AI_MODEL_OPS_ACTIVATION_MIN_DELTA")
        env_auto_activate = os.getenv("AI_MODEL_OPS_AUTO_ACTIVATE")
        env_training_window = os.getenv("AI_MODEL_OPS_TRAINING_WINDOW_DAYS")
        env_feedback_batch = os.getenv("AI_MODEL_OPS_FEEDBACK_BATCH_LIMIT")
        env_feedback_sample = os.getenv("AI_MODEL_OPS_FEEDBACK_SAMPLE_LIMIT")

        def _coerce_int(value: object, default: int) -> int:
            if value is None:
                return default
            try:
                return int(value)
            except (TypeError, ValueError):
                try:
                    return int(str(value).strip())
                except (TypeError, ValueError):
                    return default

        def _coerce_float(value: object, default: float) -> float:
            if value is None:
                return default
            try:
                return float(value)
            except (TypeError, ValueError):
                try:
                    return float(str(value).strip())
                except (TypeError, ValueError):
                    return default

        def _coerce_bool(value: object, default: bool) -> bool:
            if value is None:
                return default
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in {"1", "true", "yes", "on"}:
                return True
            if text in {"0", "false", "no", "off"}:
                return False
            return default

        return cls(
            broker_url=env_broker or env_redis_url or scheduler_data.get("broker_url", cls.broker_url),
            result_backend=env_backend
            or env_redis_url
            or scheduler_data.get("result_backend", cls.result_backend),
            train_queue=env_train_queue or scheduler_data.get("train_queue", cls.train_queue),
            optimize_queue=env_optimize_queue
            or scheduler_data.get("optimize_queue", cls.optimize_queue),
            task_soft_time_limit=_coerce_int(
                env_soft_limit, _coerce_int(scheduler_data.get("task_soft_time_limit"), cls.task_soft_time_limit)
            ),
            task_time_limit=_coerce_int(
                env_time_limit, _coerce_int(scheduler_data.get("task_time_limit"), cls.task_time_limit)
            ),
            worker_concurrency=_coerce_int(
                env_worker_concurrency,
                _coerce_int(scheduler_data.get("worker_concurrency"), cls.worker_concurrency),
            ),
            scheduled_training_enabled=_coerce_bool(
                env_training_enabled,
                _coerce_bool(training_data.get("enabled"), cls.scheduled_training_enabled),
            ),
            training_cron=env_training_cron or training_data.get("cron", cls.training_cron),
            activation_metric=env_activation_metric
            or training_data.get("activation_metric", cls.activation_metric),
            activation_min_delta=_coerce_float(
                env_activation_min_delta,
                _coerce_float(training_data.get("activation_min_delta"), cls.activation_min_delta),
            ),
            auto_activate=_coerce_bool(
                env_auto_activate,
                _coerce_bool(training_data.get("auto_activate"), cls.auto_activate),
            ),
            training_window_days=_coerce_int(
                env_training_window,
                _coerce_int(training_data.get("training_window_days"), cls.training_window_days),
            ),
            feedback_batch_limit=_coerce_int(
                env_feedback_batch,
                _coerce_int(training_data.get("feedback_batch_limit"), cls.feedback_batch_limit),
            ),
            feedback_sample_limit=_coerce_int(
                env_feedback_sample,
                _coerce_int(training_data.get("feedback_sample_limit"), cls.feedback_sample_limit),
            ),
        )

    @classmethod
    def from_config_file(cls) -> "SchedulerSettings":
        config_env = os.getenv("AI_MODEL_OPS_CONFIG")
        if config_env:
            config_path = Path(config_env)
            if not config_path.is_absolute():
                config_path = (Path.cwd() / config_path).resolve()
        else:
            config_path = Path(__file__).resolve().parents[2] / "config" / "ai_model_ops.yml"
        if not config_path.exists():
            return cls()
        data = _load_settings_from_file(config_path)
        return cls.from_mapping(data)

    @property
    def queues(self) -> tuple[str, str]:
        return (self.train_queue, self.optimize_queue)
