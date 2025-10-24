"""Celery task implementations for AI Model Ops jobs."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from .. import dependencies
from ..runtime.checkpoint import CheckpointManager
from ..runtime.event_publisher import StructuredEventPublisher
from ..pipelines import (
    HyperparameterPipeline,
    HyperparameterSearchResult,
    TrainingPipeline,
)
from ..runtime.training_runner import TrainingResult
from src.ai.trend_probability.registry import TrendModelRegistry


def _build_event_publisher() -> StructuredEventPublisher:
    settings = dependencies.get_settings()
    return StructuredEventPublisher(
        progress_channel=settings.progress_channel,
        result_channel=settings.result_channel,
        backend=dependencies.get_event_publisher().backend,
    )


def _build_checkpoint_manager() -> CheckpointManager:
    settings = dependencies.get_settings()
    return CheckpointManager(Path(settings.artifact_base_path))


def _build_training_pipeline() -> TrainingPipeline:
    settings = dependencies.get_settings()
    checkpoint_manager = _build_checkpoint_manager()
    event_publisher = _build_event_publisher()
    registry = TrendModelRegistry.from_settings(settings)
    return TrainingPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=event_publisher,
        registry=registry,
    )


def _build_hyperparam_pipeline(training_pipeline: TrainingPipeline) -> HyperparameterPipeline:
    settings = dependencies.get_settings()
    checkpoint_manager = _build_checkpoint_manager()
    event_publisher = _build_event_publisher()
    return HyperparameterPipeline(
        settings=settings,
        checkpoint_manager=checkpoint_manager,
        event_publisher=event_publisher,
        training_pipeline=training_pipeline,
    )


def run_training_job(job_id: str, request: Mapping[str, object]) -> TrainingResult:
    """Entry point for executing a training job."""

    pipeline = _build_training_pipeline()
    return pipeline.run(job_id, request)


def run_optimize_job(job_id: str, request: Mapping[str, object]) -> HyperparameterSearchResult:
    """Entry point for executing a hyper-parameter optimization job."""

    training_pipeline = _build_training_pipeline()
    pipeline = _build_hyperparam_pipeline(training_pipeline)
    return pipeline.run(job_id, request)

