"""HTTP routes for Strategy Studio workflow simulations."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse

from .simulation_evaluation_schemas import (
    StudioSimulationAiEvaluationGenerateRequest,
    StudioSimulationAiEvaluationGenerateResponse,
    StudioSimulationAiEvaluationManualRequest,
    StudioSimulationAiEvaluationResponse,
)
from .simulation_evaluation_service import StudioSimulationAiEvaluationService
from .simulation_runner import StudioSimulationRunner
from .simulation_schemas import (
    StudioSimulationBulkDeleteRequest,
    StudioSimulationBulkDeleteResponse,
    StudioSimulationLogsResponse,
    StudioSimulationRecommendationPatchResponse,
    StudioSimulationReportResponse,
    StudioSimulationReportSummaryResponse,
    StudioSimulationRunCreateRequest,
    StudioSimulationRunResponse,
    StudioSimulationRunsResponse,
    StudioSimulationStagesResponse,
)

router = APIRouter(tags=["strategy-studio-simulations"])


def _runner(request: Request) -> StudioSimulationRunner:
    runner = getattr(request.app.state, "strategy_studio_simulation_runner", None)
    if not isinstance(runner, StudioSimulationRunner):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio simulation runner unavailable",
        )
    return runner


def _ai_evaluation_service(request: Request) -> StudioSimulationAiEvaluationService:
    service = getattr(request.app.state, "strategy_studio_simulation_ai_evaluation_service", None)
    if not isinstance(service, StudioSimulationAiEvaluationService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio simulation AI evaluation service unavailable",
        )
    return service


def _cloud_worker_context(request: Request) -> dict[str, Any]:
    context: dict[str, Any] = {}
    tenant_id = str(request.headers.get("x-cloud-tenant-id") or "").strip()
    user_id = str(request.headers.get("x-cloud-user-id") or "").strip()
    roles = str(request.headers.get("x-cloud-roles") or "").strip()
    is_admin = str(request.headers.get("x-cloud-is-admin") or "").strip()
    credit_reference_id = str(request.headers.get("x-cloud-credit-reference-id") or "").strip()
    credit_reason = str(request.headers.get("x-cloud-credit-reason") or "").strip()
    credit_amount = str(request.headers.get("x-cloud-credit-amount") or "").strip()
    async_max_concurrent_jobs = str(request.headers.get("x-cloud-async-max-concurrent-jobs") or "").strip()
    async_priority = str(request.headers.get("x-cloud-async-priority") or "").strip()
    language = str(request.headers.get("x-cloud-user-language") or "").strip().lower()
    if tenant_id:
        context["__cloudTenantId__"] = tenant_id
    if user_id:
        context["__cloudUserId__"] = user_id
    if roles:
        context["__cloudRoles__"] = roles
    if is_admin:
        context["__cloudIsAdmin__"] = is_admin
    if credit_reference_id:
        context["__cloudCreditReferenceId__"] = credit_reference_id
    if credit_reason:
        context["__cloudCreditReason__"] = credit_reason
    if credit_amount:
        context["__cloudCreditAmount__"] = credit_amount
    if async_max_concurrent_jobs:
        context["__cloudAsyncMaxConcurrentJobs__"] = async_max_concurrent_jobs
    if async_priority:
        context["__cloudAsyncPriority__"] = async_priority
    if language in {"en", "zh"}:
        context["__cloudUserLanguage__"] = language
    return context


def _cloud_scope(request: Request) -> tuple[str | None, str | None]:
    tenant_id = str(request.headers.get("x-cloud-tenant-id") or "").strip()
    user_id = str(request.headers.get("x-cloud-user-id") or "").strip()
    if not tenant_id and not user_id:
        return None, None
    if not tenant_id or not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cloud session is required")
    return tenant_id, user_id


def _worker_context_matches_scope(worker_context: dict[str, Any], tenant_id: str | None, user_id: str | None) -> bool:
    if not tenant_id and not user_id:
        return True
    context_tenant = str(worker_context.get("__cloudTenantId__") or worker_context.get("cloudTenantId") or "").strip()
    context_user = str(worker_context.get("__cloudUserId__") or worker_context.get("cloudUserId") or "").strip()
    return context_tenant == tenant_id and context_user == user_id


async def _require_run_scope(request: Request, run_id: str) -> None:
    tenant_id, user_id = _cloud_scope(request)
    if not tenant_id and not user_id:
        return
    payload = await _runner(request).repository.get_request(run_id)
    if payload is None or not _worker_context_matches_scope(payload.worker_context or {}, tenant_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")


def _with_worker_context(
    payload: StudioSimulationRunCreateRequest,
    request: Request,
) -> StudioSimulationRunCreateRequest:
    context = _cloud_worker_context(request)
    if not context:
        return payload
    merged = dict(payload.worker_context or {})
    merged.update(context)
    payload.worker_context = merged
    return payload


def _require_history_window(request: Request, payload: StudioSimulationRunCreateRequest) -> None:
    raw_limit = str(request.headers.get("x-cloud-simulation-max-history-days") or "").strip()
    if not raw_limit:
        return
    try:
        max_days = int(raw_limit)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid simulation history entitlement")
    if max_days <= 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "subscription_required", "feature": "simulation_history"})
    requested_days = (payload.end_time - payload.start_time).total_seconds() / 86_400
    if requested_days > max_days:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "history_window_upgrade_required",
                "feature": "simulation_history",
                "maxHistoryDays": max_days,
                "requestedHistoryDays": int(requested_days),
            },
        )


@router.get("/strategy-studio/simulations/runs", response_model=StudioSimulationRunsResponse)
async def list_simulation_runs(
    request: Request,
    workflow_id: str | None = None,
) -> StudioSimulationRunsResponse:
    tenant_id, user_id = _cloud_scope(request)
    items = await _runner(request).list_runs(workflow_id=workflow_id, tenant_id=tenant_id, user_id=user_id)
    return StudioSimulationRunsResponse(items=items, total=len(items))


@router.post(
    "/strategy-studio/simulations/runs",
    response_model=StudioSimulationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_simulation_run(
    payload: StudioSimulationRunCreateRequest,
    request: Request,
) -> StudioSimulationRunResponse:
    try:
        _require_history_window(request, payload)
        run = await _runner(request).create_run(_with_worker_context(payload, request))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioSimulationRunResponse(run=run)


@router.post("/strategy-studio/simulations/runs/delete", response_model=StudioSimulationBulkDeleteResponse)
async def delete_simulation_runs(
    payload: StudioSimulationBulkDeleteRequest,
    request: Request,
) -> StudioSimulationBulkDeleteResponse:
    tenant_id, user_id = _cloud_scope(request)
    deleted = await _runner(request).delete_runs(payload.run_ids, tenant_id=tenant_id, user_id=user_id)
    return StudioSimulationBulkDeleteResponse(deleted=deleted, total=len(deleted))


@router.get("/strategy-studio/simulations/runs/{run_id}", response_model=StudioSimulationRunResponse)
async def get_simulation_run(run_id: str, request: Request) -> StudioSimulationRunResponse:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        run = await runner.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    stored_request = await runner.repository.get_request(run_id)
    request_payload = stored_request.model_dump(mode="json", by_alias=True) if stored_request is not None else None
    return StudioSimulationRunResponse(run=run, request=request_payload)


@router.post(
    "/strategy-studio/simulations/runs/{run_id}/rerun",
    response_model=StudioSimulationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rerun_simulation_run(run_id: str, request: Request) -> StudioSimulationRunResponse:
    try:
        await _require_run_scope(request, run_id)
        runner = _runner(request)
        stored = await runner.repository.get_request(run_id)
        if stored is None:
            raise KeyError(run_id)
        _require_history_window(request, stored)
        run = await runner.rerun(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioSimulationRunResponse(run=run)


@router.post(
    "/strategy-studio/simulations/runs/{run_id}/suggested-sweep-rerun",
    response_model=StudioSimulationRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rerun_simulation_with_suggested_sweep(run_id: str, request: Request) -> StudioSimulationRunResponse:
    try:
        await _require_run_scope(request, run_id)
        runner = _runner(request)
        stored = await runner.repository.get_request(run_id)
        if stored is None:
            raise KeyError(run_id)
        _require_history_window(request, stored)
        run = await runner.rerun_with_suggested_sweep(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioSimulationRunResponse(run=run)


@router.post("/strategy-studio/simulations/runs/{run_id}/cancel", response_model=StudioSimulationRunResponse)
async def cancel_simulation_run(run_id: str, request: Request) -> StudioSimulationRunResponse:
    try:
        await _require_run_scope(request, run_id)
        run = await _runner(request).cancel_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioSimulationRunResponse(run=run)


@router.delete("/strategy-studio/simulations/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_simulation_run(run_id: str, request: Request) -> Response:
    tenant_id, user_id = _cloud_scope(request)
    deleted = await _runner(request).delete_runs([run_id], tenant_id=tenant_id, user_id=user_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/strategy-studio/simulations/runs/{run_id}/stream")
async def stream_simulation_run(run_id: str, request: Request) -> StreamingResponse:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        initial = await _simulation_stream_payload(request, runner, run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc

    async def event_stream():
        version = int(initial.get("streamVersion") or 0)
        yield f"event: progress\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
        initial_run = initial.get("run") or {}
        if str(initial_run.get("status") or "").lower() in {"completed", "failed", "cancelled"} and not _stream_has_active_ai_evaluation(initial):
            yield f"event: done\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
            return
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await runner.wait_for_update(run_id, last_version=version)
            except KeyError:
                break
            if payload is None:
                continue
            payload = await _append_ai_evaluation(request, payload, run_id)
            version = int(payload.get("streamVersion") or version)
            yield f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
            run = payload.get("run") or {}
            if str(run.get("status") or "").lower() in {"completed", "failed", "cancelled"} and not _stream_has_active_ai_evaluation(payload):
                yield f"event: done\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _simulation_stream_payload(
    request: Request,
    runner: StudioSimulationRunner,
    run_id: str,
) -> dict[str, object]:
    payload = await runner.progress_payload(run_id)
    return await _append_ai_evaluation(request, payload, run_id)


async def _append_ai_evaluation(
    request: Request,
    payload: dict[str, object],
    run_id: str,
) -> dict[str, object]:
    service = getattr(request.app.state, "strategy_studio_simulation_ai_evaluation_service", None)
    if isinstance(service, StudioSimulationAiEvaluationService):
        evaluation = await service.latest(run_id)
        payload = dict(payload)
        payload["aiEvaluation"] = evaluation
    return payload


def _stream_has_active_ai_evaluation(payload: dict[str, object]) -> bool:
    evaluation = payload.get("aiEvaluation")
    if not isinstance(evaluation, dict):
        return False
    return str(evaluation.get("status") or "") in {"queued", "running"}


@router.get("/strategy-studio/simulations/runs/{run_id}/logs", response_model=StudioSimulationLogsResponse)
async def get_simulation_logs(run_id: str, request: Request) -> StudioSimulationLogsResponse:
    try:
        await _require_run_scope(request, run_id)
        items = await _runner(request).get_logs(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioSimulationLogsResponse(runId=run_id, items=items, total=len(items))


@router.get("/strategy-studio/simulations/runs/{run_id}/stages", response_model=StudioSimulationStagesResponse)
async def get_simulation_stages(run_id: str, request: Request) -> StudioSimulationStagesResponse:
    try:
        await _require_run_scope(request, run_id)
        items = await _runner(request).get_stages(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioSimulationStagesResponse(runId=run_id, items=items, total=len(items))


@router.get("/strategy-studio/simulations/runs/{run_id}/signals")
async def get_simulation_signals(run_id: str, request: Request, limit: int = 500) -> dict[str, object]:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        await runner.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    items = await runner.repository.get_signal_events(run_id, limit=limit)
    return {"runId": run_id, "items": items, "total": len(items)}


@router.get("/strategy-studio/simulations/runs/{run_id}/risk-events")
async def get_simulation_risk_events(run_id: str, request: Request, limit: int = 500) -> dict[str, object]:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        await runner.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    items = await runner.repository.get_risk_events(run_id, limit=limit)
    return {"runId": run_id, "items": items, "total": len(items)}


@router.get("/strategy-studio/simulations/runs/{run_id}/exit-events")
async def get_simulation_exit_events(run_id: str, request: Request, limit: int = 500) -> dict[str, object]:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        await runner.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    items = await runner.repository.get_exit_events(run_id, limit=limit)
    return {"runId": run_id, "items": items, "total": len(items)}


@router.get("/strategy-studio/simulations/runs/{run_id}/order-events")
async def get_simulation_order_events(run_id: str, request: Request, limit: int = 500) -> dict[str, object]:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        await runner.get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    items = await runner.repository.get_order_events(run_id, limit=limit)
    return {"runId": run_id, "items": items, "total": len(items)}


@router.get("/strategy-studio/simulations/runs/{run_id}/report", response_model=StudioSimulationReportResponse)
async def get_simulation_report(run_id: str, request: Request) -> StudioSimulationReportResponse:
    try:
        await _require_run_scope(request, run_id)
        return await _runner(request).get_report(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.get("/strategy-studio/simulations/runs/{run_id}/report/summary", response_model=StudioSimulationReportSummaryResponse)
async def get_simulation_report_summary(run_id: str, request: Request) -> StudioSimulationReportSummaryResponse:
    try:
        await _require_run_scope(request, run_id)
        report = await _runner(request).get_report(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc
    return StudioSimulationReportSummaryResponse.model_validate(report.model_dump(mode="json", by_alias=True))


@router.get(
    "/strategy-studio/simulations/runs/{run_id}/recommendation-patch",
    response_model=StudioSimulationRecommendationPatchResponse,
)
async def get_simulation_recommendation_patch(
    run_id: str,
    request: Request,
) -> StudioSimulationRecommendationPatchResponse:
    try:
        await _require_run_scope(request, run_id)
        return await _runner(request).build_recommendation_patch(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation report not found") from exc


@router.get("/strategy-studio/simulations/runs/{run_id}/suggested-sweep")
async def get_simulation_suggested_sweep(run_id: str, request: Request) -> dict[str, object]:
    try:
        await _require_run_scope(request, run_id)
        return await _runner(request).build_suggested_sweep_preview(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation report not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/simulations/runs/{run_id}/ai-evaluation",
    response_model=StudioSimulationAiEvaluationResponse,
)
async def get_simulation_ai_evaluation(run_id: str, request: Request) -> StudioSimulationAiEvaluationResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).latest(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioSimulationAiEvaluationResponse(runId=run_id, evaluation=evaluation)


@router.post(
    "/strategy-studio/simulations/runs/{run_id}/ai-evaluation",
    response_model=StudioSimulationAiEvaluationGenerateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def generate_simulation_ai_evaluation(
    run_id: str,
    payload: StudioSimulationAiEvaluationGenerateRequest,
    request: Request,
) -> StudioSimulationAiEvaluationGenerateResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).generate(run_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioSimulationAiEvaluationGenerateResponse(
        ok=True,
        runId=run_id,
        evaluation=evaluation,
        error=None,
    )


@router.post(
    "/strategy-studio/simulations/runs/{run_id}/ai-evaluation/manual",
    response_model=StudioSimulationAiEvaluationGenerateResponse,
)
async def save_manual_simulation_ai_evaluation(
    run_id: str,
    payload: StudioSimulationAiEvaluationManualRequest,
    request: Request,
) -> StudioSimulationAiEvaluationGenerateResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).save_manual(run_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioSimulationAiEvaluationGenerateResponse(
        ok=True,
        runId=run_id,
        evaluation=evaluation,
        error=None,
    )
