"""Endpoints for evaluating orders and positions against risk rules."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from src.risk_service.schemas import (
    OrderEvaluationPayload,
    OrderEvaluationResponse,
    PositionEvaluationPayload,
    RiskEventModel,
)
from src.risk_service.state import compute_unrealized_pnl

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
    fallback_position = None
    if payload.current_position is None:
        fallback_position = await service.resolve_current_position(payload.symbol)
    decision = await service.evaluate_order(
        payload.to_context(fallback_position=fallback_position)
    )
    return OrderEvaluationResponse.from_decision(decision)


@router.post(
    "/evaluate/position",
    summary="Evaluate an open position and return triggered events",
)
async def evaluate_position(
    payload: PositionEvaluationPayload, request: Request
) -> dict[str, list[RiskEventModel]]:
    service = _get_service(request)
    fallback_price = None
    fallback_unrealized = None
    resolved_price = await service.resolve_market_price(payload.symbol)
    if payload.market_price is None:
        fallback_price = resolved_price
    if payload.unrealized_pnl is None and resolved_price is not None:
        fallback_unrealized = compute_unrealized_pnl(
            payload.quantity,
            payload.avg_cost,
            resolved_price,
            symbol=payload.symbol,
        )
    events = await service.evaluate_position(
        payload.to_context(
            fallback_price=fallback_price,
            fallback_unrealized=fallback_unrealized,
        )
    )
    return {"events": [RiskEventModel.from_domain(event) for event in events]}
