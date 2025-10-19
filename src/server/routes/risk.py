"""Proxy routes that aggregate the standalone Risk service."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from ..risk import (
    OrderEvaluationRequest,
    OrderEvaluationResponse,
    PositionEvaluationRequest,
    PositionEvaluationResponse,
    RiskEventsResponse,
    RiskPerformanceSummary,
    RiskRuleCreatePayload,
    RiskRuleListResponse,
    RiskRulePayload,
    RiskRuleResponse,
    RiskServiceClient,
    RiskServiceResponseError,
    RiskServiceUnavailable,
)
from ..security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/risk", tags=["risk"])
compat_router = APIRouter(prefix="/api", tags=["risk"], include_in_schema=False)


def _get_risk_client(request: Request) -> RiskServiceClient:
    client = getattr(request.app.state, "risk_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Risk service client is not configured",
        )
    return client


def _handle_response_error(exc: RiskServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Risk service returned an error",
    )


@router.get("/rules", response_model=RiskRuleListResponse, summary="List risk rules")
async def list_risk_rules(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleListResponse:
    client = _get_risk_client(request)
    try:
        return await client.list_rules()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/rules/{rule_uid}",
    response_model=RiskRuleResponse,
    summary="Get a single risk rule",
)
async def get_risk_rule(
    rule_uid: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_rule(rule_uid)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/rules/{rule_uid}/events",
    response_model=RiskEventsResponse,
    summary="List recent events for a risk rule",
)
async def list_risk_rule_events(
    rule_uid: str,
    request: Request,
    limit: int | None = Query(
        None,
        ge=1,
        le=200,
        description="Maximum number of events to return",
    ),
    action: str | None = Query(
        None,
        description="Optional action filter such as close_position",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskEventsResponse:
    client = _get_risk_client(request)
    try:
        return await client.list_rule_events(rule_uid, limit=limit, action=action)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/rules",
    status_code=status.HTTP_201_CREATED,
    response_model=RiskRuleResponse,
    summary="Create a new risk rule",
)
async def create_risk_rule(
    payload: RiskRuleCreatePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleResponse:
    client = _get_risk_client(request)
    try:
        return await client.create_rule(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.put(
    "/rules/{rule_uid}",
    response_model=RiskRuleResponse,
    summary="Update an existing risk rule",
)
async def update_risk_rule(
    rule_uid: str,
    payload: RiskRulePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleResponse:
    if payload.uid != rule_uid:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Payload rule_uid does not match path parameter",
        )
    client = _get_risk_client(request)
    try:
        return await client.update_rule(rule_uid, payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/rules/{rule_uid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a risk rule",
)
async def delete_risk_rule(
    rule_uid: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_risk_client(request)
    try:
        await client.delete_rule(rule_uid)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/evaluate/order",
    response_model=OrderEvaluationResponse,
    summary="Evaluate an order submission",
)
async def evaluate_order(
    payload: OrderEvaluationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderEvaluationResponse:
    client = _get_risk_client(request)
    try:
        return await client.evaluate_order(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/evaluate/position",
    response_model=PositionEvaluationResponse,
    summary="Evaluate an open position",
)
async def evaluate_position(
    payload: PositionEvaluationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PositionEvaluationResponse:
    client = _get_risk_client(request)
    try:
        return await client.evaluate_position(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/events",
    response_model=RiskEventsResponse,
    summary="List recent risk events",
)
async def list_risk_events(
    request: Request,
    limit: int | None = Query(
        None,
        ge=1,
        le=500,
        description="Maximum number of events to return",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskEventsResponse:
    client = _get_risk_client(request)
    try:
        return await client.list_events(limit=limit)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/metrics",
    response_model=RiskPerformanceSummary,
    summary="Retrieve aggregated risk metrics",
)
async def get_risk_metrics(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskPerformanceSummary:
    client = _get_risk_client(request)
    try:
        return await client.metrics_summary()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


compat_router.include_router(router)
