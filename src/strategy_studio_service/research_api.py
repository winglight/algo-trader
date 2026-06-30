"""HTTP routes for Strategy Studio research automation."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from .research_schemas import (
    StudioResearchActionRequest,
    StudioResearchActionResponse,
    StudioResearchBatchRunListResponse,
    StudioResearchBatchRunResponse,
    StudioResearchBatchSnapshotResponse,
    StudioResearchCollectRunListResponse,
    StudioResearchCollectRunRequest,
    StudioResearchCollectRunResponse,
    StudioResearchEvaluationResponse,
    StudioResearchGenerateSubtitlesResponse,
    StudioResearchGenerateWorkflowRequest,
    StudioResearchGenerateWorkflowQueuedResponse,
    StudioResearchInputRequest,
    StudioResearchManualSourceRequest,
    StudioResearchSettings,
    StudioResearchSettingsResponse,
    StudioResearchSourceBatchResponse,
    StudioResearchSourceListResponse,
    StudioResearchSourceResponse,
)
from .research_service import StudioResearchService

router = APIRouter(tags=["strategy-studio-research"])


def _service(request: Request) -> StudioResearchService:
    service = getattr(request.app.state, "strategy_studio_research_service", None)
    if not isinstance(service, StudioResearchService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio research service unavailable",
        )
    return service


def _scope(request: Request) -> tuple[str | None, str | None]:
    tenant_id = request.headers.get("x-cloud-tenant-id") or request.headers.get("x-tenant-id")
    user_id = request.headers.get("x-cloud-user-id") or request.headers.get("x-user-id")
    return tenant_id, user_id


def _cloud_credit_context(request: Request) -> dict[str, str]:
    reference_id = str(request.headers.get("x-cloud-credit-reference-id") or "").strip()
    if not reference_id:
        return {}
    context = {
        "__cloudCreditReferenceId__": reference_id,
        "__cloudTenantId__": str(request.headers.get("x-cloud-tenant-id") or "").strip(),
        "__cloudUserId__": str(request.headers.get("x-cloud-user-id") or "").strip(),
        "__cloudCreditReason__": str(request.headers.get("x-cloud-credit-reason") or "").strip(),
        "__cloudCreditAmount__": str(request.headers.get("x-cloud-credit-amount") or "").strip(),
    }
    return {key: value for key, value in context.items() if value}


@router.get("/strategy-studio/research/settings", response_model=StudioResearchSettingsResponse)
async def get_research_settings(request: Request) -> StudioResearchSettingsResponse:
    settings, updated_at = await _service(request).get_settings()
    return StudioResearchSettingsResponse(settings=settings, updatedAt=updated_at)


@router.put("/strategy-studio/research/settings", response_model=StudioResearchSettingsResponse)
async def save_research_settings(
    payload: StudioResearchSettings,
    request: Request,
) -> StudioResearchSettingsResponse:
    settings, updated_at = await _service(request).save_settings(payload)
    return StudioResearchSettingsResponse(settings=settings, updatedAt=updated_at)


@router.get("/strategy-studio/research/sources", response_model=StudioResearchSourceListResponse)
async def list_research_sources(
    request: Request,
    status: str | None = None,
    source_type: str | None = None,
    query: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> StudioResearchSourceListResponse:
    items, total = await _service(request).list_sources(
        status=status,
        source_type=source_type,
        query=query,
        page=max(page, 1),
        page_size=min(max(page_size, 1), 200),
    )
    return StudioResearchSourceListResponse(items=items, total=total, page=page, pageSize=page_size)


@router.get("/strategy-studio/research/collect-runs", response_model=StudioResearchCollectRunListResponse)
async def list_research_collect_runs(
    request: Request,
    page: int = 1,
    page_size: int = 20,
) -> StudioResearchCollectRunListResponse:
    items, total = await _service(request).list_collect_runs(
        page=max(page, 1),
        page_size=min(max(page_size, 1), 100),
    )
    return StudioResearchCollectRunListResponse(items=items, total=total)


@router.get("/strategy-studio/research/batch-runs/latest", response_model=StudioResearchBatchRunResponse)
async def get_latest_research_batch_run(request: Request) -> StudioResearchBatchRunResponse:
    _tenant_id, user_id = _scope(request)
    run = await _service(request).latest_batch_run(user_id=user_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No research batch run found")
    return StudioResearchBatchRunResponse(run=run)


@router.get("/strategy-studio/research/batch-runs", response_model=StudioResearchBatchRunListResponse)
async def list_research_batch_runs(
    request: Request,
    page: int = 1,
    page_size: int = 20,
) -> StudioResearchBatchRunListResponse:
    _tenant_id, user_id = _scope(request)
    items, total = await _service(request).list_batch_runs(
        page=max(page, 1),
        page_size=min(max(page_size, 1), 100),
        user_id=user_id,
    )
    return StudioResearchBatchRunListResponse(items=items, total=total)


@router.get("/strategy-studio/research/batch-runs/snapshot", response_model=StudioResearchBatchSnapshotResponse)
async def get_research_batch_snapshot(request: Request) -> StudioResearchBatchSnapshotResponse:
    snapshot = await _service(request).batch_snapshot()
    return StudioResearchBatchSnapshotResponse.model_validate(snapshot)


@router.post(
    "/strategy-studio/research/batch-runs",
    response_model=StudioResearchBatchRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_research_batch_run(request: Request) -> StudioResearchBatchRunResponse:
    tenant_id, user_id = _scope(request)
    run = await _service(request).start_batch_run(
        tenant_id=tenant_id,
        user_id=user_id,
        credit_context=_cloud_credit_context(request),
    )
    return StudioResearchBatchRunResponse(run=run)


@router.post(
    "/strategy-studio/research/batch-runs/{run_id}/pause",
    response_model=StudioResearchBatchRunResponse,
)
async def pause_research_batch_run(run_id: str, request: Request) -> StudioResearchBatchRunResponse:
    try:
        run = await _service(request).pause_batch_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Research batch run not found") from exc
    return StudioResearchBatchRunResponse(run=run)


@router.post(
    "/strategy-studio/research/batch-runs/{run_id}/resume",
    response_model=StudioResearchBatchRunResponse,
)
async def resume_research_batch_run(run_id: str, request: Request) -> StudioResearchBatchRunResponse:
    try:
        run = await _service(request).resume_batch_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Research batch run not found") from exc
    return StudioResearchBatchRunResponse(run=run)


@router.post(
    "/strategy-studio/research/batch-runs/{run_id}/cancel",
    response_model=StudioResearchBatchRunResponse,
)
async def cancel_research_batch_run(run_id: str, request: Request) -> StudioResearchBatchRunResponse:
    try:
        run = await _service(request).cancel_batch_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Research batch run not found") from exc
    return StudioResearchBatchRunResponse(run=run)


@router.post(
    "/strategy-studio/research/collect-runs",
    response_model=StudioResearchCollectRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_research_collect_run(
    payload: StudioResearchCollectRunRequest,
    request: Request,
) -> StudioResearchCollectRunResponse:
    tenant_id, user_id = _scope(request)
    run = await _service(request).run_collect(
        payload,
        tenant_id=tenant_id,
        user_id=user_id,
        credit_context=_cloud_credit_context(request),
    )
    return StudioResearchCollectRunResponse(run=run)


@router.post(
    "/strategy-studio/research/collect-runs/scheduled",
)
async def create_scheduled_research_collect_run(
    request: Request,
) -> StudioResearchCollectRunResponse | dict[str, bool | str]:
    service = _service(request)
    settings, _ = await service.get_settings()
    if not settings.collect_enabled:
        return {"ok": True, "skipped": True, "reason": "collect disabled"}
    run = await service.run_collect(StudioResearchCollectRunRequest())
    return StudioResearchCollectRunResponse(run=run)


@router.post(
    "/strategy-studio/research/sources/manual",
    response_model=StudioResearchSourceResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_manual_research_source(
    payload: StudioResearchManualSourceRequest,
    request: Request,
) -> StudioResearchSourceResponse:
    try:
        source = await _service(request).create_manual_source(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchSourceResponse(source=source)


@router.post(
    "/strategy-studio/research/sources/input",
    response_model=StudioResearchSourceBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_research_sources_from_input(
    payload: StudioResearchInputRequest,
    request: Request,
) -> StudioResearchSourceBatchResponse:
    try:
        sources = await _service(request).create_sources_from_input(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchSourceBatchResponse(sources=sources)


@router.get("/strategy-studio/research/sources/{source_id}", response_model=StudioResearchSourceResponse)
async def get_research_source(source_id: str, request: Request) -> StudioResearchSourceResponse:
    try:
        source = await _service(request).get_source(source_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    return StudioResearchSourceResponse(source=source)


@router.post("/strategy-studio/research/sources/{source_id}/crawl", response_model=StudioResearchSourceResponse)
async def crawl_research_source(source_id: str, request: Request) -> StudioResearchSourceResponse:
    try:
        tenant_id, user_id = _scope(request)
        source = await _service(request).enqueue_source_crawl(
            source_id,
            tenant_id=tenant_id,
            user_id=user_id,
            credit_context=_cloud_credit_context(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchSourceResponse(source=source)


@router.delete("/strategy-studio/research/sources/{source_id}")
async def delete_research_source(source_id: str, request: Request) -> dict[str, bool]:
    try:
        await _service(request).delete_source(source_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    return {"ok": True}


@router.post(
    "/strategy-studio/research/sources/{source_id}/actions",
    response_model=StudioResearchActionResponse,
)
async def apply_research_source_action(
    source_id: str,
    payload: StudioResearchActionRequest,
    request: Request,
) -> StudioResearchActionResponse:
    try:
        action, source = await _service(request).apply_action(source_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchActionResponse(action=action, source=source)


@router.post(
    "/strategy-studio/research/sources/{source_id}/evaluate",
    response_model=StudioResearchEvaluationResponse,
)
async def evaluate_research_source(source_id: str, request: Request) -> StudioResearchEvaluationResponse:
    try:
        tenant_id, user_id = _scope(request)
        source = await _service(request).enqueue_source_evaluation(
            source_id,
            tenant_id=tenant_id,
            user_id=user_id,
            credit_context=_cloud_credit_context(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    except ValueError as exc:
        return StudioResearchEvaluationResponse(ok=False, sourceId=source_id, error=str(exc))
    return StudioResearchEvaluationResponse(ok=True, sourceId=source_id, status="queued", source=source)


@router.post(
    "/strategy-studio/research/sources/{source_id}/generate-subtitles",
    response_model=StudioResearchGenerateSubtitlesResponse,
)
async def generate_research_source_subtitles(source_id: str, request: Request) -> StudioResearchGenerateSubtitlesResponse:
    try:
        tenant_id, user_id = _scope(request)
        source = await _service(request).enqueue_subtitle_generation(source_id, tenant_id=tenant_id, user_id=user_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchGenerateSubtitlesResponse(ok=True, status="queued", source=source)


@router.post(
    "/strategy-studio/research/sources/{source_id}/generate-workflow",
    response_model=StudioResearchGenerateWorkflowQueuedResponse,
)
async def generate_research_workflow(
    source_id: str,
    payload: StudioResearchGenerateWorkflowRequest,
    request: Request,
) -> StudioResearchGenerateWorkflowQueuedResponse:
    try:
        tenant_id, user_id = _scope(request)
        source = await _service(request).enqueue_workflow_generation(
            source_id,
            payload,
            tenant_id=tenant_id,
            user_id=user_id,
            credit_context=_cloud_credit_context(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return StudioResearchGenerateWorkflowQueuedResponse(
        ok=True,
        sourceId=source_id,
        status="queued",
        source=source,
    )
