"""Scheduler package for AI Model Ops."""

from __future__ import annotations

from typing import Any

from .config import SchedulerSettings

__all__ = [
    "SchedulerSettings",
    "run_training_job",
    "run_optimize_job",
]


def __getattr__(name: str) -> Any:
    if name == "run_training_job":
        from .tasks import run_training_job as _run_training_job
        return _run_training_job
    if name == "run_optimize_job":
        from .tasks import run_optimize_job as _run_optimize_job
        return _run_optimize_job
    raise AttributeError(f"module 'ai_model_ops.scheduler' has no attribute {name!r}")
