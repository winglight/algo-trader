"""Endpoints for evaluating orders and positions against risk rules."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from ..schemas import (
    OrderEvaluationPayload,
    OrderEvaluationResponse,
    PositionEvaluationPayload,
    RiskEventModel,
)

__all__ = ["router"]

router = APIRouter(prefix="/risk", tags=["evaluation"])


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


@router.post("/evaluate/order", summary="Evaluate an order submission")
async def evaluate_order(payload: OrderEvaluationPayload, request: Request) -> OrderEvaluationResponse:
    service = _get_service(request)
    decision = await service.evaluate_order(payload.to_context())
    return OrderEvaluationResponse.from_decision(decision)


@router.post(
    "/evaluate/position",
    summary="Evaluate an open position and return triggered events",
)
async def evaluate_position(
    payload: PositionEvaluationPayload, request: Request
) -> dict[str, list[RiskEventModel]]:
    service = _get_service(request)
    events = await service.evaluate_position(payload.to_context())
    return {"events": [RiskEventModel.from_domain(event) for event in events]}
