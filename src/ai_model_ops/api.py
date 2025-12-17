"""FastAPI router for the AI Model Ops service."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse

from . import schemas
from .dependencies import (
    EventPublisherDependency,
    ModelCatalogError,
    ModelCatalogServiceDependency,
    ModelRegistryDependency,
    NewsActivationBridgeDependency,
    NewsCatalogDependency,
    ProtectedTemplateError,
    ResourceTemplateRepositoryDependency,
    SchedulerDependency,
    SettingsDependency,
    TemplateAlreadyExistsError,
    TemplateNotFoundError,
)
from .data_sources import HistoricalDataResolver, MarketDataSourceSettings
from .metrics import CONTENT_TYPE_LATEST, collect_metrics, snapshot_gpu_utilisation
from .dependencies import AiModelOpsSettings

router = APIRouter(prefix="/ai-model-ops", tags=["AI Model Ops"])


_DATASET_SPLITS: dict[str, schemas.CachedDatasetSplit] = {}
_FEATURE_PREVIEWS: dict[str, list[schemas.FeatureStatistic]] = {}
_SYNTHETIC_DATASET_ENABLED = False


def _reset_dataset_state() -> None:
    """Reset cached dataset metadata for test isolation."""

    _DATASET_SPLITS.clear()
    _FEATURE_PREVIEWS.clear()
    global _SYNTHETIC_DATASET_ENABLED
    _SYNTHETIC_DATASET_ENABLED = False


def _ensure_default_dataset(settings: "AiModelOpsSettings") -> None:
    """Populate placeholder dataset metadata when none has been generated."""

    if _DATASET_SPLITS:
        return

    now = datetime.now(UTC)
    default_features = [
        "open",
        "high",
        "low",
        "close",
        "volume",
        "base_return_rate",
        "return_rate",
        "news_sentiment",
        "news_signal",
        "news_confidence",
        "news_weight_applied",
        "news_enabled",
        "fusion_strategy",
        "news_model_version",
    ]
    split_id = f"{settings.data.default_symbol.lower()}-{settings.data.default_interval}"
    start_at = now - timedelta(minutes=settings.data.sequence_length)
    summary = schemas.CachedDatasetSplit(
        id=split_id,
        symbol=settings.data.default_symbol,
        interval=settings.data.default_interval,
        split="train",
        lookback=settings.data.sequence_length,
        synthetic=False,
        lookback_window=f"{settings.data.sequence_length} bars",
        created_at=now,
        rows=settings.data.sequence_length,
        feature_count=len(default_features),
        start_at=start_at,
        end_at=now,
        features=default_features,
    )
    _DATASET_SPLITS[summary.id] = summary
    _FEATURE_PREVIEWS[summary.id] = _generate_feature_statistics(summary.rows, summary.synthetic)


def _generate_feature_statistics(
    row_count: int, synthetic: bool
) -> list[schemas.FeatureStatistic]:
    """Return placeholder feature statistics for cached dataset splits."""

    base = max(row_count, 1)
    statistics = [
        schemas.FeatureStatistic(
            feature="close",
            mean=0.0,
            std=1.2,
            min=-3.0,
            max=3.0,
        ),
        schemas.FeatureStatistic(
            feature="volume",
            mean=float(base) * 0.75,
            std=float(base) * 0.2,
            min=0.0,
            max=float(base),
        ),
        schemas.FeatureStatistic(
            feature="signal_strength",
            mean=0.48,
            std=0.1,
            min=0.1,
            max=0.9,
            missing_ratio=0.02,
        ),
    ]
    if synthetic:
        statistics.append(
            schemas.FeatureStatistic(
                feature="gap_fill_ratio",
                mean=0.12,
                std=0.03,
                min=0.05,
                max=0.2,
                missing_ratio=0.0,
            )
        )
    return statistics


def _register_dataset_split(
    payload: schemas.DatasetSplitCreateRequest,
) -> schemas.CachedDatasetSplit:
    """Record metadata for a generated dataset split."""

    created_at = datetime.now(UTC)
    start_at = created_at - timedelta(minutes=payload.lookback)
    default_features = [
        "open",
        "high",
        "low",
        "close",
        "volume",
        "base_return_rate",
        "return_rate",
        "news_sentiment",
        "news_signal",
        "news_confidence",
        "news_weight_applied",
        "news_enabled",
        "fusion_strategy",
        "news_model_version",
    ]
    identifier = f"{payload.symbol.lower()}-{payload.interval}"
    if payload.synthetic:
        default_features.append("gap_fill_ratio")
    summary = schemas.CachedDatasetSplit(
        id=identifier,
        symbol=payload.symbol,
        interval=payload.interval,
        split=payload.split,
        lookback=payload.lookback,
        synthetic=payload.synthetic,
        lookback_window=f"{payload.lookback} bars",
        created_at=created_at,
        rows=payload.lookback,
        feature_count=len(default_features),
        start_at=start_at,
        end_at=created_at,
        features=default_features,
    )
    _DATASET_SPLITS[summary.id] = summary
    _FEATURE_PREVIEWS[summary.id] = _generate_feature_statistics(payload.lookback, payload.synthetic)
    return summary


def _normalise_stage_status(raw_status: object) -> str:
    mapping = {
        "accepted": "completed",
        "completed": "completed",
        "done": "completed",
        "running": "running",
        "in_progress": "running",
        "failed": "failed",
        "error": "failed",
        "pending": "pending",
        "queued": "pending",
    }
    if isinstance(raw_status, str):
        lowered = raw_status.lower()
        return mapping.get(lowered, "pending")
    return "pending"


def _normalise_job_type(raw_type: object) -> str:
    if isinstance(raw_type, str) and raw_type.lower() == "optimize":
        return "optimize"
    return "train"


def _extract_stage_metrics(payload: Mapping[str, Any]) -> list[schemas.StageMetric]:
    metrics: list[schemas.StageMetric] = []
    excluded = {"job_id", "stage", "status", "job_type", "timestamp"}
    for key, value in payload.items():
        if key in excluded:
            continue
        if isinstance(value, (int, float)):
            metrics.append(schemas.StageMetric(name=key, value=float(value)))
        elif isinstance(value, Mapping):
            for inner_key, inner_value in value.items():
                if isinstance(inner_key, str) and isinstance(inner_value, (int, float)):
                    metrics.append(
                        schemas.StageMetric(
                            name=f"{key}:{inner_key}",
                            value=float(inner_value),
                        )
                    )
    return metrics


def _normalise_job_name(job: Mapping[str, Any]) -> str:
    detail = job.get("request")
    if not isinstance(detail, Mapping):
        detail = {}

    name = detail.get("name")
    if isinstance(name, str) and name.strip():
        base = name.strip()
    else:
        symbol = detail.get("symbol")
        timeframe = detail.get("timeframe")
        if isinstance(symbol, str) and isinstance(timeframe, str):
            base = f"{symbol} · {timeframe}"
        elif isinstance(symbol, str):
            base = symbol
        else:
            base = str(job.get("type", "job")).replace("_", " ").title()
    job_id = str(job.get("id", ""))
    if job_id:
        suffix = job_id[:8]
        return f"{base} ({suffix})"
    return base


def _derive_job_status(stages: Iterable[schemas.StageProgress]) -> str:
    seen = list(stages)
    if any(stage.status == "failed" for stage in seen):
        return "failed"
    if any(stage.status == "running" for stage in seen):
        return "running"
    if seen and all(stage.status == "completed" for stage in seen):
        return "completed"
    return "pending"


def _build_experiment_snapshot(
    job: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
) -> schemas.ExperimentProgress:
    ordered: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for event in events:
        stage = str(event.get("stage") or "stage")
        entry = ordered.setdefault(
            stage,
            {
                "stage": stage,
                "status": "pending",
                "metrics": [],
                "updated_at": None,
            },
        )
        entry["status"] = _normalise_stage_status(event.get("status"))
        entry["metrics"] = _extract_stage_metrics(event)
        entry["updated_at"] = _parse_timestamp(event.get("timestamp")) or datetime.now(UTC)

    stage_progress = [
        schemas.StageProgress(
            stage=payload["stage"],
            status=payload["status"],
            metrics=list(payload["metrics"]),
            updated_at=payload.get("updated_at"),
        )
        for payload in ordered.values()
    ]

    job_status = _derive_job_status(stage_progress)
    submitted_at = _parse_timestamp(job.get("submitted_at"))
    return schemas.ExperimentProgress(
        id=str(job.get("id")),
        job_name=_normalise_job_name(job),
        job_type=_normalise_job_type(job.get("type")),
        status=job_status,
        stages=stage_progress,
        submitted_at=submitted_at,
    )


def _collect_experiment_progress(
    scheduler,
    publisher,
    settings,
) -> dict[str, schemas.ExperimentProgress]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in publisher.iter_events(settings.progress_channel):
        payload = event.payload
        job_id = payload.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            continue
        grouped[job_id].append(dict(payload))

    snapshots: dict[str, schemas.ExperimentProgress] = {}
    for job in scheduler.iter_jobs():
        job_id = str(job.get("id"))
        if not job_id:
            continue
        events = grouped.get(job_id, [])
        snapshots[job_id] = _build_experiment_snapshot(job, events)
    return snapshots


def _build_dashboard_jobs(
    snapshots: Mapping[str, schemas.ExperimentProgress]
) -> list[schemas.DashboardJobSummary]:
    jobs: list[schemas.DashboardJobSummary] = []
    for snapshot in snapshots.values():
        status_map = {
            "pending": "queued",
            "running": "running",
            "completed": "succeeded",
            "failed": "failed",
        }
        jobs.append(
            schemas.DashboardJobSummary(
                id=snapshot.id,
                name=snapshot.job_name,
                status=status_map.get(snapshot.status, "queued"),
                updated_at=snapshot.submitted_at or datetime.now(UTC),
            )
        )
    jobs.sort(key=lambda item: item.updated_at, reverse=True)
    return jobs


def _resolve_fusion_configuration(
    fusion: schemas.FusionConfig,
    *,
    catalog,
    settings,
    auto_assign_default: bool = True,
) -> schemas.FusionConfig:
    """Validate the requested news model selection and apply defaults."""

    defaults = settings.integration.fusion
    if fusion.is_default():
        update_payload = {
            "enable_news_features": defaults.enabled,
            "strategy": defaults.strategy,
            "confidence_threshold": defaults.confidence_threshold,
            "news_weight": defaults.news_weight,
        }
        if defaults.news_model_version:
            update_payload["news_model_version"] = defaults.news_model_version
        fusion = fusion.model_copy(update=update_payload)

    news_version = fusion.news_model_version
    if fusion.enable_news_features:
        if news_version:
            if not catalog.has(news_version):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Requested news model version is not registered.",
                )
        elif auto_assign_default:
            active_version = catalog.active_version
            if active_version:
                return fusion.model_copy(update={"news_model_version": active_version})
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="News fusion is enabled but no active news model version is available.",
            )
    elif news_version:
        # Fusion disabled but version provided – normalise to None.
        return fusion.model_copy(update={"news_model_version": None})
    return fusion


@router.post(
    "/train_jobs",
    response_model=schemas.JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_training_job(
    payload: schemas.TrainingJobRequest,
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.JobAcceptedResponse:
    """Submit a training job to the AI Model Ops scheduler."""

    fusion = _resolve_fusion_configuration(
        payload.fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=True,
    )
    if fusion is not payload.fusion:
        payload = payload.model_copy(update={"fusion": fusion})

    resource_template = payload.resource_template or settings.default_resource_template
    payload = payload.model_copy(update={"resource_template": resource_template})

    data_settings = MarketDataSourceSettings.from_environment()
    if data_settings.enabled and not payload.train_records:
        resolver = HistoricalDataResolver(data_settings)
        payload, _ = resolver.populate_request(payload)

    job_id = scheduler.submit_training_job(payload)

    publisher.publish(
        settings.result_channel,
        {
            "job_id": job_id,
            "type": schemas.JobType.TRAINING.value,
            "accepted_at": datetime.now(UTC).isoformat(),
        },
    )
    return schemas.JobAcceptedResponse(job_id=job_id)


@router.post(
    "/optimize_jobs",
    response_model=schemas.JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_optimize_job(
    payload: schemas.OptimizeJobRequest,
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.JobAcceptedResponse:
    """Submit an optimization job to the scheduler."""

    fusion = _resolve_fusion_configuration(
        payload.fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=False,
    )
    if fusion is not payload.fusion:
        payload = payload.model_copy(update={"fusion": fusion})

    job_id = scheduler.submit_optimize_job(payload)
    publisher.publish(
        settings.result_channel,
        {
            "job_id": job_id,
            "type": schemas.JobType.OPTIMIZE.value,
            "accepted_at": datetime.now(UTC).isoformat(),
        },
    )
    return schemas.JobAcceptedResponse(job_id=job_id)


@router.get("/jobs/{job_id}", response_model=schemas.JobStatusResponse)
def get_job(job_id: str, scheduler=SchedulerDependency) -> schemas.JobStatusResponse:
    """Retrieve information about a submitted job."""

    job = scheduler.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")

    detail: Mapping[str, object] | None = job.get("request")
    return schemas.JobStatusResponse(
        job_id=job["id"],
        status=job["status"],
        job_type=schemas.JobType(job["type"]),
        detail=dict(detail) if detail is not None else None,
    )


@router.post(
    "/models/{model_name}/{model_version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_model(
    model_name: str,
    model_version: str,
    payload: schemas.ActivateModelRequest,
    registry=ModelRegistryDependency,
    publisher=EventPublisherDependency,
    settings=SettingsDependency,
) -> Response:
    """Activate the specified model version."""

    registry.activate_model(
        model_name, model_version, metadata=payload.model_dump(exclude_none=True)
    )
    publisher.publish(
        settings.result_channel,
        {
            "model": model_name,
            "version": model_version,
            "status": "activated",
            "reason": payload.reason,
        },
    )
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.get("/model_catalog", response_model=schemas.ModelCatalogResponse)
def list_model_catalog(
    supported: bool | None = Query(
        default=None,
        description="When true only models marked as supported are returned.",
    ),
    service=ModelCatalogServiceDependency,
) -> schemas.ModelCatalogResponse:
    """Return catalogued models combining configuration and registry metadata."""

    try:
        if supported is True:
            response = service.list_supported_models()
        else:
            response = service.list_models()
    except ModelCatalogError as exc:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc
    return response


@router.get("/models", response_model=schemas.ModelRegistryResponse)
def list_models(registry=ModelRegistryDependency) -> schemas.ModelRegistryResponse:
    """List registered models and their latest versions."""

    entries: list[schemas.ModelSummary] = []
    for model in registry.list_models():
        summary = schemas.ModelSummary.model_validate(model)
        if not summary.display_name and summary.name:
            summary = summary.model_copy(
                update={"display_name": summary.name.replace("_", " ").title()}
            )
        entries.append(summary)
    return schemas.ModelRegistryResponse(models=entries)


@router.get(
    "/experiments/progress",
    response_model=schemas.ExperimentProgressResponse,
)
def list_experiment_progress(
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
) -> schemas.ExperimentProgressResponse:
    """Return aggregated experiment progress history."""

    snapshots = _collect_experiment_progress(scheduler, publisher, settings)
    experiments = sorted(
        snapshots.values(),
        key=lambda item: item.submitted_at or datetime.fromtimestamp(0, tz=UTC),
        reverse=True,
    )
    return schemas.ExperimentProgressResponse(experiments=list(experiments))


@router.get("/experiments/events")
async def stream_experiment_events(
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
):
    """Stream experiment progress updates as server sent events."""

    async def event_source():
        index = 0
        channel = settings.progress_channel
        try:
            while True:
                events = tuple(publisher.iter_events(channel))
                while index < len(events):
                    event = events[index]
                    index += 1
                    job_id = event.payload.get("job_id")
                    if not isinstance(job_id, str) or not job_id:
                        continue
                    snapshots = _collect_experiment_progress(scheduler, publisher, settings)
                    snapshot = snapshots.get(job_id)
                    if snapshot is None:
                        continue
                    data = snapshot.model_dump(mode="json", by_alias=True)
                    yield f"data: {json.dumps(data)}\n\n"
                await asyncio.sleep(1)
        except asyncio.CancelledError:  # pragma: no cover - cancellation triggered by client disconnect
            return

    return StreamingResponse(event_source(), media_type="text/event-stream")


@router.get(
    "/fusion/defaults",
    response_model=schemas.FusionDefaultsResponse,
)
def get_fusion_defaults(settings=SettingsDependency) -> schemas.FusionDefaultsResponse:
    """Return fusion defaults and synthetic controls for the UI."""

    fusion_defaults = settings.integration.fusion
    horizon = "24h"
    window = f"{settings.data.default_interval} × 4"
    lookback = f"{settings.data.sequence_length} rows"
    defaults = schemas.FusionDefaultsSummary(
        horizon=horizon,
        lookback=lookback,
        fusion_strategy=fusion_defaults.strategy.value,
        window=window,
    )
    synthetic = schemas.SyntheticControlSettings(
        max_rows=settings.data.sequence_length * 2,
        noise_level=0.05,
        seasonal_resample="1d",
    )
    return schemas.FusionDefaultsResponse(defaults=defaults, synthetic=synthetic)


@router.get(
    "/resources/templates",
    response_model=schemas.ResourceTemplateListResponse,
)
def list_resource_templates(
    repository=ResourceTemplateRepositoryDependency,
) -> schemas.ResourceTemplateListResponse:
    """Return resource templates configured for job configuration."""

    templates = repository.list_templates()
    return schemas.ResourceTemplateListResponse(templates=templates)


@router.post(
    "/resources/templates",
    status_code=status.HTTP_201_CREATED,
    response_model=schemas.ResourceTemplate,
)
def create_resource_template(
    payload: schemas.ResourceTemplateCreate,
    response: Response,
    repository=ResourceTemplateRepositoryDependency,
) -> schemas.ResourceTemplate:
    """Create a new resource template and persist it to the repository."""

    try:
        template = repository.create(payload)
    except TemplateAlreadyExistsError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Resource template '{exc.args[0]}' already exists"
        ) from exc
    response.headers["Location"] = f"/ai-model-ops/resources/templates/{template.id}"
    return template


@router.put(
    "/resources/templates/{template_id}",
    response_model=schemas.ResourceTemplate,
)
def update_resource_template(
    template_id: str,
    payload: schemas.ResourceTemplateUpdate,
    repository=ResourceTemplateRepositoryDependency,
) -> schemas.ResourceTemplate:
    """Update the resource template identified by ``template_id``."""

    update_payload = payload.model_dump(exclude_none=True, exclude_unset=True)
    if not update_payload:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No changes supplied for update")
    try:
        return repository.update(template_id, payload)
    except TemplateNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource template not found") from exc


@router.delete(
    "/resources/templates/{template_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_resource_template(
    template_id: str,
    repository=ResourceTemplateRepositoryDependency,
) -> Response:
    """Delete ``template_id`` from the repository."""

    try:
        repository.delete(template_id)
    except TemplateNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Resource template not found") from exc
    except ProtectedTemplateError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Cannot remove the default resource template configured for the service",
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/datasets/splits",
    response_model=schemas.CachedDatasetSplitResponse,
)
def list_cached_splits(settings=SettingsDependency) -> schemas.CachedDatasetSplitResponse:
    """Return cached dataset splits known to the service."""

    _ensure_default_dataset(settings)
    splits = sorted(
        _DATASET_SPLITS.values(),
        key=lambda entry: entry.created_at,
        reverse=True,
    )
    return schemas.CachedDatasetSplitResponse(
        splits=list(splits),
        synthetic_enabled=_SYNTHETIC_DATASET_ENABLED,
        defaults=schemas.DatasetDefaults(
            cache_path=settings.data.cache_path,
            default_symbol=settings.data.default_symbol,
            default_interval=settings.data.default_interval,
            sequence_length=settings.data.sequence_length,
        ),
    )


@router.get("/datasets/synthetic")
def get_synthetic_state() -> Mapping[str, bool]:
    """Return the current synthetic dataset toggle state."""

    return {"syntheticEnabled": _SYNTHETIC_DATASET_ENABLED}


@router.get(
    "/datasets/splits/{split_id}/features",
    response_model=schemas.FeaturePreviewResponse,
)
def get_split_features(split_id: str, settings=SettingsDependency) -> schemas.FeaturePreviewResponse:
    """Return placeholder feature statistics for a cached split."""

    _ensure_default_dataset(settings)
    statistics = _FEATURE_PREVIEWS.get(split_id)
    summary = _DATASET_SPLITS.get(split_id)
    if summary is None:
        summary = schemas.CachedDatasetSplit(
            id=split_id,
            symbol=settings.data.default_symbol,
            interval=settings.data.default_interval,
            split="train",
            lookback=settings.data.sequence_length,
            synthetic=False,
            lookback_window="256 bars",
            created_at=datetime.now(UTC),
            rows=settings.data.sequence_length,
            feature_count=max(8, settings.data.sequence_length // 4),
        )
        _DATASET_SPLITS.setdefault(split_id, summary)
    if statistics is None:
        statistics = _generate_feature_statistics(summary.rows, summary.synthetic)
        _FEATURE_PREVIEWS[split_id] = statistics
    warnings: list[str] = []
    if not statistics:
        warnings.append("No features available for the selected split.")
    return schemas.FeaturePreviewResponse(
        statistics=list(statistics),
        warnings=warnings,
        split=summary.split,
        symbol=summary.symbol,
        interval=summary.interval,
        lookback=summary.lookback,
        synthetic=summary.synthetic,
    )


@router.post("/datasets/synthetic")
def toggle_synthetic(payload: schemas.SyntheticToggleRequest) -> Mapping[str, bool]:
    """Toggle synthetic dataset generation controls."""

    global _SYNTHETIC_DATASET_ENABLED
    _SYNTHETIC_DATASET_ENABLED = bool(payload.enabled)
    return {"syntheticEnabled": _SYNTHETIC_DATASET_ENABLED}


@router.post(
    "/datasets/splits",
    response_model=schemas.CachedDatasetSplit,
    status_code=status.HTTP_201_CREATED,
)
def create_dataset_split(
    payload: schemas.DatasetSplitCreateRequest,
    settings=SettingsDependency,
) -> schemas.CachedDatasetSplit:
    """Record a cached dataset split generated from local data."""

    _ensure_default_dataset(settings)
    summary = _register_dataset_split(payload)
    return summary


@router.get(
    "/metrics/structured",
    response_model=schemas.StructuredMetricsResponse,
)
def get_structured_metrics(
    settings=SettingsDependency,
    publisher=EventPublisherDependency,
) -> schemas.StructuredMetricsResponse:
    """Return structured observability metrics for dashboard visualisations."""

    durations: dict[str, list[schemas.MetricPoint]] = defaultdict(list)
    failures: dict[str, list[schemas.MetricPoint]] = defaultdict(list)
    artifacts: list[schemas.ArtifactSummary] = []

    for event in publisher.iter_events(settings.result_channel):
        payload = event.payload
        job_type = _normalise_job_type(payload.get("job_type"))
        timestamp = _parse_timestamp(
            payload.get("timestamp")
            or payload.get("completed_at")
            or payload.get("accepted_at")
        ) or datetime.now(UTC)
        result = payload.get("result")
        if isinstance(result, Mapping):
            duration = result.get("duration_seconds") or result.get("duration")
            if isinstance(duration, (int, float)):
                durations[job_type].append(
                    schemas.MetricPoint(timestamp=timestamp, value=float(duration))
                )
            artefact_entries = result.get("artifacts") or result.get("artefacts")
            if isinstance(artefact_entries, Iterable):
                for entry in artefact_entries:
                    if not isinstance(entry, Mapping):
                        continue
                    name = entry.get("name") or entry.get("id")
                    path = entry.get("path") or entry.get("uri")
                    size = entry.get("size")
                    if isinstance(name, str) and isinstance(path, str):
                        artifacts.append(
                            schemas.ArtifactSummary(
                                name=name,
                                path=path,
                                size=int(size) if isinstance(size, (int, float)) else None,
                            )
                        )
        status_value = str(payload.get("status", "")).lower()
        if status_value in {"failed", "error"}:
            failures[job_type].append(
                schemas.MetricPoint(timestamp=timestamp, value=1.0)
            )

    duration_series = [
        schemas.TrendSeries(label=f"{job_type.title()} jobs", points=points)
        for job_type, points in durations.items()
    ]
    failure_series = [
        schemas.TrendSeries(label=f"{job_type.title()} jobs", points=points)
        for job_type, points in failures.items()
    ]
    if not artifacts:
        artifact_root = Path(settings.artifact_base_path)
        artifacts = [
            schemas.ArtifactSummary(
                name="Model checkpoint",
                path=str(artifact_root / "trend" / "latest.ckpt"),
            )
        ]

    return schemas.StructuredMetricsResponse(
        durations=duration_series,
        failures=failure_series,
        artifacts=artifacts,
    )


@router.get("/jobs", response_model=schemas.DashboardJobListResponse)
def list_jobs(
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
) -> schemas.DashboardJobListResponse:
    """Return lightweight job summaries for the overview dashboard."""

    snapshots = _collect_experiment_progress(scheduler, publisher, settings)
    jobs = _build_dashboard_jobs(snapshots)
    return schemas.DashboardJobListResponse(jobs=jobs)


@router.get("/registry", response_model=schemas.RegistryOverviewResponse)
def list_registry_entries(
    registry=ModelRegistryDependency,
) -> schemas.RegistryOverviewResponse:
    """Return placeholder registry entries for the dashboard overview."""

    entries: list[schemas.RegistryEntrySummary] = []
    for model in registry.list_models():
        summary = schemas.ModelSummary.model_validate(model)
        if summary.latest_version:
            entries.append(
                schemas.RegistryEntrySummary(
                    id=f"{summary.name}:{summary.latest_version}",
                    name=summary.display_name or summary.name,
                    version=str(summary.latest_version),
                    owner="model-ops",
                    status="active",
                )
            )
    if not entries:
        entries.append(
            schemas.RegistryEntrySummary(
                id="trend-probability:v0",
                name="Trend Probability",
                version="0",
                owner="model-ops",
                status="beta",
            )
        )
    entries.sort(key=lambda entry: entry.name)
    return schemas.RegistryOverviewResponse(registry=entries)


def _parse_timestamp(value: object) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:  # pragma: no cover - defensive branch
            return None
    return None


def _coerce_numeric_mapping(value: object) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    metrics: dict[str, float] = {}
    for key, raw in value.items():
        if isinstance(key, str) and isinstance(raw, (int, float)):
            metrics[key] = float(raw)
    return metrics


def _to_optional_mapping(value: object) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _normalise_model_version_entry(entry: object) -> Optional[schemas.ModelVersionSummary]:
    version: Optional[str] = None
    metrics_source: object = {}
    job_id: Optional[str] = None
    metadata_source: object = None

    if isinstance(entry, Mapping):
        version_value = entry.get("version")
        if isinstance(version_value, str) and version_value:
            version = version_value
        metrics_source = entry.get("metrics", {})
        job_value = entry.get("job_id") or entry.get("jobId")
        if isinstance(job_value, str) and job_value:
            job_id = job_value
        metadata_source = entry.get("metadata")
    else:
        version_value = getattr(entry, "version", None)
        if isinstance(version_value, str) and version_value:
            version = version_value
        metrics_source = getattr(entry, "metrics", {})
        job_value = getattr(entry, "job_id", None)
        if isinstance(job_value, str) and job_value:
            job_id = job_value
        metadata_source = getattr(entry, "metadata", None)

    if not version:
        return None

    metrics = _coerce_numeric_mapping(metrics_source)
    metadata = _to_optional_mapping(metadata_source)
    return schemas.ModelVersionSummary(
        version=version,
        metrics=metrics,
        job_id=job_id,
        metadata=metadata,
    )


@router.get("/overview", response_model=schemas.AiModelOpsOverviewResponse)
def get_overview(
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    registry=ModelRegistryDependency,
    publisher=EventPublisherDependency,
    catalog=NewsCatalogDependency,
) -> schemas.AiModelOpsOverviewResponse:
    """Return an aggregated snapshot for the dashboard overview."""

    fusion_defaults = settings.integration.fusion
    news_version = fusion_defaults.news_model_version or catalog.active_version
    fusion_overview = schemas.FusionOverview(
        enabled=fusion_defaults.enabled,
        strategy=fusion_defaults.strategy,
        confidence_threshold=fusion_defaults.confidence_threshold,
        news_weight=fusion_defaults.news_weight,
        news_model_version=news_version,
    )

    recent_jobs: list[schemas.JobOverviewSummary] = []
    for job in scheduler.iter_jobs():
        detail = job.get("request", {})
        submitted_at = job.get("submitted_at")
        if submitted_at is not None and not isinstance(submitted_at, datetime):
            submitted_at = _parse_timestamp(submitted_at)
        try:
            job_type = schemas.JobType(job.get("type", schemas.JobType.TRAINING.value))
        except ValueError:  # pragma: no cover - defensive branch
            job_type = schemas.JobType.TRAINING
        recent_jobs.append(
            schemas.JobOverviewSummary(
                job_id=str(job.get("id")),
                job_type=job_type,
                status=str(job.get("status", "unknown")),
                submitted_at=submitted_at,
                symbol=detail.get("symbol"),
                timeframe=detail.get("timeframe"),
            )
        )
        if len(recent_jobs) >= 5:
            break

    recent_results: list[schemas.JobResultSummary] = []
    seen = 0
    for event in reversed(tuple(publisher.iter_events(settings.result_channel))):
        payload = event.payload
        job_id = payload.get("job_id")
        if not job_id:
            continue
        status_value = str(payload.get("status", "unknown"))
        try:
            job_type = schemas.JobType(payload.get("job_type", schemas.JobType.TRAINING.value))
        except ValueError:  # pragma: no cover - defensive branch
            job_type = schemas.JobType.TRAINING

        metrics_payload = payload.get("result")
        metrics: dict[str, float] = {}
        if isinstance(metrics_payload, Mapping):
            for key, value in metrics_payload.items():
                if isinstance(value, (int, float)):
                    metrics[key] = float(value)

        timestamp = _parse_timestamp(
            payload.get("timestamp") or payload.get("completed_at") or payload.get("accepted_at")
        )

        recent_results.append(
            schemas.JobResultSummary(
                job_id=str(job_id),
                job_type=job_type,
                status=status_value,
                timestamp=timestamp,
                metrics=metrics,
            )
        )
        seen += 1
        if seen >= 5:
            break
    recent_results.reverse()

    active_model: Optional[schemas.ActivationOverview] = None
    activation_record = registry.latest_activation(settings.registry.model_name)
    metrics_for_activation: dict[str, float] = {}
    for result in reversed(recent_results):
        if result.metrics:
            metrics_for_activation = result.metrics
            break
    if activation_record is not None:
        active_model = schemas.ActivationOverview(
            model_name=activation_record.model_name,
            version=activation_record.version,
            activated_at=activation_record.activated_at,
            reason=activation_record.reason,
            metrics=metrics_for_activation,
            news_model_version=news_version,
        )

    gpu_snapshot = snapshot_gpu_utilisation()

    return schemas.AiModelOpsOverviewResponse(
        model_name=settings.registry.model_name,
        fusion=fusion_overview,
        active_model=active_model,
        recent_jobs=recent_jobs,
        recent_results=recent_results,
        gpu_utilisation=gpu_snapshot,
    )


@router.get(
    "/models/{model_name}/versions",
    response_model=schemas.ModelVersionListResponse,
)
def list_model_versions(
    model_name: str,
    registry=ModelRegistryDependency,
) -> schemas.ModelVersionListResponse:
    """Return registered versions for the specified model."""

    try:
        entries = registry.list_versions(model_name)
    except AttributeError:  # pragma: no cover - defensive guard for legacy dependencies
        entries = []

    summaries: list[schemas.ModelVersionSummary] = []
    for entry in entries:
        summary = _normalise_model_version_entry(entry)
        if summary is not None:
            summaries.append(summary)
    return schemas.ModelVersionListResponse(versions=summaries)


@router.get("/metrics", include_in_schema=False)
def metrics_endpoint() -> Response:
    """Expose Prometheus metrics for the AI Model Ops service."""

    payload = collect_metrics()
    return Response(content=payload, media_type=CONTENT_TYPE_LATEST)


@router.post(
    "/news-models/register",
    response_model=schemas.NewsModelRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_news_model(
    payload: schemas.NewsModelRegistrationRequest,
    *,
    catalog=NewsCatalogDependency,
    settings=SettingsDependency,
) -> schemas.NewsModelRegistrationResponse:
    """Register metadata for a news sentiment model version."""

    metadata = payload.metadata
    latency = metadata.latency_ms
    if latency is None:
        latency = settings.news_integration.default_latency_ms
    label = settings.news_integration.label_template.format(
        version=payload.version,
        score_min=metadata.score_min,
        score_max=metadata.score_max,
        embedding_dimension=metadata.embedding_dimension,
    )
    record = catalog.register(
        payload.version,
        label=label,
        latency_ms=int(latency) if latency is not None else None,
        metadata=metadata.model_dump(),
        metrics=payload.metrics,
        artifact_path=payload.artifact_path,
    )
    is_active = catalog.active_version == record.version
    return schemas.NewsModelRegistrationResponse(model_id=record.id, version=record.version, active=is_active)


@router.get("/news-models", response_model=schemas.NewsModelListResponse)
def list_news_models(catalog=NewsCatalogDependency) -> schemas.NewsModelListResponse:
    """Return a catalog of registered news sentiment models."""

    summaries = [schemas.NewsModelSummary.model_validate(entry) for entry in catalog.as_summary()]
    return schemas.NewsModelListResponse(models=summaries, active_version=catalog.active_version)


@router.post(
    "/news-models/{version}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_news_model_version(
    version: str,
    bridge=NewsActivationBridgeDependency,
) -> Response:
    """Mark a news sentiment model version as the active selection for fusion defaults."""

    try:
        bridge.mark_active(version)
    except KeyError as exc:  # pragma: no cover - defensive branch
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/fusion-providers/register",
    response_model=schemas.FusionProviderRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_fusion_provider(
    payload: schemas.FusionProviderRegistrationRequest,
    *,
    catalog=NewsCatalogDependency,
) -> schemas.FusionProviderRegistrationResponse:
    """Register configuration metadata for an external fusion provider."""

    record = catalog.register_provider(
        payload.provider_id,
        name=payload.name,
        provider_type=payload.provider_type,
        metadata=payload.metadata,
        description=payload.description,
    )
    return schemas.FusionProviderRegistrationResponse(
        provider_id=record.provider_id,
        active=record.active,
    )


@router.get(
    "/fusion-providers",
    response_model=schemas.FusionProviderListResponse,
)
def list_fusion_providers(
    catalog=NewsCatalogDependency,
) -> schemas.FusionProviderListResponse:
    """List registered fusion providers along with activation state."""

    providers = [
        schemas.FusionProviderSummary(
            provider_id=record.provider_id,
            name=record.name,
            provider_type=record.provider_type,
            description=record.description,
            metadata=dict(record.metadata),
            active=record.active,
        )
        for record in catalog.list_providers()
    ]
    return schemas.FusionProviderListResponse(
        providers=providers,
        active_provider_id=catalog.active_provider_id,
    )


@router.post(
    "/fusion-providers/{provider_id}/activate",
    status_code=status.HTTP_202_ACCEPTED,
)
def activate_fusion_provider(
    provider_id: str,
    *,
    catalog=NewsCatalogDependency,
) -> Response:
    """Mark a fusion provider configuration as the active selection."""

    try:
        catalog.activate_provider(provider_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)


@router.post(
    "/news-models/activation-webhook",
    status_code=status.HTTP_202_ACCEPTED,
)
def news_activation_webhook(
    payload: schemas.NewsActivationWebhook,
    *,
    bridge=NewsActivationBridgeDependency,
    catalog=NewsCatalogDependency,
) -> Response:
    """Webhook keeping the catalog and fusion providers aligned with activations."""

    try:
        bridge.mark_active(payload.version)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"news model version {payload.version!r} not registered",
        ) from None
    if payload.provider_id:
        try:
            catalog.activate_provider(payload.provider_id)
        except KeyError:
            pass
    return Response(status_code=status.HTTP_202_ACCEPTED)
