"""API routes for the Simulation service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from ati_shared_sdk.common.monte_carlo import run_monte_carlo
from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloReport

from .schemas import (
    LocalMonteCarloAnalysisRequest,
    SimEstimateRequest,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunDetailResponse,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)
from .service import SimulationService
from .perpetual import PerpetualEconomicRequest, evaluate_perpetual_economics

router = APIRouter(tags=["simulation"])


def _service(request: Request) -> SimulationService:
    service = getattr(request.app.state, "simulation_service", None)
    if not isinstance(service, SimulationService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Simulation service is not configured",
        )
    return service


@router.get("/healthz", summary="Simulation service liveness probe")
async def healthz() -> dict[str, object]:
    return {"status": "ok"}


@router.get("/readyz", summary="Simulation service readiness probe")
async def readyz(request: Request) -> dict[str, object]:
    service = _service(request)
    return {"status": "ready", "dry_run_default": service.settings.dry_run_default}


@router.post(
    "/sim/monte-carlo/analyze",
    response_model=MonteCarloReport,
    summary="Run local Monte Carlo analysis with the shared engine",
)
async def run_local_monte_carlo(payload: LocalMonteCarloAnalysisRequest) -> MonteCarloReport:
    analysis_id = payload.analysisId or f"local_mc_{payload.inputSet.source_run_id}"
    if payload.inputSet.source_type not in {"local_simulation", "studio_simulation", "backtest"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported Monte Carlo source type")
    return run_monte_carlo(
        analysis_id=analysis_id,
        input_set=payload.inputSet,
        config=payload.config,
    )


@router.post("/sim/estimate", response_model=SimEstimateResponse, summary="Estimate simulation outcome")
async def estimate(payload: SimEstimateRequest, request: Request) -> SimEstimateResponse:
    service = _service(request)
    return await service.estimate(payload)


@router.post("/sim/perpetual/evaluate", summary="Evaluate Phase 5 perpetual economics")
async def evaluate_perpetual(payload: PerpetualEconomicRequest) -> dict[str, object]:
    return evaluate_perpetual_economics(payload)


@router.post("/sim/runs", response_model=SimRunStatusResponse, summary="Create an async simulation run")
async def create_run(payload: SimRunCreateRequest, request: Request) -> SimRunStatusResponse:
    service = _service(request)
    return await service.create_run(payload)


@router.get("/sim/runs", response_model=list[SimRunStatusResponse], summary="List recent simulation runs")
async def list_runs(
    request: Request,
    limit: int = 20,
    sim_run_id: str | None = None,
    decision_trace_id: str | None = None,
    status: str | None = None,
    symbol: str | None = None,
    strategy_id: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
) -> list[SimRunStatusResponse]:
    service = _service(request)
    return await service.list_runs(
        limit=limit,
        sim_run_id=sim_run_id,
        decision_trace_id=decision_trace_id,
        status=status,
        symbol=symbol,
        strategy_id=strategy_id,
        created_from=created_from,
        created_to=created_to,
    )


@router.get(
    "/sim/runs/detailed",
    response_model=list[SimRunDetailResponse],
    summary="List recent simulation runs with result payloads",
)
async def list_run_details(
    request: Request,
    limit: int = 20,
    sim_run_id: str | None = None,
    decision_trace_id: str | None = None,
    status: str | None = None,
    symbol: str | None = None,
    strategy_id: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
) -> list[SimRunDetailResponse]:
    service = _service(request)
    return await service.list_run_details(
        limit=limit,
        sim_run_id=sim_run_id,
        decision_trace_id=decision_trace_id,
        status=status,
        symbol=symbol,
        strategy_id=strategy_id,
        created_from=created_from,
        created_to=created_to,
    )


@router.get("/sim/runs/{sim_run_id}", response_model=SimRunStatusResponse, summary="Get simulation run status")
async def get_run(sim_run_id: str, request: Request) -> SimRunStatusResponse:
    service = _service(request)
    record = await service.get_run(sim_run_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation run not found")
    return record


@router.get(
    "/sim/runs/{sim_run_id}/result",
    response_model=SimRunResultResponse,
    summary="Get simulation run result",
)
async def get_run_result(sim_run_id: str, request: Request) -> SimRunResultResponse:
    service = _service(request)
    record = await service.get_run_result(sim_run_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation run not found")
    return record


@router.post(
    "/sim/runs/{sim_run_id}/cancel",
    response_model=SimRunStatusResponse,
    summary="Cancel a simulation run",
)
async def cancel_run(sim_run_id: str, request: Request) -> SimRunStatusResponse:
    service = _service(request)
    record = await service.cancel_run(sim_run_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation run not found")
    return record


@router.get("/sim/templates", response_model=list[SimTemplatePayload], summary="List templates")
async def list_templates(request: Request) -> list[SimTemplatePayload]:
    service = _service(request)
    return await service.list_templates()


@router.post("/sim/templates", response_model=SimTemplatePayload, summary="Upsert template")
async def upsert_template(payload: SimTemplatePayload, request: Request) -> SimTemplatePayload:
    service = _service(request)
    return await service.upsert_template(payload)


@router.delete("/sim/templates/{template_id}", summary="Delete template")
async def delete_template(template_id: str, request: Request) -> dict[str, bool]:
    service = _service(request)
    deleted = await service.delete_template(template_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulation template not found")
    return {"deleted": True}
