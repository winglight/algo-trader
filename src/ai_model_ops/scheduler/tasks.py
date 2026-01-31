"""Celery task implementations for AI Model Ops jobs."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping

from celery import shared_task

from src.ai_model_ops import dependencies, schemas
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.pipelines import (
    HyperparameterPipeline,
    HyperparameterSearchResult,
    TrainingPipeline,
)
from src.ai_model_ops.runtime.training_runner import TrainingResult
from src.ai_model_ops.data_sources import HistoricalDataResolver, MarketDataSourceSettings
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


@shared_task(name="ai_model_ops.run_training_job")
def run_training_job(job_id: str, request: Mapping[str, object]) -> Mapping[str, object]:
    """Entry point for executing a training job."""

    pipeline = _build_training_pipeline()
    payload = dict(request)
    data_settings = MarketDataSourceSettings.from_environment()
    if data_settings.enabled:
        try:
            model_request = schemas.TrainingJobRequest.model_validate(payload)
        except Exception:  # pragma: no cover - defensive guard for malformed payloads
            model_request = None
        if model_request is not None and not model_request.train_records:
            resolver = HistoricalDataResolver(data_settings)
            model_request, _ = resolver.populate_request(model_request)
            payload = model_request.model_dump()

    result = pipeline.run(job_id, payload)
    return {
        "job_id": result.job_id,
        "job_type": result.job_type,
        "stage_outputs": dict(result.stage_outputs),
    }


@shared_task(name="ai_model_ops.run_optimize_job")
def run_optimize_job(job_id: str, request: Mapping[str, object]) -> Mapping[str, object]:
    """Entry point for executing a hyper-parameter optimization job."""

    training_pipeline = _build_training_pipeline()
    pipeline = _build_hyperparam_pipeline(training_pipeline)
    result = pipeline.run(job_id, request)
    return result.to_mapping()
