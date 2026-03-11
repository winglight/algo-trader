"""Endpoints for evaluating orders and positions against risk rules."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, status

from src.common.orders import OrderSide
from src.risk.engine import RiskDecision
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service.global_state import GlobalRiskCache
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


def _resolve_halt_until_active(halt_until: object) -> tuple[bool, str | None]:
    if not isinstance(halt_until, str):
        return False, None
    token = halt_until.strip()
    if not token:
        return False, None
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return False, token
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < parsed.astimezone(timezone.utc), token


async def _build_global_halt_decision(
    payload: OrderEvaluationPayload,
    request: Request,
) -> RiskDecision | None:
    runtime = getattr(request.app.state, "global_runtime", None)
    daily_halt = False
    halt_until: str | None = None
    if runtime is not None:
        diagnostics = await runtime.describe_halt_status()
        daily_halt = bool(diagnostics.get("daily_halt"))
        raw_halt_until = diagnostics.get("halt_until")
        halt_until = str(raw_halt_until).strip() or None if raw_halt_until is not None else None
    else:
        manager = getattr(request.app.state, "redis_manager", None)
        if manager is None:
            return None
        cache = GlobalRiskCache(manager)
        daily_halt = await cache.is_daily_halt()
        halt_until = await cache.get_halt_until()

    halt_until_active, halt_until_text = _resolve_halt_until_active(halt_until)
    if not daily_halt and not halt_until_active:
        return None

    if daily_halt and halt_until_text:
        message = f"Global halt is active; order submission is blocked until {halt_until_text}"
        rule_id = "global_halt:daily"
    elif daily_halt:
        message = "Global halt is active; order submission is blocked until it is cleared"
        rule_id = "global_halt:daily"
    else:
        message = f"Global halt is active; order submission is blocked until {halt_until_text}"
        rule_id = "global_halt:until"

    side = payload.side if isinstance(payload.side, OrderSide) else None
    event = RiskEvent(
        rule_id=rule_id,
        symbol=payload.symbol,
        message=message,
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics={
            "daily_halt": str(daily_halt).lower(),
            "halt_until": halt_until_text,
        },
        actions=(
            RiskAction(
                action=RiskActionType.BLOCK_ORDER,
                symbol=payload.symbol,
                side=side,
                quantity=payload.quantity,
                description="Block order while global halt is active",
            ),
        ),
    )
    return RiskDecision(
        permitted=False,
        reason="risk_global_halt",
        events=(event,),
    )


@router.post("/evaluate/order", summary="Evaluate an order submission")
async def evaluate_order(payload: OrderEvaluationPayload, request: Request) -> OrderEvaluationResponse:
    service = _get_service(request)
    fallback_position = None
    if payload.current_position is None:
        fallback_position = await service.resolve_current_position(payload.symbol)
    global_halt_decision = await _build_global_halt_decision(payload, request)
    if global_halt_decision is not None:
        return OrderEvaluationResponse.from_decision(global_halt_decision)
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
