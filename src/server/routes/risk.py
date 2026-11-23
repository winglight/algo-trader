"""Proxy routes that aggregate the standalone Risk service."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Mapping
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from redis.exceptions import RedisError

from src.risk_service.account_execution_settings import (
    AccountExecutionSettingsStore,
    ExecutionSettingsConflict,
    ExecutionSettingsError,
    ExecutionSettingsUpdate,
    ExecutionSettingsView,
    RiskExecutionBaseline,
)

from ati_shared_sdk.common.risk_api import (
    GlobalRiskHaltDiagnosticsResponse,
    GlobalRiskHaltClearResponse,
    GlobalRiskSettingsPayload,
    GlobalRiskSettingsResponse,
    RiskSpecSummaryResponse,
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
    PositionExitLevelUpdate,
    CopilotTrailUpdate,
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
from ati_shared_sdk.common.orders_api import (
    OrderServiceResponseError,
    OrderServiceUnavailable,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/risk", tags=["risk"])
compat_router = APIRouter(prefix="/api", tags=["risk"], include_in_schema=False)
LOGGER = logging.getLogger(__name__)


async def _require_broker_account(
    request: Request, broker_account_id: str
) -> str:
    """Verify that the selected account belongs to a configured broker profile.

    Risk settings are account-scoped and must remain editable while another
    account is active.  The previous active-account gate made the Accounts UI
    depend on a broker switch and also leaked broker-runner failures as 500s.
    """
    from urllib.parse import quote

    from src.server.routes.broker_accounts import _proxy

    try:
        _, identity, _ = await asyncio.wait_for(
            _proxy(
                request, "GET",
                f"/broker/admin/accounts/{quote(broker_account_id, safe='')}/identity",
            ),
            timeout=10.0,
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="broker_account_not_found") from exc
        if exc.status_code < 500:
            raise
        raise HTTPException(
            status_code=503, detail="broker_account_catalog_unavailable"
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="broker_account_catalog_unavailable"
        ) from exc
    if (not isinstance(identity, Mapping)
            or identity.get("broker_account_id") != broker_account_id
            or not isinstance(identity.get("profile_id"), str)
            or not identity["profile_id"].strip()):
        raise HTTPException(status_code=503, detail="broker_account_catalog_unavailable")

    return broker_account_id


def _get_risk_client(request: Request) -> RiskServiceClient:
    require_service_license(request, "risk", label="risk")
    client = getattr(request.app.state, "risk_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Risk service client is not configured",
        )
    return client


def _get_orders_client(request: Request):
    client = getattr(request.app.state, "orders_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service client is not configured",
        )
    return client


def _handle_response_error(exc: RiskServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Risk service returned an error",
    )


def _is_disabled_legacy_global_rule(rule: RiskRulePayload) -> bool:
    if rule.enabled:
        return False
    if rule.symbol is not None:
        return False
    return (rule.rule_type or "").strip().lower() != "exit_template"


@router.get(
    "/rules",
    response_model=RiskRuleListResponse,
    response_model_exclude={
        "items": {
            "__all__": {
                "stop_loss_price",
                "take_profit_price",
                "price_scale",
                "price_scale_source",
                "max_loss_percent",
                "auto_trailing",
            }
        }
    },
    summary="List risk rules",
)
async def list_risk_rules(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> RiskRuleListResponse:
    client = _get_risk_client(request)
    try:
        rules = await client.list_rules()
        return RiskRuleListResponse(
            items=[
                rule
                for rule in rules.items
                if not _is_disabled_legacy_global_rule(rule)
            ]
        )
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
    response_model_exclude={"rules": {"items": {"__all__": {"notes"}}}},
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
        visible_rules = RiskRuleListResponse(
            items=[
                rule
                for rule in rules.items
                if not _is_disabled_legacy_global_rule(rule)
            ]
        )
        return RiskOverviewResponse(rules=visible_rules, metrics=metrics, events=events)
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

    return summary


@router.get("/spec-counts", summary="Get compact risk Spec rule counts")
async def get_risk_spec_counts(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    client = _get_risk_client(request)
    try:
        counts = await client.get_spec_counts()
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    payload = dict(counts)
    payload["guardrails_loaded"] = False
    return JSONResponse(content=payload)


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
) -> ExitSummaryResponse | JSONResponse:
    client = _get_risk_client(request)
    try:
        summary = await client.exit_summary(
            symbol=symbol,
            limit=limit,
            include_details=include_details,
        )
        if include_details:
            return summary
        compact_settings = {
            "rule_id", "active_rule_id", "enabled", "rule_type", "exit_mode", "template_id"
        }
        compact_runtime = {
            "local_symbol", "contract_id", "stop_loss_price", "take_profit_price", "atr_value"
        }
        compact_stats = {
            "strategy_signals_processed", "exit_price_updates",
            "triggered_orders", "intercepted_orders",
        }
        return JSONResponse(
            content={
                "items": [
                    {
                        "symbol": item.symbol,
                        "settings": {
                            key: value for key, value in item.settings.items()
                            if key in compact_settings and value is not None
                        },
                        "runtime": {
                            key: value for key, value in item.runtime.items()
                            if key in compact_runtime and value is not None
                        },
                        "stats": {
                            key: value for key, value in item.stats.items()
                            if key in compact_stats
                        },
                    }
                    for item in summary.items
                ],
                "timestamp": summary.timestamp,
            }
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/exit/page-overview", summary="Get the exact compact payload for the Exit Engine page")
async def get_exit_page_overview(
    request: Request,
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    risk_client = _get_risk_client(request)
    orders_client = _get_orders_client(request)
    order_params: dict[str, object] = {
        "page": 1,
        "page_size": 1,
        "position_effect": ["CLOSE", "REDUCE", "REVERSE"],
    }
    if start is not None:
        order_params["start"] = start.isoformat()
    if end is not None:
        order_params["end"] = end.isoformat()
    try:
        overview, exit_orders = await asyncio.gather(
            risk_client.exit_page_overview(
                start=start.isoformat() if start else None,
                end=end.isoformat() if end else None,
            ),
            orders_client.list_orders(order_params),
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    except OrderServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except OrderServiceResponseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    payload = dict(overview)
    metrics = dict(payload.get("metrics") or {})
    metrics["triggered_orders"] = exit_orders.total
    payload["metrics"] = metrics
    spec = dict(payload.get("spec") or {})
    spec["guardrails_loaded"] = False
    payload["spec"] = spec
    return JSONResponse(content=payload)


@router.get("/exit/logs", summary="List Exit Engine logs with server-side pagination")
async def get_exit_logs(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    client = _get_risk_client(request)
    try:
        payload = await client.list_exit_logs(
            page=page,
            page_size=page_size,
            start=start.isoformat() if start else None,
            end=end.isoformat() if end else None,
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return JSONResponse(content=dict(payload))


@router.get("/exit/orders", summary="List persisted closing orders with server-side filtering")
async def get_exit_orders(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    client = _get_orders_client(request)
    params: dict[str, object] = {
        "page": page,
        "page_size": page_size,
        "position_effect": ["CLOSE", "REDUCE", "REVERSE"],
    }
    if start is not None:
        params["start"] = start.isoformat()
    if end is not None:
        params["end"] = end.isoformat()
    try:
        result = await client.list_orders(params)
    except OrderServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except OrderServiceResponseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    items = []
    for order in result.items:
        raw = order.model_dump(mode="json")
        metadata = raw.get("adapter_metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        action = raw.get("action") or metadata.get("action") or raw.get("position_effect")
        reason = (
            metadata.get("exit_reason")
            or metadata.get("reason")
            or metadata.get("trigger_reason")
            or raw.get("notes")
            or action
        )
        items.append(
            {
                "timestamp": raw.get("executed_at") or raw.get("updated_at") or raw.get("created_at"),
                "symbol": raw.get("symbol"),
                "rule_id": raw.get("rule_id"),
                "action": action,
                "quantity": raw.get("quantity"),
                "order_id": raw.get("id"),
                "status": raw.get("status"),
                "pnl": raw.get("pnl") if raw.get("pnl") is not None else raw.get("realized_pnl"),
                "commission": raw.get("commission"),
                "strategy": raw.get("strategy_name") or raw.get("strategy"),
                "reason": reason,
                "details": {
                    "position_effect": raw.get("position_effect"),
                    "source": raw.get("order_source"),
                    "rule_id": raw.get("rule_id"),
                },
            }
        )
    return JSONResponse(
        content={
            "items": items,
            "total": result.total,
            "page": result.page,
            "page_size": result.page_size,
            "has_next": result.has_next,
        }
    )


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


async def _report_execution_binding(store, view: ExecutionSettingsView) -> ExecutionSettingsView:
    from src.risk_service.global_state import current_execution_binding_verified

    try:
        if await current_execution_binding_verified(store.redis, view.broker_account_id):
            return view.model_copy(update={"binding_status": "VERIFIED"})
    except (RedisError, UnicodeError):
        pass  # The document is saved, but the active identity was not verified.
    return view


async def _execution_settings_dependencies(request: Request, broker_account_id: str):
    await _require_broker_account(request, broker_account_id)
    client = _get_risk_client(request)
    redis = getattr(request.app.state, "redis_client", None)
    if redis is None:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE")
    try:
        baseline = RiskExecutionBaseline.model_validate(await client.get_account_execution_baseline())
    except (RiskServiceUnavailable, RiskServiceResponseError, ValidationError) as exc:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE") from exc
    return AccountExecutionSettingsStore(redis), baseline


@router.get("/account-execution-settings", response_model=ExecutionSettingsView)
async def get_account_execution_settings(
    request: Request, broker_account_id: str = Query(min_length=1, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExecutionSettingsView:
    from .broker_accounts import _require_admin

    _require_admin(user)
    store, baseline = await _execution_settings_dependencies(request, broker_account_id)
    try:
        view = await store.read_view(broker_account_id, baseline)
        return await _report_execution_binding(store, view)
    except ExecutionSettingsError as exc:
        raise HTTPException(409 if str(exc).endswith("_INVALID") else 503, detail=str(exc)) from exc
    except RedisError as exc:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE") from exc


@router.put("/account-execution-settings", response_model=ExecutionSettingsView)
async def put_account_execution_settings(
    request: Request, payload: ExecutionSettingsUpdate,
    broker_account_id: str = Query(min_length=1, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ExecutionSettingsView:
    from .broker_accounts import _require_admin

    _require_admin(user)
    store, baseline = await _execution_settings_dependencies(request, broker_account_id)
    try:
        view = await store.save(broker_account_id, payload, baseline)
        return await _report_execution_binding(store, view)
    except ExecutionSettingsConflict as exc:
        raise HTTPException(409, detail="VERSION_CONFLICT") from exc
    except ExecutionSettingsError as exc:
        raise HTTPException(409 if str(exc).endswith("_INVALID") else 503, detail=str(exc)) from exc
    except RedisError as exc:
        raise HTTPException(503, detail="ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE") from exc


@router.get(
    "/global-settings",
    response_model=GlobalRiskSettingsResponse,
    summary="Fetch global risk settings",
)
async def get_global_settings(
    request: Request,
    broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskSettingsResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_settings(
            await _require_broker_account(request, broker_account_id)
        )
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
    broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskSettingsResponse:
    client = _get_risk_client(request)
    try:
        return await client.update_global_settings(
            await _require_broker_account(request, broker_account_id), payload
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.put("/exit/position-level")
async def update_position_exit_level(
    request: Request, payload: PositionExitLevelUpdate, broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Mapping[str, object]:
    client = _get_risk_client(request)
    try:
        return await client.update_position_exit_level(
            await _require_broker_account(request, broker_account_id), payload,
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.put("/exit/copilot-trail")
async def update_copilot_trail(
    request: Request, payload: CopilotTrailUpdate, broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Mapping[str, object]:
    client = _get_risk_client(request)
    try:
        return await client.update_copilot_trail(
            await _require_broker_account(request, broker_account_id), payload,
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/global-status",
    response_model=GlobalRiskStatusResponse,
    summary="Fetch global risk status",
)
async def get_global_status(
    request: Request,
    broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskStatusResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_status(
            await _require_broker_account(request, broker_account_id)
        )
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
    broker_account_id: str,
    expected_scope_hash: str | None = None,
    reset_request_id: str | None = None,
    expected_halt_state_hash: str | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskHaltClearResponse:
    client = _get_risk_client(request)
    try:
        return await client.clear_global_halt(
            await _require_broker_account(request, broker_account_id),
            **({"expected_scope_hash": expected_scope_hash} if expected_scope_hash is not None else {}),
            **({"reset_request_id": reset_request_id} if reset_request_id is not None else {}),
            **({"expected_halt_state_hash": expected_halt_state_hash} if expected_halt_state_hash is not None else {}),
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "/global-halt/acknowledge-legacy",
    response_model=GlobalRiskHaltClearResponse,
    summary="Acknowledge only an unverified legacy halt for the diagnosed account",
)
async def acknowledge_legacy_global_halt(
    request: Request,
    broker_account_id: str,
    acknowledge_legacy_identity_unverified: bool = False,
    expected_scope_hash: str | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskHaltClearResponse:
    client = _get_risk_client(request)
    account_id = await _require_broker_account(request, broker_account_id)
    if not acknowledge_legacy_identity_unverified or not expected_scope_hash:
        raise HTTPException(status_code=409, detail="Explicit legacy acknowledgement and diagnosed scope are required")
    try:
        return await client.acknowledge_legacy_global_halt(
            account_id, expected_scope_hash=expected_scope_hash,
            acknowledge_legacy_identity_unverified=True,
        )
    except RiskServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RiskServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/global-halt/diagnostics",
    response_model=GlobalRiskHaltDiagnosticsResponse,
    summary="Fetch global halt diagnostics",
)
async def get_global_halt_diagnostics(
    request: Request,
    broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> GlobalRiskHaltDiagnosticsResponse:
    client = _get_risk_client(request)
    try:
        return await client.get_global_halt_diagnostics(
            await _require_broker_account(request, broker_account_id)
        )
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


