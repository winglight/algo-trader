"""HTTP routes for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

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
