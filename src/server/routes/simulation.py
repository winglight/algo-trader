"""Proxy routes that aggregate the standalone Simulation service."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.server.license import require_runtime_entitlement, require_service_license
from src.server.risk import RiskServiceClient
from src.server.security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceClient
from src.server.simulation import (
    SimEstimateRequest,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunDetailResponse,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
    SimulationServiceClient,
    SimulationServiceResponseError,
    SimulationServiceUnavailable,
)

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/sim", tags=["simulation"])
compat_router = APIRouter(prefix="/api", tags=["simulation"], include_in_schema=False)


def _get_simulation_client(request: Request) -> SimulationServiceClient:
    require_service_license(request, "simulation", label="simulation")
    require_runtime_entitlement(request, "local_trading.simulation.enabled", label="Runtime simulation")
    client = getattr(request.app.state, "simulation_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Simulation service client is not configured",
        )
    return client


def _get_risk_client(request: Request) -> RiskServiceClient | None:
    client = getattr(request.app.state, "risk_client", None)
    if isinstance(client, RiskServiceClient):
        return client
    return None


def _get_strategy_client(request: Request) -> StrategyServiceClient | None:
    client = getattr(request.app.state, "strategy_client", None)
    if isinstance(client, StrategyServiceClient):
        return client
    return None


def _handle_response_error(exc: SimulationServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Simulation service returned an error",
    )


@router.post(
    "/estimate",
    response_model=SimEstimateResponse,
    summary="Run a synchronous simulation estimate",
)
async def estimate(
    payload: SimEstimateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimEstimateResponse:
    client = _get_simulation_client(request)
    try:
        return await client.estimate(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/runs",
    response_model=SimRunStatusResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an asynchronous simulation run",
)
async def create_run(
    payload: SimRunCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.create_run(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs",
    response_model=list[SimRunStatusResponse],
    summary="List recent simulation runs",
)
async def list_runs(
    request: Request,
    limit: int = 20,
    sim_run_id: str | None = None,
    decision_trace_id: str | None = None,
    run_status: str | None = Query(default=None, alias="status"),
    symbol: str | None = None,
    strategy_id: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimRunStatusResponse]:
    client = _get_simulation_client(request)
    try:
        return await client.list_runs(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=run_status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs/detailed",
    response_model=list[SimRunDetailResponse],
    summary="List recent simulation runs with result payloads",
)
async def list_run_details(
    request: Request,
    limit: int = 20,
    sim_run_id: str | None = None,
    decision_trace_id: str | None = None,
    run_status: str | None = Query(default=None, alias="status"),
    symbol: str | None = None,
    strategy_id: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimRunDetailResponse]:
    client = _get_simulation_client(request)
    try:
        return await client.list_run_details(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=run_status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/strategy-runtime/runs",
    summary="List strategy-level runtime simulation records",
)
async def list_strategy_runtime_simulations(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    strategy_client = _get_strategy_client(request)
    if strategy_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy service client is not configured",
        )
    try:
        payload = await strategy_client.list_runtime_simulations(
            limit=limit,
            symbol=symbol,
            strategy=strategy,
            status=status_filter,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Strategy runtime simulation records are unavailable: {exc}",
        ) from exc

    if not isinstance(payload, dict) or payload.get("scope") != "strategy_runtime":
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Strategy service returned an invalid runtime simulation payload",
        )
    payload.setdefault("ordersScanned", 0)
    return payload


@router.get(
    "/runs/{sim_run_id}",
    response_model=SimRunStatusResponse,
    summary="Get simulation run status",
)
async def get_run(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.get_run(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/runs/{sim_run_id}/result",
    response_model=SimRunResultResponse,
    summary="Get simulation run result",
)
async def get_run_result(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunResultResponse:
    client = _get_simulation_client(request)
    try:
        return await client.get_run_result(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/runs/{sim_run_id}/cancel",
    response_model=SimRunStatusResponse,
    summary="Cancel a simulation run",
)
async def cancel_run(
    sim_run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimRunStatusResponse:
    client = _get_simulation_client(request)
    try:
        return await client.cancel_run(sim_run_id)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/templates",
    response_model=list[SimTemplatePayload],
    summary="List simulation templates",
)
async def list_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SimTemplatePayload]:
    client = _get_simulation_client(request)
    try:
        return await client.list_templates()
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/templates",
    response_model=SimTemplatePayload,
    summary="Upsert a simulation template",
)
async def upsert_template(
    payload: SimTemplatePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> SimTemplatePayload:
    client = _get_simulation_client(request)
    try:
        return await client.upsert_template(payload)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/templates/{template_id}",
    summary="Delete a simulation template",
)
async def delete_template(
    template_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, bool]:
    client = _get_simulation_client(request)
    try:
        await client.delete_template(template_id)
        return {"deleted": True}
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/analytics/counterfactual",
    summary="Return recent counterfactual rows derived from simulation runs",
)
async def counterfactual_analytics(
    request: Request,
    limit: int = 20,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_simulation_client(request)
    try:
        runs = await client.list_run_details(limit=limit)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    rows: list[dict[str, Any]] = []
    for run in runs:
        summary = run.result.summary if run.result else {}
        plan = (
            run.result.recommendations.get("suggested_exec_plan", {})
            if run.result
            else {}
        )
        fallback = plan.get("fallback", {}) if isinstance(plan, dict) else {}
        trade_candidate = run.trade_candidate if isinstance(run.trade_candidate, dict) else {}
        rows.append(
            {
                "id": run.sim_run_id,
                "decision_trace_id": run.decision_trace_id or "-",
                "symbol": str(trade_candidate.get("symbol") or "-"),
                "delta_expected_pnl": summary.get("ev_pnl", summary.get("expected_value")),
                "delta_expected_slippage": summary.get("expected_slippage"),
                "delta_fill_prob": summary.get("fill_prob_30s", summary.get("fill_prob")),
                "market_fallback": (
                    isinstance(fallback, dict)
                    and str(fallback.get("order_type", "")).upper() == "MARKET"
                ),
                "created_at": run.created_at,
            }
        )
    return {"items": rows}


@router.get(
    "/analytics/dry-run",
    summary="Return dry-run metrics and comparison rows",
)
async def dry_run_analytics(
    request: Request,
    limit: int = 20,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_simulation_client(request)
    risk_client = _get_risk_client(request)
    try:
        runs = await client.list_run_details(limit=limit)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    intents = ()
    if risk_client is not None:
        try:
            intents = await risk_client.list_exit_intents(limit=limit)
        except Exception:
            intents = ()
    intent_by_sim_run_id: dict[str, Any] = {}
    for intent in intents:
        simulation = getattr(intent, "simulation", None)
        if not isinstance(simulation, dict):
            continue
        sim_run_id = str(simulation.get("sim_run_id") or "").strip()
        if sim_run_id:
            intent_by_sim_run_id[sim_run_id] = intent
    comparison_rows: list[dict[str, Any]] = []
    dry_run_count = 0
    for index, run in enumerate(runs):
        summary = run.result.summary if run.result else {}
        matching_intent = intent_by_sim_run_id.get(run.sim_run_id)
        if matching_intent is None:
            matching_intent = intents[index] if index < len(intents) else None
        is_dry_run = bool(
            matching_intent
            and matching_intent.simulation
            and isinstance(matching_intent.simulation, dict)
            and matching_intent.simulation.get("dry_run")
        )
        if is_dry_run:
            dry_run_count += 1
        comparison_rows.append(
            {
                "time": run.created_at,
                "symbol": getattr(matching_intent, "symbol", "-"),
                "decision_trace_id": getattr(matching_intent, "decision_trace_id", "-"),
                "sim_run_id": run.sim_run_id,
                "exec_plan_id": run.result.exec_plan_id if run.result else "-",
                "mode": "Dry-Run" if is_dry_run else "Live",
                "order_status": (
                    getattr(matching_intent, "order", {}).get("status", "Not Submitted")
                    if matching_intent and isinstance(matching_intent.order, dict)
                    else "Not Submitted"
                ),
                "expected_value": summary.get("ev_pnl", summary.get("expected_value")),
                "p_loss": summary.get("p_loss"),
            }
        )
    values = [
        float(item["expected_value"])
        for item in comparison_rows
        if item["expected_value"] is not None
    ]
    slippages = [
        float(run.result.summary.get("expected_slippage"))
        for run in runs
        if run.result and run.result.summary.get("expected_slippage") is not None
    ]
    fill_probs = [
        float(run.result.summary.get("fill_prob_30s", run.result.summary.get("fill_prob")))
        for run in runs
        if run.result
        and run.result.summary.get("fill_prob_30s", run.result.summary.get("fill_prob")) is not None
    ]
    avg = lambda items: (sum(items) / len(items)) if items else None
    return {
        "metrics": {
            "delta_expected_pnl": avg(values),
            "delta_expected_slippage": avg(slippages),
            "fill_prob_gap": avg(fill_probs),
            "risk_reduction_score": (
                (avg(values) - avg(slippages))
                if avg(values) is not None and avg(slippages) is not None
                else None
            ),
            "would_use_market_fallback": sum(
                1
                for run in runs
                if run.result
                and isinstance(
                    run.result.recommendations.get("suggested_exec_plan", {}),
                    dict,
                )
                and str(
                    (
                        run.result.recommendations.get("suggested_exec_plan", {})
                        .get("fallback", {})
                        .get("order_type", "")
                    )
                ).upper()
                == "MARKET"
            ),
            "would_reduce": dry_run_count,
            "would_block": 0,
            "would_accelerate_exit": sum(
                1
                for run in runs
                if run.result
                and str(run.result.recommendations.get("exit_urgency", "")).lower() == "high"
            ),
        },
        "items": comparison_rows,
    }


@router.get(
    "/analytics/audit",
    summary="Return audit-like aggregated insights for simulation runs",
)
async def audit_analytics(
    request: Request,
    limit: int = 20,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_simulation_client(request)
    risk_client = _get_risk_client(request)
    try:
        runs = await client.list_run_details(limit=limit)
    except SimulationServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except SimulationServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    intents = ()
    if risk_client is not None:
        try:
            intents = await risk_client.list_exit_intents(limit=limit)
        except Exception:
            intents = ()
    intent_by_sim_run_id: dict[str, Any] = {}
    for intent in intents:
        simulation = getattr(intent, "simulation", None)
        if not isinstance(simulation, dict):
            continue
        sim_run_id = str(simulation.get("sim_run_id") or "").strip()
        if sim_run_id:
            intent_by_sim_run_id[sim_run_id] = intent
    items: list[dict[str, Any]] = []
    for index, run in enumerate(runs):
        intent = intent_by_sim_run_id.get(run.sim_run_id)
        if intent is None:
            intent = intents[index] if index < len(intents) else None
        items.append(
            {
                "sim_run_id": run.sim_run_id,
                "decision_trace_id": getattr(intent, "decision_trace_id", "-"),
                "exec_plan_id": run.result.exec_plan_id if run.result else "-",
                "mode": (
                    "dry-run"
                    if intent
                    and intent.simulation
                    and isinstance(intent.simulation, dict)
                    and intent.simulation.get("dry_run")
                    else "live"
                ),
                "status": run.status,
                "audit_status": "recorded",
                "created_at": run.created_at,
            }
        )
    return {
        "summary": {
            "total": len(items),
            "dry_run": sum(1 for item in items if item["mode"] == "dry-run"),
            "live": sum(1 for item in items if item["mode"] == "live"),
        },
        "items": items,
    }


compat_router.include_router(router)
