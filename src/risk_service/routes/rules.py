"""Risk rule CRUD endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from ..schemas import (
    RiskEventModel,
    RiskRuleCreatePayload,
    RiskRulePayload,
    RiskRuleResponse,
)
from ..service import RiskRuleConflictError
from ...risk.models import RiskActionType

__all__ = ["router"]

router = APIRouter(prefix="/risk", tags=["rules"])


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


@router.get("/rules", summary="List configured risk rules")
async def list_rules(request: Request) -> dict[str, object]:
    service = _get_service(request)
    rules = await service.list_rules()
    return {"items": [RiskRulePayload.from_domain(rule) for rule in rules]}


@router.get("/rules/{rule_uid}", summary="Retrieve a single rule")
async def get_rule(rule_uid: str, request: Request) -> RiskRuleResponse:
    service = _get_service(request)
    rule = await service.get_rule(rule_uid)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Rule not found")
    return RiskRuleResponse(rule=RiskRulePayload.from_domain(rule))


@router.get("/rules/{rule_uid}/events", summary="List recent events for a rule")
async def list_rule_events(
    rule_uid: str,
    request: Request,
    limit: int = Query(20, ge=1, le=200),
    action: str | None = Query(
        None,
        description="Optional action filter, e.g. close_position",
    ),
) -> dict[str, object]:
    service = _get_service(request)
    rule = await service.get_rule(rule_uid)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Rule not found")
    action_filter = None
    if action is not None:
        try:
            action_filter = RiskActionType(action)
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid action filter",
            ) from exc
    events = await service.list_recent_events_for_rule(
        rule.uid, limit=limit, action=action_filter
    )
    return {"items": [RiskEventModel.from_domain(event) for event in events]}


@router.post(
    "/rules",
    status_code=status.HTTP_201_CREATED,
    summary="Create or replace a rule",
)
async def create_rule(
    payload: RiskRuleCreatePayload, request: Request
) -> RiskRuleResponse:
    service = _get_service(request)
    try:
        rule = await service.upsert_rule(payload.to_domain())
    except RiskRuleConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return RiskRuleResponse(rule=RiskRulePayload.from_domain(rule))


@router.put("/rules/{rule_uid}", summary="Update an existing rule")
async def update_rule(rule_uid: str, payload: RiskRulePayload, request: Request) -> RiskRuleResponse:
    if payload.uid != rule_uid:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Payload rule_uid does not match path parameter",
        )
    service = _get_service(request)
    try:
        rule = await service.upsert_rule(payload.to_domain())
    except RiskRuleConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return RiskRuleResponse(rule=RiskRulePayload.from_domain(rule))


@router.delete("/rules/{rule_uid}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(rule_uid: str, request: Request) -> Response:
    service = _get_service(request)
    await service.remove_rule(rule_uid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
