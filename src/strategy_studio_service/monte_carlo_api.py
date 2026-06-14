"""HTTP routes for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from .monte_carlo_runner import StudioMonteCarloRunner
from .monte_carlo_schemas import (
    StudioMonteCarloAnalysesResponse,
    StudioMonteCarloAnalysisCreateRequest,
    StudioMonteCarloAnalysisResponse,
    StudioMonteCarloReportResponse,
)

router = APIRouter(tags=["strategy-studio-monte-carlo"])


def _runner(request: Request) -> StudioMonteCarloRunner:
    runner = getattr(request.app.state, "strategy_studio_monte_carlo_runner", None)
    if not isinstance(runner, StudioMonteCarloRunner):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio Monte Carlo runner unavailable",
        )
    return runner


@router.post(
    "/strategy-studio/monte-carlo/analyses",
    response_model=StudioMonteCarloAnalysisResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_monte_carlo_analysis(
    payload: StudioMonteCarloAnalysisCreateRequest,
    request: Request,
) -> StudioMonteCarloAnalysisResponse:
    try:
        analysis = await _runner(request).create_analysis(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source run not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioMonteCarloAnalysisResponse(analysis=analysis)


@router.get("/strategy-studio/monte-carlo/analyses", response_model=StudioMonteCarloAnalysesResponse)
async def list_monte_carlo_analyses(
    request: Request,
    source_type: str | None = None,
    source_run_id: str | None = None,
) -> StudioMonteCarloAnalysesResponse:
    return await _runner(request).list_analyses(source_type=source_type, source_run_id=source_run_id)


@router.get("/strategy-studio/monte-carlo/analyses/{analysis_id}", response_model=StudioMonteCarloAnalysisResponse)
async def get_monte_carlo_analysis(analysis_id: str, request: Request) -> StudioMonteCarloAnalysisResponse:
    try:
        analysis = await _runner(request).get_analysis(analysis_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found") from exc
    return StudioMonteCarloAnalysisResponse(analysis=analysis)


@router.get("/strategy-studio/monte-carlo/analyses/{analysis_id}/stream")
async def stream_monte_carlo_analysis(analysis_id: str, request: Request) -> StreamingResponse:
    runner = _runner(request)
    try:
        initial = await runner.stream_payload(analysis_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found") from exc

    async def event_stream():
        version = int(initial.get("streamVersion") or 0)
        yield f"event: progress\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
        initial_analysis = initial.get("analysis") or {}
        if str(initial_analysis.get("status") or "").lower() in {"completed", "failed", "cancelled", "blocked"}:
            yield f"event: done\ndata: {json.dumps(initial, ensure_ascii=False, default=str)}\n\n"
            return
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await runner.wait_for_update(analysis_id, last_version=version)
            except KeyError:
                break
            version = int(payload.get("streamVersion") or version)
            yield f"event: progress\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
            analysis = payload.get("analysis") or {}
            if str(analysis.get("status") or "").lower() in {"completed", "failed", "cancelled", "blocked"}:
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


@router.get("/strategy-studio/monte-carlo/analyses/{analysis_id}/report", response_model=StudioMonteCarloReportResponse)
async def get_monte_carlo_report(analysis_id: str, request: Request) -> StudioMonteCarloReportResponse:
    try:
        report = await _runner(request).get_report(analysis_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc
    return StudioMonteCarloReportResponse(analysisId=analysis_id, report=report)


@router.post("/strategy-studio/monte-carlo/analyses/{analysis_id}/cancel", response_model=StudioMonteCarloAnalysisResponse)
async def cancel_monte_carlo_analysis(analysis_id: str, request: Request) -> StudioMonteCarloAnalysisResponse:
    try:
        analysis = await _runner(request).cancel(analysis_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found") from exc
    return StudioMonteCarloAnalysisResponse(analysis=analysis)


@router.post(
    "/strategy-studio/monte-carlo/analyses/{analysis_id}/rerun",
    response_model=StudioMonteCarloAnalysisResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def rerun_monte_carlo_analysis(analysis_id: str, request: Request) -> StudioMonteCarloAnalysisResponse:
    try:
        analysis = await _runner(request).rerun(analysis_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StudioMonteCarloAnalysisResponse(analysis=analysis)
