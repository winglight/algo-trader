"""FastAPI router for the AI Model Ops service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Iterable, Mapping

from fastapi import APIRouter, Depends, HTTPException, Response, status

from . import schemas
from .dependencies import (
    EventPublisherDependency,
    ModelRegistryDependency,
    NewsActivationBridgeDependency,
    NewsCatalogDependency,
    SchedulerDependency,
    SettingsDependency,
)
from .metrics import CONTENT_TYPE_LATEST, collect_metrics

router = APIRouter(prefix="/ai-model-ops", tags=["AI Model Ops"])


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


def _normalise_model_versions(records: Iterable[object]) -> list[schemas.ModelVersionRecord]:
    normalised: list[schemas.ModelVersionRecord] = []
    for record in records:
        if record is None:
            continue
        if isinstance(record, schemas.ModelVersionRecord):
            normalised.append(record)
            continue
        if isinstance(record, Mapping):
            normalised.append(schemas.ModelVersionRecord.model_validate(record))
            continue
        payload: dict[str, Any] = {
            "version": getattr(record, "version", None),
            "job_id": getattr(record, "job_id", ""),
            "metrics": getattr(record, "metrics", {}),
            "metadata": getattr(record, "metadata", None),
        }
        normalised.append(schemas.ModelVersionRecord.model_validate(payload))
    return normalised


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


@router.get(
    "/models/{model_name}/versions",
    response_model=schemas.ModelVersionListResponse,
)
def list_model_versions(
    model_name: str,
    registry=ModelRegistryDependency,
) -> schemas.ModelVersionListResponse:
    """Return versions registered for the specified model."""

    list_method = getattr(registry, "list_versions", None)
    if not callable(list_method):
        return schemas.ModelVersionListResponse(versions=[])

    try:
        records = list_method(model_name)
    except Exception as exc:  # pragma: no cover - defensive fallback
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc

    if records is None:
        iterable: Iterable[object] = []
    elif isinstance(records, (schemas.ModelVersionRecord, Mapping)):
        iterable = [records]
    elif isinstance(records, Iterable) and not isinstance(records, (str, bytes)):
        iterable = records
    else:
        iterable = [records]
    normalised = _normalise_model_versions(iterable)
    return schemas.ModelVersionListResponse(versions=normalised)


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
