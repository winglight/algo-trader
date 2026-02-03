"""FastAPI router for the AI Model Ops service."""

from __future__ import annotations

import asyncio
import json
import re
from collections import OrderedDict, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse, FileResponse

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
from .dataset_cache import (
    build_windowed_cache_id,
    extract_feature_names,
    find_cached_split_path,
    infer_time_bounds,
    iter_cached_split_files,
    load_cached_split_records,
    load_split_metadata,
    normalise_timestamp,
    summarize_numeric_features,
    write_split_metadata,
)
from .metrics import CONTENT_TYPE_LATEST, collect_metrics, snapshot_gpu_utilisation
from .dependencies import AiModelOpsSettings
from src.ai.trend_probability.data.dataset_manager import DatasetManager, DatasetSplit
from src.common.market_data import aggregate_records
from src.market_data.storage import DataUnavailableError, HistoricalDataProvider, LocalDataIndexer

router = APIRouter(prefix="/ai-model-ops", tags=["AI Model Ops"])


_SYNTHETIC_DATASET_ENABLED = False
_DATASET_MANAGER: DatasetManager | None = None
_LOCAL_DATA_PROVIDER: HistoricalDataProvider | None = None


def _reset_dataset_state() -> None:
    """Reset cached dataset metadata for test isolation."""

    global _SYNTHETIC_DATASET_ENABLED
    _SYNTHETIC_DATASET_ENABLED = False
    global _DATASET_MANAGER
    _DATASET_MANAGER = None
    global _LOCAL_DATA_PROVIDER
    _LOCAL_DATA_PROVIDER = None


def _get_dataset_manager(settings: AiModelOpsSettings) -> DatasetManager:
    global _DATASET_MANAGER
    if _DATASET_MANAGER is None:
        _DATASET_MANAGER = DatasetManager.from_settings(settings)
    return _DATASET_MANAGER


def _get_local_data_provider(settings: AiModelOpsSettings) -> HistoricalDataProvider:
    global _LOCAL_DATA_PROVIDER
    if isinstance(_LOCAL_DATA_PROVIDER, HistoricalDataProvider):
        return _LOCAL_DATA_PROVIDER
    
    # Always use the standard market data path relative to the project root.
    # Do not derive it from settings.data.cache_path as they are independent.
    base_path = Path("data/market-data")
    
    indexer = LocalDataIndexer(base_path)
    _LOCAL_DATA_PROVIDER = HistoricalDataProvider(base_path, indexer=indexer)
    return _LOCAL_DATA_PROVIDER


_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _validate_job_id(job_id: str) -> str:
    normalized = job_id.strip()
    if not normalized or not _JOB_ID_PATTERN.fullmatch(normalized):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job identifier"
        )
    return normalized


def _resolve_artifact_dir(manager: DatasetManager, job_id: str) -> Path:
    base_path = Path(manager.artifact_base_path).resolve()
    target = (base_path / job_id / "datasets").resolve()
    if base_path not in target.parents and target != base_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid dataset path"
        )
    return target


def _parse_split(value: str) -> DatasetSplit:
    try:
        return DatasetSplit(value)
    except ValueError as exc:  # pragma: no cover - defensive guard
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown dataset split"
        ) from exc


def _build_artifact_summary(path: Path, split: DatasetSplit) -> schemas.DatasetArtifactSummary:
    stat_result = path.stat()
    modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)
    return schemas.DatasetArtifactSummary(
        split=split,
        file_name=path.name,
        size_bytes=stat_result.st_size,
        modified_at=modified_at,
    )


def _build_cache_entry(path: Path, split: str) -> schemas.DatasetCacheEntry:
    stat_result = path.stat()
    modified_at = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)
    return schemas.DatasetCacheEntry(
        split=split,
        file_name=path.name,
        size_bytes=stat_result.st_size,
        modified_at=modified_at,
    )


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

    if payload.news_model_version and not payload.fusion.news_model_version:
        payload = payload.model_copy(
            update={
                "fusion": payload.fusion.model_copy(
                    update={
                        "enable_news_features": True,
                        "news_model_version": payload.news_model_version,
                    }
                )
            }
        )

    fusion = _resolve_fusion_configuration(
        payload.fusion,
        catalog=catalog,
        settings=settings,
        auto_assign_default=True,
    )
    if fusion is not payload.fusion:
        payload = payload.model_copy(update={"fusion": fusion})
    if fusion.news_model_version and payload.news_model_version != fusion.news_model_version:
        payload = payload.model_copy(update={"news_model_version": fusion.news_model_version})

    if payload.news_signal_window is None and fusion.enable_news_features:
        payload = payload.model_copy(
            update={
                "news_signal_window": schemas.NewsSignalWindow(
                    start_at=payload.start_at,
                    end_at=payload.end_at,
                )
            }
        )

    resource_template = payload.resource_template or settings.default_resource_template
    payload = payload.model_copy(update={"resource_template": resource_template})

    data_settings = MarketDataSourceSettings.from_environment()
    if not payload.train_records:
        resolver = HistoricalDataResolver(
            data_settings,
            dataset_manager=_get_dataset_manager(settings),
            local_provider=_get_local_data_provider(settings),
        )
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

    activation_record = registry.activate_model(
        model_name, model_version, metadata=payload.model_dump(exclude_none=True)
    )
    publisher.publish(
        settings.result_channel,
        {
            "model": model_name,
            "version": model_version,
            "status": "activated",
            "reason": payload.reason,
            "activated_at": activation_record.activated_at.isoformat(),
        },
    )
    publisher.publish(
        settings.activation_channel,
        {
            "model": model_name,
            "version": model_version,
            "status": "activated",
            "reason": payload.reason,
            "activated_at": activation_record.activated_at.isoformat(),
            "metadata": activation_record.metadata,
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
    "/models/current",
    response_model=list[schemas.ActivationOverview],
    summary="Fetch current active model",
)
def get_current_model(
    settings=SettingsDependency,
    registry=ModelRegistryDependency,
    catalog=NewsCatalogDependency,
) -> list[schemas.ActivationOverview]:
    """Return the currently active trend probability model."""

    activation_record = registry.latest_activation(settings.registry.model_name)
    if activation_record is None:
        return []

    news_version = catalog.active_version
    metrics: dict[str, float] = {}

    return [
        schemas.ActivationOverview(
            model_name=activation_record.model_name,
            version=activation_record.version,
            activated_at=activation_record.activated_at,
            reason=activation_record.reason,
            metrics=metrics,
            news_model_version=news_version,
        )
    ]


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

@router.get("/training/events")
async def stream_training_events(
    model_key: str | None = Query(default=None),
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
):
    async def event_source():
        index_p = 0
        index_r = 0
        progress_channel = settings.progress_channel
        result_channel = settings.result_channel
        try:
            while True:
                progress_events = tuple(publisher.iter_events(progress_channel))
                while index_p < len(progress_events):
                    event = progress_events[index_p]
                    index_p += 1
                    payload = dict(event.payload)
                    job_id = str(payload.get("job_id") or "")
                    if not job_id:
                        continue
                    job = scheduler.get_job(job_id) if hasattr(scheduler, "get_job") else None
                    request_payload = job.get("request", {}) if isinstance(job, Mapping) else {}
                    dataset_id = request_payload.get("datasetId") or request_payload.get("dataset_id") or ""
                    inferred_model_key = (
                        request_payload.get("modelKey")
                        or request_payload.get("model_key")
                        or settings.registry.model_name
                    )
                    resolved_model_key = model_key or inferred_model_key
                    stage = payload.get("stage")
                    status = str(payload.get("status") or "")
                    now = datetime.now(UTC).isoformat()
                    if status in {"running", "update"}:
                        progress_value = payload.get("progress")
                        elapsed_value = payload.get("elapsed_seconds") or payload.get("elapsedSeconds")
                        message = payload.get("message")
                        data = {
                            "type": "training_progress_update",
                            "jobId": job_id,
                            "modelKey": resolved_model_key,
                            "datasetId": dataset_id,
                            "stage": stage if isinstance(stage, str) else None,
                            "progress": float(progress_value) if isinstance(progress_value, (int, float)) else 0,
                            "elapsedSeconds": float(elapsed_value) if isinstance(elapsed_value, (int, float)) else 0,
                            "timestamp": now,
                        }
                        if isinstance(message, str) and message:
                            data["message"] = message
                    elif status == "completed":
                        data = {
                            "type": "training_stage_completed",
                            "jobId": job_id,
                            "modelKey": resolved_model_key,
                            "datasetId": dataset_id,
                            "stage": stage if isinstance(stage, str) else None,
                            "timestamp": now,
                        }
                    else:
                        data = None
                    if data is not None:
                        yield f"data: {json.dumps(data)}\n\n"
                result_events = tuple(publisher.iter_events(result_channel))
                while index_r < len(result_events):
                    event = result_events[index_r]
                    index_r += 1
                    payload = dict(event.payload)
                    job_id = str(payload.get("job_id") or "")
                    if not job_id:
                        continue
                    job = scheduler.get_job(job_id) if hasattr(scheduler, "get_job") else None
                    request_payload = job.get("request", {}) if isinstance(job, Mapping) else {}
                    dataset_id = request_payload.get("datasetId") or request_payload.get("dataset_id") or ""
                    inferred_model_key = (
                        request_payload.get("modelKey")
                        or request_payload.get("model_key")
                        or settings.registry.model_name
                    )
                    resolved_model_key = model_key or inferred_model_key
                    status = str(payload.get("status") or "").lower()
                    metrics = {}
                    if isinstance(payload.get("result"), Mapping):
                        for k, v in payload["result"].items():
                            if isinstance(v, (int, float)):
                                metrics[k] = float(v)
                    now = datetime.now(UTC).isoformat()
                    if status in {"completed", "success"}:
                        data = {
                            "type": "training_job_completed",
                            "jobId": job_id,
                            "modelKey": resolved_model_key,
                            "datasetId": dataset_id,
                            "status": "succeeded",
                            "finishedAt": now,
                            "metrics": metrics,
                            "timestamp": now,
                        }
                    elif status in {"failed", "error"}:
                        data = {
                            "type": "training_job_failed",
                            "jobId": job_id,
                            "modelKey": resolved_model_key,
                            "datasetId": dataset_id,
                            "failureStage": None,
                            "status": "failed",
                            "timestamp": now,
                        }
                    else:
                        data = None
                    if data is not None:
                        yield f"data: {json.dumps(data)}\n\n"
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            return
    return StreamingResponse(event_source(), media_type="text/event-stream")

@router.get("/training/monitor")
def get_training_monitor(
    model_key: str | None = Query(default=None),
    settings=SettingsDependency,
    scheduler=SchedulerDependency,
    publisher=EventPublisherDependency,
):
    progress_channel = settings.progress_channel
    result_channel = settings.result_channel
    progress_events = list(publisher.iter_events(progress_channel))
    result_events = list(publisher.iter_events(result_channel))
    jobs = list(scheduler.iter_jobs())
    active = None
    for job in jobs:
        if str(job.get("status", "")).lower() == "running":
            active = job
            break
    active_snapshot = None
    if active is not None:
        job_id = str(active.get("id"))
        request_payload = active.get("request", {}) if isinstance(active, Mapping) else {}
        dataset_id = request_payload.get("datasetId") or request_payload.get("dataset_id") or ""
        inferred_model_key = (
            request_payload.get("modelKey")
            or request_payload.get("model_key")
            or settings.registry.model_name
        )
        resolved_model_key = model_key or inferred_model_key
        stages_map: dict[str, str] = {}
        for e in progress_events:
            p = e.payload
            if str(p.get("job_id") or "") != job_id:
                continue
            s = str(p.get("stage") or "")
            st = str(p.get("status") or "")
            if s:
                if st in {"running", "update"}:
                    stages_map[s] = "running"
                elif st == "completed":
                    stages_map[s] = "completed"
        stages = [{"name": k, "status": v} for k, v in stages_map.items()]
        active_snapshot = {
            "jobId": job_id,
            "modelKey": resolved_model_key,
            "datasetId": dataset_id,
            "currentStage": stages[-1]["name"] if stages else "准备中",
            "status": "running",
            "progress": 0,
            "elapsedSeconds": 0,
            "stages": stages,
            "logs": [],
        }
    history: list[dict[str, object]] = []
    for e in result_events:
        p = e.payload
        job_id = str(p.get("job_id") or "")
        if not job_id:
            continue
        job = scheduler.get_job(job_id) if hasattr(scheduler, "get_job") else None
        request_payload = job.get("request", {}) if isinstance(job, Mapping) else {}
        dataset_id = request_payload.get("datasetId") or request_payload.get("dataset_id") or ""
        inferred_model_key = (
            request_payload.get("modelKey")
            or request_payload.get("model_key")
            or settings.registry.model_name
        )
        resolved_model_key = model_key or inferred_model_key
        st = str(p.get("status") or "").lower()
        metrics = {}
        if isinstance(p.get("result"), Mapping):
            for k, v in p["result"].items():
                if isinstance(v, (int, float)):
                    metrics[k] = float(v)
        finished_at = p.get("timestamp") or p.get("completed_at") or p.get("accepted_at")
        if isinstance(finished_at, datetime):
            finished_at_value = finished_at.isoformat()
        else:
            finished_at_value = str(finished_at) if finished_at else datetime.now(UTC).isoformat()
        entry = {
            "modelKey": resolved_model_key,
            "jobId": job_id,
            "datasetId": dataset_id,
            "status": "succeeded" if st in {"completed", "success"} else "failed" if st in {"failed", "error"} else "cancelled",
            "finishedAt": finished_at_value,
            "metrics": metrics,
        }
        history.append(entry)
    history.sort(key=lambda x: x.get("finishedAt", ""), reverse=True)
    return {
        "modelKey": model_key or settings.registry.model_name,
        "activeJob": active_snapshot,
        "history": history,
    }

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

    manager = _get_dataset_manager(settings)
    cache_path = Path(manager.cache_path)
    splits: list[schemas.CachedDatasetSplit] = []
    if cache_path.exists():
        for path in iter_cached_split_files(cache_path):
            if path.suffix == ".npz":
                metadata = load_split_metadata(path)
                if not metadata:
                    continue
                try:
                    entry = schemas.CachedDatasetSplit.model_validate(metadata)
                except ValueError:
                    continue
                splits.append(entry)
                continue
            metadata = load_split_metadata(path)
            if metadata:
                metadata = dict(metadata)
                metadata.setdefault("interval", manager.default_interval)
                raw_features = metadata.get("features")
                if isinstance(raw_features, Iterable) and not isinstance(
                    raw_features, (str, bytes)
                ):
                    metadata["features"] = [
                        str(feature)
                        for feature in raw_features
                        if isinstance(feature, str)
                    ]
                else:
                    metadata["features"] = []
                for key in ("startAt", "endAt"):
                    value = metadata.get(key)
                    if isinstance(value, datetime):
                        metadata[key] = value.isoformat()
                try:
                    entry = schemas.CachedDatasetSplit.model_validate(metadata)
                except ValueError:
                    entry = None
                if entry is not None:
                    splits.append(entry)
                    continue

            try:
                records = load_cached_split_records(path)
            except (OSError, ValueError, RuntimeError):
                continue

            rows = len(records)
            feature_names = extract_feature_names(records)
            feature_count = len(feature_names)
            symbol = str(records[0].get("symbol", "")) if records else ""
            interval = str(records[0].get("interval", manager.default_interval)) if records else manager.default_interval
            stat_result = path.stat()
            created_at = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)
            lookback_window = f"{rows} bars"
            start_at, end_at = infer_time_bounds(records)
            splits.append(
                schemas.CachedDatasetSplit(
                    id=path.stem,
                    symbol=symbol,
                    interval=interval,
                    split="train",
                    lookback=rows,
                    synthetic=False,
                    lookback_window=lookback_window,
                    created_at=created_at,
                    rows=rows,
                    feature_count=feature_count,
                    start_at=start_at,
                    end_at=end_at,
                    features=feature_names,
                )
            )

    splits.sort(key=lambda entry: entry.created_at, reverse=True)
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

    manager = _get_dataset_manager(settings)
    cache_path = Path(manager.cache_path)
    cached_path = find_cached_split_path(cache_path, split_id)
    if cached_path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cached dataset split not found")

    warnings: list[str] = []
    records: Sequence[Mapping[str, Any]] = ()
    if cached_path.suffix == ".npz":
        warnings.append("Cached split uses tensor encoding; preview is not available.")
    else:
        try:
            records = load_cached_split_records(cached_path)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Failed to load cached dataset split",
            ) from exc

    summary = load_split_metadata(cached_path) or {}
    symbol = summary.get("symbol")
    interval = summary.get("interval")
    split = summary.get("split")
    lookback = summary.get("lookback")
    synthetic = summary.get("synthetic")

    if not symbol and records:
        raw_symbol = records[0].get("symbol")
        if isinstance(raw_symbol, str) and raw_symbol:
            symbol = raw_symbol
    if not interval and records:
        raw_interval = records[0].get("interval")
        if isinstance(raw_interval, str) and raw_interval:
            interval = raw_interval

    statistics_payload = summarize_numeric_features(records)
    statistics = [
        schemas.FeatureStatistic(
            feature=str(entry["feature"]),
            mean=float(entry["mean"]),
            std=float(entry["std"]),
            min=float(entry["min"]),
            max=float(entry["max"]),
            missing_ratio=entry.get("missing_ratio"),
        )
        for entry in statistics_payload
    ]
    if not records:
        warnings.append("Cached split does not contain any rows.")
    elif not statistics:
        warnings.append("Cached split does not contain numeric features to summarise.")

    return schemas.FeaturePreviewResponse(
        statistics=statistics,
        warnings=warnings,
        split=str(split) if isinstance(split, str) else None,
        symbol=str(symbol) if isinstance(symbol, str) else None,
        interval=str(interval) if isinstance(interval, str) else None,
        lookback=int(lookback) if isinstance(lookback, int) else None,
        synthetic=bool(synthetic) if isinstance(synthetic, bool) else None,
    )


@router.post("/datasets/synthetic")
def toggle_synthetic(payload: schemas.SyntheticToggleRequest) -> Mapping[str, bool]:
    """Toggle synthetic dataset generation controls."""

    global _SYNTHETIC_DATASET_ENABLED
    _SYNTHETIC_DATASET_ENABLED = bool(payload.enabled)
    return {"syntheticEnabled": _SYNTHETIC_DATASET_ENABLED}


def _parse_interval(interval: str) -> timedelta:
    match = re.match(r"^(\d+)([smhd])$", interval.lower())
    if not match:
        return timedelta(minutes=1)
    value, unit = int(match.group(1)), match.group(2)
    if unit == "s":
        return timedelta(seconds=value)
    elif unit == "m":
        return timedelta(minutes=value)
    elif unit == "h":
        return timedelta(hours=value)
    elif unit == "d":
        return timedelta(days=value)
    return timedelta(minutes=1)


@router.post(
    "/datasets/splits",
    response_model=schemas.CachedDatasetSplit,
    status_code=status.HTTP_201_CREATED,
)
async def create_dataset_split(
    payload: schemas.DatasetSplitCreateRequest,
    settings=SettingsDependency,
) -> schemas.CachedDatasetSplit:
    """Record a cached dataset split generated from local data."""

    manager = _get_dataset_manager(settings)
    provider = _get_local_data_provider(settings)

    start_utc = payload.start_at
    end_utc = payload.end_at
    
    # User requirement: Input is NY time, storage is UTC.
    # If naive, assume NY time and convert to UTC.
    ny_tz = ZoneInfo("America/New_York")

    if start_utc:
        if start_utc.tzinfo is None:
            start_utc = start_utc.replace(tzinfo=ny_tz)
        start_utc = start_utc.astimezone(UTC)

    if end_utc:
        if end_utc.tzinfo is None:
            end_utc = end_utc.replace(tzinfo=ny_tz)
        end_utc = end_utc.astimezone(UTC)

    try:
        target_td = _parse_interval(payload.interval)
        is_1m = target_td == timedelta(minutes=1)

        if is_1m:
            records = await provider.fetch_bars(payload.symbol, payload.interval, start=start_utc, end=end_utc)
        else:
            # Aggregate from 1m data as requested by user
            source_records = await provider.fetch_bars(payload.symbol, "1m", start=start_utc, end=end_utc)
            if not source_records:
                records = []
            else:
                records = aggregate_records(
                    source_records,
                    symbol=payload.symbol,
                    interval=target_td,
                    timestamp_getter=lambda r: normalise_timestamp(r.get("timestamp")),
                )
    except (RuntimeError, DataUnavailableError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    if not records:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "No cached candles were found for the requested symbol and interval",
        )

    # Only apply lookback limit if explicit date range was NOT provided
    if not (start_utc and end_utc):
        limited = list(records)[-payload.lookback :]
    else:
        limited = list(records)

    if not limited:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Requested lookback or time range yields no data",
        )

    normalized_records: list[Mapping[str, Any]] = []
    for entry in limited:
        candidate = dict(entry)
        ts = normalise_timestamp(
            candidate.get("timestamp")
            or candidate.get("start")
            or candidate.get("open_time")
            or candidate.get("end")
            or candidate.get("close_time")
        )
        if ts is not None:
            candidate["timestamp"] = int(ts.timestamp())
        normalized_records.append(candidate)

    try:
        dataset_split = DatasetSplit(payload.split)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid dataset split value",
        ) from exc

    if start_utc and end_utc:
        start_at, end_at = start_utc, end_utc
    else:
        start_at, end_at = infer_time_bounds(normalized_records)

    try:
        manager.prepare_split(
            normalized_records,
            dataset_split,
            symbol=payload.symbol,
            interval=payload.interval,
        )
    except Exception as exc:  # pragma: no cover - defensive guard for feature extraction failures
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Failed to prepare dataset split",
        ) from exc

    cache_id = build_windowed_cache_id(
        payload.symbol,
        payload.interval,
        payload.split,
        start_at=start_at,
        end_at=end_at,
    )
    cache_path = manager.cache_split(dataset_split, cache_id=cache_id)
    dataset = manager.get_split(dataset_split)
    created_at = datetime.now(UTC)
    rows = len(dataset)
    feature_names = extract_feature_names(dataset)
    feature_count = len(feature_names)
    write_split_metadata(
        cache_path,
        symbol=payload.symbol,
        interval=payload.interval,
        split=payload.split,
        lookback=payload.lookback if not (payload.start_at and payload.end_at) else rows,
        rows=rows,
        feature_count=feature_count,
        created_at=created_at,
        start_at=start_at,
        end_at=end_at,
        features=feature_names,
        synthetic=payload.synthetic,
        id=cache_id,
    )

    manager.to_artifact("cache", dataset_split)

    return schemas.CachedDatasetSplit(
        id=cache_id,
        symbol=payload.symbol,
        interval=payload.interval,
        split=payload.split,
        lookback=payload.lookback if not (payload.start_at and payload.end_at) else rows,
        synthetic=payload.synthetic,
        lookback_window=f"{payload.lookback} bars" if not (payload.start_at and payload.end_at) else "custom range",
        created_at=created_at,
        rows=rows,
        feature_count=feature_count,
        start_at=start_at,
        end_at=end_at,
        features=feature_names,
    )


@router.get(
    "/datasets/cache",
    response_model=schemas.DatasetCacheListResponse,
    summary="List cached dataset splits",
)
def list_cached_datasets(settings=SettingsDependency) -> schemas.DatasetCacheListResponse:
    manager = _get_dataset_manager(settings)
    cache_path = Path(manager.cache_path)
    entries: list[schemas.DatasetCacheEntry] = []
    if cache_path.exists():
        for path in iter_cached_split_files(cache_path):
            metadata = load_split_metadata(path)
            split_value = None
            if isinstance(metadata, Mapping):
                split_value = metadata.get("split")
            if isinstance(split_value, str) and split_value:
                split_name = split_value
            else:
                split_name = path.stem.split("_")[0]
            entries.append(_build_cache_entry(path, split_name))
    return schemas.DatasetCacheListResponse(splits=tuple(entries))


@router.get(
    "/datasets/cache/{split}",
    response_class=FileResponse,
    summary="Download a cached dataset split",
)
def download_cached_dataset(
    split: str,
    settings=SettingsDependency,
) -> FileResponse:
    manager = _get_dataset_manager(settings)
    path = find_cached_split_path(Path(manager.cache_path), split)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cached dataset split not found")
    return FileResponse(path)


@router.delete(
    "/datasets/cache/{split}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a cached dataset split",
)
def delete_cached_dataset(
    split: str,
    settings=SettingsDependency,
) -> Response:
    manager = _get_dataset_manager(settings)
    path = find_cached_split_path(Path(manager.cache_path), split)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Cached dataset split not found")
    path.unlink()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/datasets/{job_id}",
    response_model=schemas.DatasetArtifactListResponse,
    summary="List materialised datasets for a job",
)
def list_job_datasets(
    job_id: str,
    settings=SettingsDependency,
) -> schemas.DatasetArtifactListResponse:
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(settings)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    if not target_dir.exists():
        return schemas.DatasetArtifactListResponse(job_id=normalized_id, artifacts=())
    artifacts: list[schemas.DatasetArtifactSummary] = []
    for path in sorted(target_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            split = DatasetSplit(path.stem)
        except ValueError:
            continue
        artifacts.append(_build_artifact_summary(path, split))
    return schemas.DatasetArtifactListResponse(job_id=normalized_id, artifacts=tuple(artifacts))


@router.get(
    "/datasets/{job_id}/{split}",
    response_class=FileResponse,
    summary="Download a materialised dataset split",
)
def download_job_dataset(
    job_id: str,
    split: str,
    settings=SettingsDependency,
) -> FileResponse:
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(settings)
    dataset_split = _parse_split(split)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    path = target_dir / f"{dataset_split.value}.json"
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset artifact not found")
    return FileResponse(path, media_type="application/json")


@router.delete(
    "/datasets/{job_id}/{split}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a materialised dataset split",
)
def delete_job_dataset(
    job_id: str,
    split: str,
    settings=SettingsDependency,
) -> Response:
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(settings)
    dataset_split = _parse_split(split)
    target_dir = _resolve_artifact_dir(manager, normalized_id)
    path = target_dir / f"{dataset_split.value}.json"
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Dataset artifact not found")
    path.unlink()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/datasets/{job_id}/materialize",
    response_model=schemas.DatasetArtifactSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Materialise a cached dataset split for a job",
)
def materialize_dataset(
    job_id: str,
    payload: schemas.DatasetMaterializeRequest,
    settings=SettingsDependency,
) -> schemas.DatasetArtifactSummary:
    normalized_id = _validate_job_id(job_id)
    manager = _get_dataset_manager(settings)
    try:
        manager.load_cached_split(payload.split)
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cached dataset split not found",
        ) from None
    artifact = manager.to_artifact(normalized_id, payload.split)
    return _build_artifact_summary(artifact.path, payload.split)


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
    publisher=EventPublisherDependency,
) -> Response:
    """Mark a news sentiment model version as the active selection for fusion defaults."""

    try:
        bridge.mark_active(version)
    except KeyError as exc:  # pragma: no cover - defensive branch
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    publisher.publish(
        bridge.activation_channel,
        {
            "type": "model_activation",
            "version": version,
            "activated_at": datetime.now(UTC).isoformat(),
        },
    )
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
