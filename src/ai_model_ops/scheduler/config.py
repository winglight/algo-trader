"""Configuration helpers for the AI Model Ops scheduler."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..dependencies import _load_settings_from_file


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

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SchedulerSettings":
        scheduler_data = data.get("scheduler", {}) if isinstance(data, Mapping) else {}
        return cls(
            broker_url=scheduler_data.get("broker_url", cls.broker_url),
            result_backend=scheduler_data.get("result_backend", cls.result_backend),
            train_queue=scheduler_data.get("train_queue", cls.train_queue),
            optimize_queue=scheduler_data.get("optimize_queue", cls.optimize_queue),
            task_soft_time_limit=int(scheduler_data.get("task_soft_time_limit", cls.task_soft_time_limit)),
            task_time_limit=int(scheduler_data.get("task_time_limit", cls.task_time_limit)),
            worker_concurrency=int(scheduler_data.get("worker_concurrency", cls.worker_concurrency)),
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

