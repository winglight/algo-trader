"""Risk rule CRUD endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status

from ..schemas import RiskRuleCreatePayload, RiskRulePayload, RiskRuleResponse
from ..service import RiskRuleConflictError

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


@router.get("/rules/{rule_id}", summary="Retrieve a single rule")
async def get_rule(rule_id: str, request: Request) -> RiskRuleResponse:
    service = _get_service(request)
    rule = await service.get_rule(rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Rule not found")
    return RiskRuleResponse(rule=RiskRulePayload.from_domain(rule))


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


@router.put("/rules/{rule_id}", summary="Update an existing rule")
async def update_rule(rule_id: str, payload: RiskRulePayload, request: Request) -> RiskRuleResponse:
    if payload.rule_id != rule_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Payload rule_id does not match path parameter",
        )
    service = _get_service(request)
    try:
        rule = await service.upsert_rule(payload.to_domain())
    except RiskRuleConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return RiskRuleResponse(rule=RiskRulePayload.from_domain(rule))


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(rule_id: str, request: Request) -> Response:
    service = _get_service(request)
    await service.remove_rule(rule_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
