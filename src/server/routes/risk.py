"""Proxy routes that aggregate the standalone Risk service."""

from __future__ import annotations

import asyncio
import logging
from typing import Mapping
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status

from src.server.risk import (
    GlobalRiskHaltDiagnosticsResponse,
    GlobalRiskHaltClearResponse,
    GlobalRiskSettingsPayload,
    GlobalRiskSettingsResponse,
    RiskSpecSummaryResponse,
    RiskSimSettingsPayload,
    RiskSimSettingsUpdatePayload,
    GlobalRiskStatusResponse,
    ExitIntentPayload,
    ExitIntentRecord,
    ExitTemplatePayload,
    ExitSettingsPayload,
    ExitSummaryResponse,
    OrderEvaluationRequest,
    OrderEvaluationResponse,
    PreEntryEvaluationRequest,
    PreEntryEvaluationResponse,
    PositionEvaluationRequest,
    PositionEvaluationResponse,
    RiskEventsResponse,
    RiskOverviewResponse,
    RiskPerformanceSummary,
    RiskRuleCreatePayload,
    RiskRuleListResponse,
    RiskRulePayload,
    RiskRuleResponse,
    RiskServiceClient,
    RiskServiceResponseError,
    RiskServiceUnavailable,
)
from src.server.license import require_service_license
from src.server.security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/risk", tags=["risk"])
compat_router = APIRouter(prefix="/api", tags=["risk"], include_in_schema=False)
LOGGER = logging.getLogger(__name__)


def _get_risk_client(request: Request) -> RiskServiceClient:
    require_service_license(request, "risk", label="risk")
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


async def _maybe_fetch_guardrails(request: Request) -> dict[str, object] | None:
    strategy_client = getattr(request.app.state, "strategy_client", None)
    if strategy_client is None or not hasattr(strategy_client, "get_guardrails_config"):
        return None
    try:
        payload = await strategy_client.get_guardrails_config()
    except Exception:
        LOGGER.warning("Failed to fetch guardrails config while building risk Spec summary", exc_info=True)
        return None
    return dict(payload) if isinstance(payload, dict) else None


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
    "/overview",
    response_model=RiskOverviewResponse,
    summary="Fetch risk rules, metrics, and recent events",
)
async def get_risk_overview(
    request: Request,
    limit: int | None = Query(
        30,
        ge=1,
        le=500,
        description="Maximum number of recent events to include",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskOverviewResponse:
    client = _get_risk_client(request)
    try:
        rules, metrics, events = await asyncio.gather(
            client.list_rules(),
            client.metrics_summary(),
            client.list_events(limit=limit),
        )
        return RiskOverviewResponse(rules=rules, metrics=metrics, events=events)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/rules/{id}",
    response_model=RiskRuleResponse,
    summary="Get a single risk rule",
)
async def get_risk_rule(
    id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_rule(id)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/rules/{id}/events",
    response_model=RiskEventsResponse,
    summary="List recent events for a risk rule",
)
async def list_risk_rule_events(
    id: str,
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
        return await client.list_rule_events(id, limit=limit, action=action)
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
    "/rules/{id}",
    response_model=RiskRuleResponse,
    summary="Update an existing risk rule",
)
async def update_risk_rule(
    id: str,
    payload: RiskRulePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleResponse:
    if payload.id != id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Payload id does not match path parameter",
        )
    client = _get_risk_client(request)
    try:
        return await client.update_rule(id, payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/rules/{id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a risk rule",
)
async def delete_risk_rule(
    id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    client = _get_risk_client(request)
    try:
        await client.delete_rule(id)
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
    "/pre-entry/evaluate",
    response_model=PreEntryEvaluationResponse,
    summary="Evaluate pre-entry trend guardrails",
)
async def evaluate_pre_entry(
    payload: PreEntryEvaluationRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> PreEntryEvaluationResponse:
    client = _get_risk_client(request)
    try:
        return await client.evaluate_pre_entry(payload)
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
    "/spec-summary",
    response_model=RiskSpecSummaryResponse,
    summary="Get unified risk Spec summary",
)
async def get_risk_spec_summary(
    request: Request,
    symbol: str | None = Query(
        None,
        description="Optional symbol used to scope mounted asset-level risk Spec",
    ),
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskSpecSummaryResponse:
    client = _get_risk_client(request)
    try:
        summary = await client.get_spec_summary(symbol=symbol)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    guardrails = await _maybe_fetch_guardrails(request)
    if guardrails is None:
        return summary
    payload = summary.model_dump(mode="json", by_alias=True)
    payload["guardrails"] = guardrails.get("config") if isinstance(guardrails.get("config"), dict) else guardrails
    return RiskSpecSummaryResponse.model_validate(payload)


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
    "/exit/summary",
    response_model=ExitSummaryResponse,
    summary="Get Exit Engine summary",
)
async def get_exit_summary(
    request: Request,
    symbol: str | None = Query(None),
    limit: int | None = Query(100, ge=1, le=500),
    include_details: bool = Query(False, alias="include_details"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExitSummaryResponse:
    client = _get_risk_client(request)
    try:
        return await client.exit_summary(
            symbol=symbol,
            limit=limit,
            include_details=include_details,
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/exit/intents",
    summary="List recent exit intents",
)
async def list_exit_intents(
    request: Request,
    symbol: str | None = Query(None),
    limit: int | None = Query(100, ge=1, le=500),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    try:
        items = await client.list_exit_intents(symbol=symbol, limit=limit)
        return {"items": list(items)}
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/exit/intents",
    response_model=ExitIntentRecord,
    summary="Record a strategy exit intent",
)
async def create_exit_intent(
    payload: ExitIntentPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExitIntentRecord:
    client = _get_risk_client(request)
    try:
        return await client.create_exit_intent(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/exit/order-runner/fallback-approvals",
    summary="List Order Runner market fallback approvals",
)
async def list_order_runner_fallback_approvals(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Mapping[str, object]:
    client = _get_risk_client(request)
    try:
        return dict(await client.list_order_runner_fallback_approvals())
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/exit/order-runner/fallback-approvals",
    summary="Approve one Order Runner market fallback intent",
)
async def approve_order_runner_fallback(
    request: Request,
    payload: dict[str, object] = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Mapping[str, object]:
    client = _get_risk_client(request)
    try:
        return dict(await client.approve_order_runner_fallback(payload))
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/exit/settings",
    summary="Upsert exit settings for one symbol",
)
async def upsert_exit_settings(
    payload: ExitSettingsPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    try:
        result = await client.upsert_exit_settings(payload)
        return {"item": result}
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/exit/rules/{rule_id}/activate",
    summary="Activate one exit rule and disable other rules for the same symbol",
)
async def activate_exit_rule(
    rule_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    try:
        result = await client.activate_exit_rule(rule_id)
        return {"item": result}
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/exit/templates",
    summary="List exit templates",
)
async def list_exit_templates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    ready = await client.is_ready()
    if not ready:
        return {"items": []}
    try:
        items = await client.list_exit_templates()
        return {"items": list(items)}
    except RiskServiceUnavailable as exc:
        LOGGER.warning("Risk exit templates unavailable, serving empty list", exc_info=exc)
        return {"items": []}
    except RiskServiceResponseError as exc:
        if exc.status_code >= 500:
            LOGGER.warning(
                "Risk exit templates upstream error, serving empty list",
                extra={
                    "risk_service.status_code": exc.status_code,
                    "risk_service.detail": exc.detail,
                },
            )
            return {"items": []}
        raise _handle_response_error(exc) from exc


@router.post(
    "/exit/templates",
    summary="Create or update exit template",
)
async def upsert_exit_template(
    payload: ExitTemplatePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    try:
        item = await client.upsert_exit_template(payload)
        return {"item": item}
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/exit/templates/{template_id}",
    summary="Delete exit template",
)
async def delete_exit_template(
    template_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    client = _get_risk_client(request)
    try:
        return dict(await client.delete_exit_template(template_id))
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/global-settings",
    response_model=GlobalRiskSettingsResponse,
    summary="Fetch global risk settings",
)
async def get_global_settings(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskSettingsResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_settings()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/global-settings",
    response_model=GlobalRiskSettingsResponse,
    summary="Update global risk settings",
)
async def update_global_settings(
    payload: GlobalRiskSettingsPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskSettingsResponse:
    client = _get_risk_client(request)
    try:
        return await client.update_global_settings(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/sim-settings",
    response_model=RiskSimSettingsPayload,
    summary="Fetch runtime simulation integration settings",
)
async def get_sim_settings(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskSimSettingsPayload:
    client = _get_risk_client(request)
    try:
        return await client.get_sim_settings()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/sim-settings",
    response_model=RiskSimSettingsPayload,
    summary="Update runtime simulation integration settings",
)
async def update_sim_settings(
    payload: RiskSimSettingsUpdatePayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskSimSettingsPayload:
    client = _get_risk_client(request)
    try:
        return await client.update_sim_settings(payload)
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/global-status",
    response_model=GlobalRiskStatusResponse,
    summary="Fetch global risk status",
)
async def get_global_status(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskStatusResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_status()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/global-halt/clear",
    response_model=GlobalRiskHaltClearResponse,
    summary="Clear global halt state",
)
async def clear_global_halt(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskHaltClearResponse:
    client = _get_risk_client(request)
    try:
        return await client.clear_global_halt()
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/global-halt/diagnostics",
    response_model=GlobalRiskHaltDiagnosticsResponse,
    summary="Fetch global halt diagnostics",
)
async def get_global_halt_diagnostics(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskHaltDiagnosticsResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_halt_diagnostics()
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
