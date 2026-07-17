"""HTTP routes for Strategy Studio workflow backtests."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse

from .backtest_runner import StudioBacktestRunner
from .backtest_evaluation_schemas import (
    StudioBacktestAiEvaluationGenerateRequest,
    StudioBacktestAiEvaluationGenerateResponse,
    StudioBacktestAiEvaluationManualSaveRequest,
    StudioBacktestAiEvaluationPatchResponse,
    StudioBacktestAiEvaluationResponse,
)
from .backtest_evaluation_service import StudioBacktestAiEvaluationService
from .backtest_schemas import (
    StudioBacktestBatchCreateRequest,
    StudioBacktestBatchPreviewRequest,
    StudioBacktestBatchPreviewResponse,
    StudioBacktestBatchResponse,
    StudioBacktestBulkDeleteRequest,
    StudioBacktestBulkDeleteResponse,
    StudioBacktestChartResponse,
    StudioBacktestCompareRequest,
    StudioBacktestCompareResponse,
    StudioBacktestCurvesResponse,
    StudioBacktestLogsResponse,
    StudioBacktestReportSummaryResponse,
    StudioBacktestRunCreateRequest,
    StudioBacktestRunResponse,
    StudioBacktestRunsResponse,
    StudioBacktestTradesResponse,
    StudioBacktestReportResponse,
)
from .monte_carlo_runner import StudioMonteCarloRunner

router = APIRouter(tags=["strategy-studio-backtests"])


def _runner(request: Request) -> StudioBacktestRunner:
    runner = getattr(request.app.state, "strategy_studio_backtest_runner", None)
    if not isinstance(runner, StudioBacktestRunner):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio backtest runner unavailable",
        )
    return runner


def _ai_evaluation_service(request: Request) -> StudioBacktestAiEvaluationService:
    service = getattr(request.app.state, "strategy_studio_backtest_ai_evaluation_service", None)
    if not isinstance(service, StudioBacktestAiEvaluationService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio backtest AI evaluation service unavailable",
        )
    return service


def _monte_carlo_runner(request: Request) -> StudioMonteCarloRunner | None:
    runner = getattr(request.app.state, "strategy_studio_monte_carlo_runner", None)
    return runner if isinstance(runner, StudioMonteCarloRunner) else None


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
    batch_backtest_enabled = str(request.headers.get("x-cloud-batch-backtest-enabled") or "").strip()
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
    if batch_backtest_enabled:
        context["__cloudBatchBacktestEnabled__"] = batch_backtest_enabled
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
    try:
        payload = await _runner(request).get_run_request_payload_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    worker_context = payload.get("workerContext") if isinstance(payload, dict) else None
    if not isinstance(worker_context, dict) or not _worker_context_matches_scope(worker_context, tenant_id, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")


def _with_worker_context(
    payload: StudioBacktestRunCreateRequest,
    request: Request,
) -> StudioBacktestRunCreateRequest:
    context = _cloud_worker_context(request)
    if not context:
        return payload
    merged = dict(payload.worker_context or {})
    merged.update(context)
    payload.worker_context = merged
    return payload


def _require_batch_backtest_entitlement(request: Request) -> None:
    enabled = str(request.headers.get("x-cloud-batch-backtest-enabled") or "").strip().lower()
    if enabled and enabled not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Batch backtests require Studio Pro.")


def _require_history_window(request: Request, payload: StudioBacktestRunCreateRequest) -> None:
    """Enforce the Cloud plan's complete historical window server-side."""
    raw_limit = str(request.headers.get("x-cloud-backtest-max-history-days") or "").strip()
    if not raw_limit:
        return
    try:
        max_days = int(raw_limit)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid backtest history entitlement")
    if max_days <= 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "subscription_required", "feature": "backtest_history"})
    requested_days = (payload.end_time - payload.start_time).total_seconds() / 86_400
    if requested_days > max_days:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "history_window_upgrade_required",
                "feature": "backtest_history",
                "maxHistoryDays": max_days,
                "requestedHistoryDays": int(requested_days),
            },
        )


def _require_batch_history_window(request: Request, payload: StudioBacktestBatchPreviewRequest | StudioBacktestBatchCreateRequest) -> None:
    """Apply the same server-side history guard to every batch candidate."""
    if isinstance(payload, StudioBacktestBatchPreviewRequest):
        for window in payload.windows:
            if not isinstance(window, dict):
                continue
            try:
                _require_history_window(
                    request,
                    StudioBacktestRunCreateRequest.model_validate(
                        {
                            "workflowId": payload.workflow_id,
                            "startTime": window.get("startTime"),
                            "endTime": window.get("endTime"),
                            "symbols": payload.symbols,
                            "timeframe": payload.timeframes[0] if payload.timeframes else "1m",
                        }
                    ),
                )
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid batch window") from exc
        return
    for item in payload.items:
        try:
            _require_history_window(request, StudioBacktestRunCreateRequest.model_validate(item))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid batch backtest item") from exc


@router.get("/strategy-studio/backtests/runs", response_model=StudioBacktestRunsResponse)
async def list_backtest_runs(
    request: Request,
    workflow_id: str | None = None,
    status: str | None = None,
    symbol: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> StudioBacktestRunsResponse:
    normalized_page = max(int(page or 1), 1)
    normalized_page_size = min(max(int(page_size or 10), 1), 100)
    tenant_id, user_id = _cloud_scope(request)
    items, total = await _runner(request).list_runs_page_async(
        workflow_id=workflow_id,
        status=status,
        symbol=symbol,
        tenant_id=tenant_id,
        user_id=user_id,
        page=normalized_page,
        page_size=normalized_page_size,
    )
    return StudioBacktestRunsResponse(
        items=items,
        total=total,
        page=normalized_page,
        pageSize=normalized_page_size,
    )


@router.post(
    "/strategy-studio/backtests/runs",
    response_model=StudioBacktestRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_backtest_run(
    payload: StudioBacktestRunCreateRequest,
    request: Request,
) -> StudioBacktestRunResponse:
    try:
        _require_history_window(request, payload)
        run = await _runner(request).create_run(_with_worker_context(payload, request))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioBacktestRunResponse(run=run)


@router.get("/strategy-studio/backtests/runs/{run_id}", response_model=StudioBacktestRunResponse)
async def get_backtest_run(run_id: str, request: Request) -> StudioBacktestRunResponse:
    try:
        await _require_run_scope(request, run_id)
        runner = _runner(request)
        run = await runner.get_run_async(run_id)
        request_payload = await runner.get_run_request_payload_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioBacktestRunResponse(run=run, request=request_payload)


@router.post(
    "/strategy-studio/backtests/runs/{run_id}/rerun",
    response_model=StudioBacktestRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rerun_backtest_run(run_id: str, request: Request) -> StudioBacktestRunResponse:
    try:
        await _require_run_scope(request, run_id)
        runner = _runner(request)
        stored = await runner.get_run_request_payload_async(run_id)
        _require_history_window(request, StudioBacktestRunCreateRequest.model_validate(stored))
        run = await runner.rerun(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioBacktestRunResponse(run=run)


@router.get("/strategy-studio/backtests/runs/{run_id}/stream")
async def stream_backtest_run(run_id: str, request: Request) -> StreamingResponse:
    runner = _runner(request)
    try:
        await _require_run_scope(request, run_id)
        initial = await runner.progress_payload_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc

    async def event_stream():
        version = int(initial.get("streamVersion") or 0)
        yield f"event: progress\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
        initial_run = initial.get("run") or {}
        if str(initial_run.get("status") or "").lower() in {"completed", "passed", "failed", "cancelled"}:
            yield f"event: done\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
            return
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await runner.wait_for_update(run_id, last_version=version)
            except KeyError:
                break
            version = int(payload.get("streamVersion") or version)
            yield f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
            run = payload.get("run") or {}
            if str(run.get("status") or "").lower() in {"completed", "passed", "failed", "cancelled"}:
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


@router.post("/strategy-studio/backtests/runs/{run_id}/cancel", response_model=StudioBacktestRunResponse)
async def cancel_backtest_run(run_id: str, request: Request) -> StudioBacktestRunResponse:
    try:
        await _require_run_scope(request, run_id)
        run = await _runner(request).cancel_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioBacktestRunResponse(run=run)


@router.delete("/strategy-studio/backtests/runs/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_backtest_run(run_id: str, request: Request) -> Response:
    tenant_id, user_id = _cloud_scope(request)
    deleted = await _runner(request).delete_runs([run_id], tenant_id=tenant_id, user_id=user_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/strategy-studio/backtests/runs/delete", response_model=StudioBacktestBulkDeleteResponse)
async def delete_backtest_runs(
    payload: StudioBacktestBulkDeleteRequest,
    request: Request,
) -> StudioBacktestBulkDeleteResponse:
    tenant_id, user_id = _cloud_scope(request)
    deleted = await _runner(request).delete_runs(payload.run_ids, tenant_id=tenant_id, user_id=user_id)
    return StudioBacktestBulkDeleteResponse(deleted=deleted, total=len(deleted))


@router.get("/strategy-studio/backtests/runs/{run_id}/logs", response_model=StudioBacktestLogsResponse)
async def get_backtest_logs(run_id: str, request: Request) -> StudioBacktestLogsResponse:
    try:
        await _require_run_scope(request, run_id)
        items = await _runner(request).get_logs_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioBacktestLogsResponse(runId=run_id, items=items, total=len(items))


@router.get("/strategy-studio/backtests/runs/{run_id}/trades", response_model=StudioBacktestTradesResponse)
async def get_backtest_trades(
    run_id: str,
    request: Request,
    offset: int = 0,
    limit: int = 200,
    sort_by: str = "index",
    sort_order: str = "asc",
) -> StudioBacktestTradesResponse:
    try:
        await _require_run_scope(request, run_id)
        items, total = await _runner(request).get_trades_page_async(
            run_id,
            offset=offset,
            limit=limit,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioBacktestTradesResponse(runId=run_id, items=items, total=total)


@router.get("/strategy-studio/backtests/runs/{run_id}/report", response_model=StudioBacktestReportResponse)
async def get_backtest_report(run_id: str, request: Request) -> StudioBacktestReportResponse:
    try:
        await _require_run_scope(request, run_id)
        return await _runner(request).get_report_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.get("/strategy-studio/backtests/runs/{run_id}/report/summary", response_model=StudioBacktestReportSummaryResponse)
async def get_backtest_report_summary(run_id: str, request: Request) -> StudioBacktestReportSummaryResponse:
    try:
        await _require_run_scope(request, run_id)
        return await _runner(request).get_report_summary_async(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.get("/strategy-studio/backtests/runs/{run_id}/curves", response_model=StudioBacktestCurvesResponse)
async def get_backtest_curves(run_id: str, request: Request) -> StudioBacktestCurvesResponse:
    try:
        await _require_run_scope(request, run_id)
        return StudioBacktestCurvesResponse(runId=run_id, curves=await _runner(request).get_curves_async(run_id))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Curves not found") from exc


@router.get("/strategy-studio/backtests/runs/{run_id}/chart", response_model=StudioBacktestChartResponse)
async def get_backtest_chart(
    run_id: str,
    request: Request,
    offset: int = 0,
    limit: int = 500,
) -> StudioBacktestChartResponse:
    try:
        await _require_run_scope(request, run_id)
        return StudioBacktestChartResponse(
            runId=run_id,
            chart=await _runner(request).get_chart_async(run_id, offset=offset, limit=limit),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chart not found") from exc


@router.get(
    "/strategy-studio/backtests/runs/{run_id}/ai-evaluation",
    response_model=StudioBacktestAiEvaluationResponse,
)
async def get_backtest_ai_evaluation(run_id: str, request: Request) -> StudioBacktestAiEvaluationResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).latest(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    return StudioBacktestAiEvaluationResponse(runId=run_id, evaluation=evaluation)


@router.get(
    "/strategy-studio/backtests/runs/{run_id}/ai-evaluation/strategy-patch",
    response_model=StudioBacktestAiEvaluationPatchResponse,
)
async def get_backtest_ai_evaluation_strategy_patch(
    run_id: str,
    request: Request,
) -> StudioBacktestAiEvaluationPatchResponse:
    try:
        await _require_run_scope(request, run_id)
        return await _ai_evaluation_service(request).build_strategy_patch(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc


@router.post(
    "/strategy-studio/backtests/runs/{run_id}/ai-evaluation",
    response_model=StudioBacktestAiEvaluationGenerateResponse,
)
async def generate_backtest_ai_evaluation(
    run_id: str,
    payload: StudioBacktestAiEvaluationGenerateRequest,
    request: Request,
) -> StudioBacktestAiEvaluationGenerateResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).generate(run_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    ok = str(evaluation.get("status") or "") == "evaluated"
    return StudioBacktestAiEvaluationGenerateResponse(
        ok=ok,
        runId=run_id,
        evaluation=evaluation,
        error=None if ok else str(evaluation.get("error") or "Backtest AI evaluation failed"),
    )


@router.put(
    "/strategy-studio/backtests/runs/{run_id}/ai-evaluation",
    response_model=StudioBacktestAiEvaluationGenerateResponse,
)
async def save_backtest_ai_evaluation(
    run_id: str,
    payload: StudioBacktestAiEvaluationManualSaveRequest,
    request: Request,
) -> StudioBacktestAiEvaluationGenerateResponse:
    try:
        await _require_run_scope(request, run_id)
        evaluation = await _ai_evaluation_service(request).save_manual(run_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioBacktestAiEvaluationGenerateResponse(
        ok=True,
        runId=run_id,
        evaluation=evaluation,
        error=None,
    )


@router.post("/strategy-studio/backtests/compare", response_model=StudioBacktestCompareResponse)
async def compare_backtests(
    payload: StudioBacktestCompareRequest,
    request: Request,
) -> StudioBacktestCompareResponse:
    try:
        for run_id in payload.run_ids:
            await _require_run_scope(request, run_id)
        response = await _runner(request).compare_async(payload)
        mc_runner = _monte_carlo_runner(request)
        if mc_runner is not None:
            response = await mc_runner.enrich_backtest_compare(response)
        return response
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.post("/strategy-studio/backtests/batches/preview", response_model=StudioBacktestBatchPreviewResponse)
async def preview_backtest_batch(
    payload: StudioBacktestBatchPreviewRequest,
    request: Request,
) -> StudioBacktestBatchPreviewResponse:
    _require_batch_backtest_entitlement(request)
    _require_batch_history_window(request, payload)
    return _runner(request).preview_batch(payload)


@router.post(
    "/strategy-studio/backtests/batches",
    response_model=StudioBacktestBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_backtest_batch(
    payload: StudioBacktestBatchCreateRequest,
    request: Request,
) -> StudioBacktestBatchResponse:
    try:
        _require_batch_backtest_entitlement(request)
        _require_batch_history_window(request, payload)
        context = _cloud_worker_context(request)
        if context:
            for item in payload.items:
                worker_context = item.get("workerContext")
                if not isinstance(worker_context, dict):
                    worker_context = {}
                merged_context = dict(worker_context)
                merged_context.update(context)
                item["workerContext"] = merged_context
        return await _runner(request).create_batch(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/strategy-studio/backtests/ee-variants")
async def list_ee_variants() -> dict[str, object]:
    return {
        "items": [
            {"id": "spec", "name": "Spec EE", "source": "spec"},
            {"id": "inline", "name": "Inline EE JSON", "source": "inline"},
        ]
    }
