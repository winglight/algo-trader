"""Celery task implementations for AI Model Ops jobs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence
from uuid import uuid4

from celery import shared_task

from src.ai_model_ops import dependencies, schemas
from src.ai_model_ops.dataset_cache import infer_time_bounds
from src.ai_model_ops.feedback import (
    build_feedback_dataset,
    load_feedback_samples,
    prepare_feedback_training_split,
)
from src.ai_model_ops.metrics import record_model_performance
from src.ai_model_ops.scheduler.config import SchedulerSettings
from src.ai_model_ops.runtime.checkpoint import CheckpointManager
from src.ai_model_ops.runtime.event_publisher import StructuredEventPublisher
from src.ai_model_ops.pipelines import HyperparameterPipeline, TrainingPipeline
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


def _build_training_request(
    settings: dependencies.AiModelOpsSettings,
    scheduler_settings: SchedulerSettings,
    samples: Mapping[str, object] | Sequence[Mapping[str, object]] | None,
) -> Mapping[str, object]:
    now = datetime.now(UTC)
    sample_list: Sequence[Mapping[str, object]] = (
        samples if isinstance(samples, Sequence) else tuple()
    )
    start_at: datetime | None = None
    end_at: datetime | None = None
    if sample_list:
        start_at, end_at = infer_time_bounds(sample_list)
    if start_at is None:
        start_at = now - timedelta(days=scheduler_settings.training_window_days)
    if end_at is None:
        end_at = now

    train_records, validation_records = prepare_feedback_training_split(sample_list)
    data_fetch = {
        "source": "strategy_feedback",
        "records": len(sample_list),
        "updated_at": now.isoformat(),
    }
    payload = schemas.TrainingJobRequest(
        symbol=settings.data.default_symbol,
        timeframe=settings.data.default_interval,
        start_at=start_at,
        end_at=end_at,
        features=["feedback"],
        train_records=list(train_records) if train_records else None,
        validation_records=list(validation_records) if validation_records else None,
        data_fetch=data_fetch,
    )
    return payload.model_dump()


def _evaluate_activation(
    settings: dependencies.AiModelOpsSettings,
    scheduler_settings: SchedulerSettings,
    registry: TrendModelRegistry,
    publisher: StructuredEventPublisher,
    evaluation_stage: Mapping[str, object],
) -> Mapping[str, object]:
    model_name = settings.registry.model_name
    model_version = evaluation_stage.get("model_version")
    if not isinstance(model_version, str) or not model_version:
        return {"status": "skipped", "reason": "missing_model_version"}
    record_model_performance(model_name, model_version, {
        key: float(value)
        for key, value in evaluation_stage.items()
        if isinstance(value, (int, float))
    })
    metric_key = scheduler_settings.activation_metric
    new_score = _coerce_float(evaluation_stage.get(metric_key))
    active = registry.latest_activation(model_name)
    active_version = active.version if active is not None else None
    active_metrics: Mapping[str, float] = {}
    if active_version is not None:
        active_record = registry.get_version(model_name, active_version)
        if active_record is not None:
            active_metrics = active_record.metrics
    old_score = _coerce_float(active_metrics.get(metric_key)) if active_metrics else None
    if new_score is None:
        return {"status": "skipped", "reason": "missing_new_score"}
    delta = new_score - old_score if old_score is not None else None
    improved = old_score is None or (delta is not None and delta >= scheduler_settings.activation_min_delta)

    metadata = {
        "metric": metric_key,
        "new_score": new_score,
        "old_score": old_score,
        "min_delta": scheduler_settings.activation_min_delta,
    }

    if improved and scheduler_settings.auto_activate:
        activation = registry.activate_model(
            model_name,
            model_version,
            metadata={**metadata, "reason": "scheduled_training"},
        )
        payload = {
            "model": model_name,
            "version": model_version,
            "status": "activated",
            "reason": "scheduled_training",
            "activated_at": activation.activated_at.isoformat(),
            "metadata": activation.metadata,
        }
        publisher.publish(settings.result_channel, payload)
        publisher.publish(settings.activation_channel, payload)
        return {"status": "activated", "model_version": model_version, "metric": metric_key}
    if improved:
        recommendation = {
            "model": model_name,
            "version": model_version,
            "status": "activation_recommended",
            "reason": "scheduled_training",
            "metadata": metadata,
        }
        publisher.publish(settings.result_channel, recommendation)
        return {"status": "recommended", "model_version": model_version, "metric": metric_key}
    return {"status": "skipped", "reason": "no_improvement", "metric": metric_key}


def _coerce_float(value: object) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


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


@shared_task(name="ai_model_ops.run_scheduled_training")
def run_scheduled_training() -> Mapping[str, object]:
    """Periodic training workflow triggered by Celery beat."""

    settings = dependencies.get_settings()
    scheduler_settings = SchedulerSettings.from_config_file()
    event_publisher = _build_event_publisher()
    job_id = str(uuid4())

    feedback_result = None
    if scheduler_settings.feedback_batch_limit > 0:
        feedback_result = asyncio.run(
            build_feedback_dataset(settings, batch_limit=scheduler_settings.feedback_batch_limit)
        )
    cache_path = Path(settings.data.cache_path) / "feedback"
    samples = load_feedback_samples(cache_path, limit=scheduler_settings.feedback_sample_limit)
    request_payload = _build_training_request(settings, scheduler_settings, samples)

    pipeline = _build_training_pipeline()
    result = pipeline.run(job_id, request_payload)

    evaluation_stage = result.stage_outputs.get("evaluation", {})
    activation_status = _evaluate_activation(
        settings,
        scheduler_settings,
        TrendModelRegistry.from_settings(settings),
        event_publisher,
        evaluation_stage,
    )

    feedback_payload = None
    if feedback_result is not None:
        feedback_payload = {
            "cache_path": str(feedback_result.cache_path),
            "rows_added": feedback_result.rows_added,
            "total_rows": feedback_result.total_rows,
            "last_id": feedback_result.last_id,
            "updated_at": feedback_result.updated_at.isoformat(),
        }

    return {
        "job_id": result.job_id,
        "job_type": result.job_type,
        "stage_outputs": dict(result.stage_outputs),
        "feedback": feedback_payload,
        "activation": activation_status,
    }
