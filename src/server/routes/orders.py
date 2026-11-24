"""Proxy routes aggregating operations from the Orders microservice."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

import logging

from fastapi.responses import JSONResponse
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, model_validator

from ati_shared_sdk.common.schemas import ExitSignal as RuntimeExitSignal
from ati_shared_sdk.common.schemas import OrderIntent as RuntimeOrderIntent
from ati_shared_sdk.common.orders_api import (
    OrderCommandResponse,
    OrderExecutionResultPayload,
    OrderListResponse,
    OrderRecordPayload,
    OrderServiceClient,
    OrderServiceResponseError,
    OrderServiceUnavailable,
    OrderSyncResponse,
)
from src.server.order_views import order_list_view
from src.server.trading_views import is_option_record
from src.server.license import require_runtime_entitlement, require_service_license
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user
from ati_shared_sdk.common.account_api import (
    AccountPosition,
    AccountServiceResponseError,
    AccountServiceUnavailable,
)
from .account import _get_account_client as _resolve_account_client

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/orders", tags=["orders"])
compat_router = APIRouter(prefix="/api", tags=["orders"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)


class OrderSubmissionRequest(BaseModel):
    """Payload accepted by the order submission proxy."""

    model_config = ConfigDict(extra="allow")

    symbol: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    time_in_force: str | None = None
    exchange: str | None = None
    destination: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str | None = None
    order_source: str | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    notes: str | None = None
    raw_payload: dict[str, Any] | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    metrics_owner_id: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None


class OrderResponse(BaseModel):
    """Envelope returned for single-order operations."""

    order: OrderRecordPayload
    executionResult: OrderExecutionResultPayload | None = None


class CancelOrderRequest(BaseModel):
    """Payload accepted by the bulk cancel alias endpoint."""

    id: int | None = None
    adapter_id: str | None = None
    adapter_order_id: str | None = None
    client_order_id: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _ensure_identifier(self) -> "CancelOrderRequest":
        adapter_pair = bool(self.adapter_id and self.adapter_order_id)
        if bool(self.adapter_id) != bool(self.adapter_order_id):
            raise ValueError("adapter_id and adapter_order_id must be provided together")
        if sum((self.id is not None, self.client_order_id is not None, adapter_pair)) != 1:
            raise ValueError("exactly one identifier must be provided")
        return self


class ModifyStopOrderRequest(BaseModel):
    """Payload accepted when modifying an active stop order."""

    id: int | None = None
    adapter_id: str | None = None
    adapter_order_id: str | None = None
    client_order_id: str | None = None
    stop_price: float
    reason: str | None = None

    @model_validator(mode="after")
    def _ensure_identifier(
        self,
    ) -> "ModifyStopOrderRequest":
        adapter_pair = bool(self.adapter_id and self.adapter_order_id)
        if bool(self.adapter_id) != bool(self.adapter_order_id):
            raise ValueError("adapter_id and adapter_order_id must be provided together")
        if sum((self.id is not None, self.client_order_id is not None, adapter_pair)) != 1:
            raise ValueError("exactly one identifier must be provided")
        return self


class CancelAllRequest(BaseModel):
    """Payload accepted when cancelling all orders."""

    reason: str | None = None


class SymbolOnlyRequest(BaseModel):
    """Payload for position-derived order helpers."""

    symbol: str
    contract_id: int | None = None
    local_symbol: str | None = None


class ClosePositionRequest(SymbolOnlyRequest):
    account_id: str | None = None


_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(
    {
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "YM",
        "MYM",
        "RTY",
        "M2K",
        # 支持 MET 作为期货根符号，用于将 SMART/GLOBEX 归一化为 CME
        "MET",
    }
)

_COMMON_STOCK_VENUES: frozenset[str] = frozenset(
    {
        "NASDAQ",
        "NYSE",
        "ARCA",
        "BATS",
        "IEX",
        "EDGX",
        "EDGA",
        "AMEX",
        "CBOE",
    }
)


def _normalise_submission_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    symbol = str(normalized.get("symbol", "")).strip().upper()
    if symbol:
        normalized["symbol"] = symbol

    side = normalized.get("side")
    if isinstance(side, str) and side.strip():
        normalized["side"] = side.strip().upper()

    order_type = normalized.get("order_type") or normalized.get("type")
    if isinstance(order_type, str) and order_type.strip():
        normalized["order_type"] = order_type.strip().upper()
    if "type" in normalized and normalized["type"]:
        normalized["type"] = str(normalized["type"]).strip().upper()

    tif = normalized.get("tif") or normalized.get("time_in_force")
    if isinstance(tif, str) and tif.strip():
        normalized["tif"] = tif.strip().upper()

    destination = normalized.get("destination")
    exchange_value = normalized.get("exchange") or destination
    sec_type = str(normalized.get("sec_type", "")).strip().upper()
    if exchange_value is not None:
        exchange_value = str(exchange_value).strip().upper()
    if sec_type:
        normalized["sec_type"] = sec_type
    if sec_type == "FUT":
        symbol_key = symbol or str(normalized.get("symbol", "")).strip().upper()
        base_symbol = next(
            (
                future_symbol
                for future_symbol in sorted(
                    _INDEX_FUTURE_SYMBOLS, key=len, reverse=True
                )
                if symbol_key.startswith(future_symbol)
            ),
            None,
        )
        if exchange_value in {None, "", "GLOBEX", "SMART"} and base_symbol is not None:
            exchange_value = "CME"
    if exchange_value:
        normalized["exchange"] = exchange_value
    if "destination" in normalized:
        normalized.pop("destination")

    currency = normalized.get("currency")
    if isinstance(currency, str) and currency.strip():
        normalized["currency"] = currency.strip().upper()

    order_source_value = normalized.get("order_source")
    if not (isinstance(order_source_value, str) and order_source_value.strip()):
        order_source_value = normalized.get("source")
    order_source = (
        str(order_source_value).strip().lower()
        if isinstance(order_source_value, str) and order_source_value.strip()
        else ""
    )
    if order_source in {"manual", "dashboard", "ui", "user", "operator"}:
        normalized["order_source"] = "manual"
    elif order_source in {"strategy", "risk", "system"}:
        normalized["order_source"] = order_source
    elif order_source:
        normalized["order_source"] = order_source
    else:
        normalized["order_source"] = "manual"

    return normalized


def _get_orders_client(request: Request) -> OrderServiceClient:
    require_service_license(request, "orders", label="orders")
    client = getattr(request.app.state, "orders_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service client is not configured",
        )
    return client


@router.get("/spec-daily-metrics", summary="Get current SPEC card totals")
async def get_spec_daily_metrics(
    request: Request,
    deployment_ids: list[int] = Query(default_factory=list),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_orders_client(request)
    try:
        payload = await client.get_spec_daily_metrics(deployment_ids)
    except OrderServiceUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return payload if isinstance(payload, dict) else {"items": []}


def _handle_response_error(exc: OrderServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _emit_audit_event(
    request: Request,
    *,
    event_name: str,
    level: str = "info",
    strategy_id: str | None = None,
    symbols: list[str] | None = None,
    params: dict[str, Any] | None = None,
) -> None:
    reporter = getattr(request.app.state, "audit_reporter", None)
    if reporter is None or not getattr(reporter, "enabled", False):
        return
    try:
        reporter.emit_nowait(
            event_name=event_name,
            stage="order_pipeline",
            level=level,
            strategy_id=strategy_id,
            symbols=list(symbols or []),
            params=dict(params or {}),
        )
    except Exception:
        LOGGER.debug(
            "Failed to emit orders audit event '%s'", event_name, exc_info=True
        )


async def _get_account_client(request: Request):
    client, warning = await _resolve_account_client(request)
    if client is None:
        LOGGER.warning(
            "Account service client unavailable for position derived order",
            extra={"account_service.warning": warning},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Account service client is not configured",
        )
    return client


async def _find_position(
    request: Request,
    symbol: str,
    *,
    contract_id: int | None = None,
    local_symbol: str | None = None,
    account_id: str | None = None,
) -> AccountPosition | None:
    client = await _get_account_client(request)
    try:
        snapshot = await client.fetch_positions()
    except AccountServiceUnavailable as exc:
        LOGGER.warning(
            "Account service unavailable while loading positions",
            extra={"orders.symbol": symbol, "account_service.error": str(exc)},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account service request failed",
        ) from exc
    except AccountServiceResponseError as exc:
        LOGGER.error(
            "Account service responded with error while loading positions",
            extra={
                "orders.symbol": symbol,
                "account_service.status_code": exc.status_code,
                "account_service.detail": exc.detail,
            },
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail or "Account service returned an error",
        ) from exc

    normalized = symbol.strip().upper()
    requested_local_symbol = (local_symbol or "").strip().upper()
    matches: list[AccountPosition] = []
    for position in snapshot.positions:
        position_symbol = (position.symbol or "").strip().upper()
        if not position_symbol:
            continue
        if position_symbol != normalized or not position.position:
            continue
        if account_id is not None and position.account != account_id:
            continue
        if contract_id is not None and position.contract_id != contract_id:
            continue
        position_local_symbol = (
            (getattr(position, "local_symbol", None) or "").strip().upper()
        )
        if requested_local_symbol and position_local_symbol != requested_local_symbol:
            continue
        matches.append(position)
    if not matches:
        return None
    if len(matches) > 1:
        if contract_id is not None or requested_local_symbol:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Multiple open positions match the requested contract; select a unique account position",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Multiple open contracts match the requested symbol; "
                "include contract_id or local_symbol"
            ),
        )
    return matches[0]


def _build_order_from_position(
    position: AccountPosition,
    *,
    requested_symbol: str,
    double_quantity: bool,
    source_tag: str,
) -> dict[str, object]:
    quantity = abs(float(position.position))
    if quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Position quantity is zero; nothing to submit",
        )
    if double_quantity:
        quantity *= 2

    symbol = position.symbol or requested_symbol
    symbol = symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to determine symbol for position order",
        )

    payload: dict[str, object] = {
        "symbol": symbol,
        "side": "SELL" if position.position > 0 else "BUY",
        "quantity": quantity,
        "type": "MKT",
        "order_type": "MKT",
        "transmit": True,
        "order_source": "manual",
        "source": source_tag,
    }

    if source_tag == "reverse-position":
        payload["strategy_name"] = "reverse order"
        payload["strategy"] = "reverse order"
    elif source_tag == "close-position":
        payload["strategy_name"] = "close order"
        payload["strategy"] = "close order"
        payload["close_position"] = True
        payload["reduce_only"] = True
        payload["position_effect"] = "CLOSE"

    sec_type = (position.sec_type or "STK").strip().upper()
    if sec_type:
        payload["sec_type"] = sec_type
    if position.account:
        payload["account"] = position.account
    if position.currency:
        payload["currency"] = position.currency
    position_contract_id = getattr(position, "contract_id", None)
    if position_contract_id is not None:
        payload["contract_fingerprint"] = f"conid:{position_contract_id}"
        raw_payload = dict(payload.get("raw_payload") or {})
        raw_payload["contract_id"] = position_contract_id
        payload["raw_payload"] = raw_payload
    position_local_symbol = getattr(position, "local_symbol", None)
    if position_local_symbol:
        payload["local_symbol"] = position_local_symbol.strip()
    position_trading_class = getattr(position, "trading_class", None)
    if position_trading_class:
        payload["trading_class"] = position_trading_class.strip()
    primary_exchange: str | None = None
    exchange_value: str | None = None
    if position.exchange:
        normalized_exchange = position.exchange.strip().upper()
        if sec_type == "STK" and normalized_exchange in _COMMON_STOCK_VENUES:
            primary_exchange = normalized_exchange
            exchange_value = "SMART"
        elif normalized_exchange:
            exchange_value = normalized_exchange

    if exchange_value:
        payload["exchange"] = exchange_value
    if primary_exchange:
        payload["primary_exchange"] = primary_exchange
    else:
        position_primary_exchange = getattr(position, "primary_exchange", None)
        if position_primary_exchange:
            payload["primary_exchange"] = position_primary_exchange.strip().upper()

    return payload


@router.get(
    "",
    response_model=OrderListResponse,
    response_model_exclude={"items": {"__all__": {"notes"}}},
    response_model_exclude_none=True,
    summary="List orders",
)
async def list_orders(
    request: Request,
    view: Literal["full", "workspace"] = Query("full", description="Lightweight visible-list response projection"),
    scope: Literal["all", "active", "pnl"] = Query("all", description="Order panel scope before pagination"),
    user: AuthenticatedUser = Depends(get_current_user),
    symbol: str | None = Query(None, description="Filter by symbol"),
    decision_trace_id: str
    | None = Query(None, description="Filter by decision trace id"),
    sim_run_id: str | None = Query(None, description="Filter by simulation run id"),
    exec_plan_id: str | None = Query(None, description="Filter by execution plan id"),
    package_id: int | None = Query(None, description="Filter by SPEC package id"),
    package_version_id: int
    | None = Query(None, description="Filter by SPEC package version id"),
    deployment_id: int | None = Query(None, description="Filter by SPEC deployment id"),
    position_group_id: int
    | None = Query(None, description="Filter by SPEC position group id"),
    order_status: list[str] = Query(
        default_factory=list,
        description="Filter by status",
        alias="status",
    ),
    strategy: str | None = Query(None, description="Filter by strategy identifier"),
    order_source: str
    | None = Query(
        None,
        description="Filter by order source",
        alias="source",
    ),
    rule_id: str | None = Query(None, description="Filter by risk/exit rule id"),
    start: datetime | None = Query(None, description="Created after this timestamp"),
    end: datetime | None = Query(None, description="Created before this timestamp"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=500, description="Page size"),
    include_deleted: bool = Query(False, description="Include soft-deleted orders"),
) -> OrderListResponse:
    client = _get_orders_client(request)
    params: dict[str, Any] = {
        "page": page,
        "page_size": page_size,
        "include_deleted": include_deleted,
        "exclude_options": True,
    }
    if view == "workspace":
        params["view"] = "workspace"
    if scope != "all":
        params["scope"] = scope
    if symbol:
        params["symbol"] = symbol
    if decision_trace_id:
        params["decision_trace_id"] = decision_trace_id
    if sim_run_id:
        params["sim_run_id"] = sim_run_id
    if exec_plan_id:
        params["exec_plan_id"] = exec_plan_id
    if package_id is not None:
        params["package_id"] = package_id
    if package_version_id is not None:
        params["package_version_id"] = package_version_id
    if deployment_id is not None:
        params["deployment_id"] = deployment_id
    if position_group_id is not None:
        params["position_group_id"] = position_group_id
    if order_status:
        params["status"] = order_status
    if strategy:
        params["strategy"] = strategy
    if order_source:
        params["order_source"] = order_source
    if rule_id:
        params["rule_id"] = rule_id
    if start:
        params["start"] = start.isoformat()
    if end:
        params["end"] = end.isoformat()

    try:
        result = await client.list_orders(params)
        if view == "workspace":
            data = result.model_dump(mode="json", exclude_none=True)
            data["items"] = [order_list_view(item) for item in data.get("items", [])]
            return JSONResponse(data)
        return result
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get(
    "/{order_id:int}",
    response_model=OrderResponse,
    response_model_exclude_none=True,
    summary="Get order detail",
)
async def get_order(
    order_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    view: Literal["full", "detail", "pricing", "raw"] = Query("full", description="Read only fields for the visible order detail tab"),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        record = await client.get_order(order_id)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    if is_option_record(record.model_dump(mode="json")):
        raise HTTPException(404, detail="Order belongs to the options product")
    if view in {"detail", "pricing", "raw"}:
        payload = record.model_dump(by_alias=True, mode="json", exclude_none=True)
        if view == "detail":
            payload = {key: value for key, value in payload.items()
                       if key not in {"raw_payload", "metadata", "adapter_metadata", "pricing_trace_json"}}
        elif view == "pricing":
            payload = {key: value for key, value in payload.items() if key in {"id", "symbol", "status", "pricing_trace_json"}}
        return JSONResponse({"order": payload})
    return OrderResponse(order=record)


@router.get(
    "/pnl-calendar/overview", summary="Retrieve aggregated PnL calendar overview"
)
async def get_pnl_calendar_overview(
    request: Request,
    start: date | None = Query(None, description="Filter by business trade start date"),
    end: date | None = Query(None, description="Filter by business trade end date"),
    symbol: str | None = Query(None, description="Filter by base symbol or prefix"),
    strategy: str | None = Query(None, description="Filter by strategy label"),
    month_anchor: date
    | None = Query(None, description="Anchor month used by the calendar header"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    client = _get_orders_client(request)
    params: dict[str, Any] = {}
    if start is not None:
        params["start"] = start.isoformat()
    if end is not None:
        params["end"] = end.isoformat()
    if symbol:
        params["symbol"] = symbol
    if strategy:
        params["strategy"] = strategy
    if month_anchor is not None:
        params["month_anchor"] = month_anchor.isoformat()
    try:
        return await client.get_pnl_calendar_overview(params)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


def _pnl_calendar_params(
    *,
    start: date | None,
    end: date | None,
    symbol: str | None,
    strategy: str | None,
    month_anchor: date | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if start is not None:
        params["start"] = start.isoformat()
    if end is not None:
        params["end"] = end.isoformat()
    if symbol:
        params["symbol"] = symbol
    if strategy:
        params["strategy"] = strategy
    if month_anchor is not None:
        params["month_anchor"] = month_anchor.isoformat()
    return params


@router.get("/pnl-calendar/calendar", summary="Retrieve PnL calendar day aggregates")
async def get_pnl_calendar_calendar(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    client = _get_orders_client(request)
    try:
        return await client.get_pnl_calendar_calendar(
            _pnl_calendar_params(
                start=start,
                end=end,
                symbol=symbol,
                strategy=strategy,
                month_anchor=month_anchor,
            )
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/pnl-calendar/performance", summary="Retrieve PnL performance statistics")
async def get_pnl_calendar_performance(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    client = _get_orders_client(request)
    try:
        return await client.get_pnl_calendar_performance(
            _pnl_calendar_params(
                start=start,
                end=end,
                symbol=symbol,
                strategy=strategy,
                month_anchor=month_anchor,
            )
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/pnl-calendar/trades", summary="Retrieve PnL calendar trade details")
async def get_pnl_calendar_trades(
    request: Request,
    trade_date: date = Query(..., alias="date"),
    symbol: str = Query(..., min_length=1),
    strategy: str | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    client = _get_orders_client(request)
    params: dict[str, Any] = {
        "date": trade_date.isoformat(),
        "symbol": symbol,
    }
    if strategy:
        params["strategy"] = strategy
    try:
        return await client.get_pnl_calendar_trades(params)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/pnl-calendar/charts/{chart}", summary="Retrieve a PnL chart series")
async def get_pnl_calendar_chart(
    chart: str,
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    symbol: str | None = Query(None),
    strategy: str | None = Query(None),
    month_anchor: date | None = Query(None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    if chart not in {"daily", "duration", "time", "symbols", "weekly"}:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"Unknown PnL chart '{chart}'"
        )
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    client = _get_orders_client(request)
    try:
        return await client.get_pnl_calendar_chart(
            chart,
            _pnl_calendar_params(
                start=start,
                end=end,
                symbol=symbol,
                strategy=strategy,
                month_anchor=month_anchor,
            ),
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    summary="Submit a new order",
)
@router.post(
    "/submit",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    include_in_schema=False,
)
async def submit_order(
    request: Request,
    payload: OrderSubmissionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        normalized_payload = _normalise_submission_payload(payload.model_dump())
        request_id = getattr(request.state, "request_id", None)
        if request_id and not normalized_payload.get("command_id"):
            normalized_payload["command_id"] = request_id
        record = await client.submit_order(normalized_payload)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.created",
        symbols=[str(record.symbol).upper()] if getattr(record, "symbol", None) else [],
        params={
            "order_id": record.id,
            "status": record.status,
            "order_type": normalized_payload.get("order_type"),
            "side": normalized_payload.get("side"),
        },
    )
    return OrderResponse(order=record)


@router.post(
    "/intent",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    summary="Submit a standardized order intent",
)
async def submit_order_intent(
    request: Request,
    payload: RuntimeOrderIntent,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        response: OrderCommandResponse = await client.submit_order_intent(
            payload.model_dump(by_alias=True, mode="json")
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.intent.submitted",
        symbols=[str(response.order.symbol).upper()]
        if getattr(response.order, "symbol", None)
        else [],
        params={
            "order_id": response.order.id,
            "intent_id": payload.intent_id,
            "decision_trace_id": payload.trace.decision_trace_id,
            "source": payload.source,
        },
    )
    return OrderResponse(
        order=response.order, executionResult=response.execution_result
    )


@router.post(
    "/exit",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    summary="Submit a standardized exit signal",
)
async def submit_exit_signal(
    request: Request,
    payload: RuntimeExitSignal,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        response: OrderCommandResponse = await client.submit_exit_signal(
            payload.model_dump(by_alias=True, mode="json")
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.exit.submitted",
        symbols=[str(response.order.symbol).upper()]
        if getattr(response.order, "symbol", None)
        else [],
        params={
            "order_id": response.order.id,
            "exit_id": payload.exit_id,
            "decision_trace_id": payload.trace.decision_trace_id,
            "scope": payload.scope,
            "reason_code": payload.reason_code,
        },
    )
    return OrderResponse(
        order=response.order, executionResult=response.execution_result
    )


@router.post(
    "/close_position",
    status_code=status.HTTP_200_OK,
    response_model=OrderResponse,
    summary="Close an open position",
)
async def close_position(
    request: Request,
    payload: ClosePositionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    position = await _find_position(
        request,
        payload.symbol,
        contract_id=payload.contract_id,
        local_symbol=payload.local_symbol,
        account_id=payload.account_id,
    )
    if position is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No open position for the requested symbol",
        )

    order_payload = _normalise_submission_payload(
        _build_order_from_position(
            position,
            requested_symbol=payload.symbol,
            double_quantity=False,
            source_tag="close-position",
        )
    )

    client = _get_orders_client(request)
    try:
        record = await client.submit_order(order_payload)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OrderResponse(order=record)


@router.post(
    "/reverse_position",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderResponse,
    summary="Reverse an open position",
)
async def reverse_position(
    request: Request,
    payload: SymbolOnlyRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    position = await _find_position(
        request,
        payload.symbol,
        contract_id=payload.contract_id,
        local_symbol=payload.local_symbol,
    )
    if position is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No open position for the requested symbol",
        )

    order_payload = _normalise_submission_payload(
        _build_order_from_position(
            position,
            requested_symbol=payload.symbol,
            double_quantity=True,
            source_tag="reverse-position",
        )
    )

    client = _get_orders_client(request)
    try:
        record = await client.submit_order(order_payload)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return OrderResponse(order=record)


@router.delete(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Cancel an order",
)
async def cancel_order(
    order_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    reason: str | None = Query(None, description="Optional cancellation reason"),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        record = await client.cancel_order(order_id, reason=reason)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.cancelled",
        symbols=[str(record.symbol).upper()] if getattr(record, "symbol", None) else [],
        params={"order_id": record.id, "status": record.status, "reason": reason},
    )
    return OrderResponse(order=record)


@router.post(
    "/cancel",
    response_model=OrderResponse,
    summary="Cancel an order (alias)",
)
async def cancel_order_alias(
    request: Request,
    payload: CancelOrderRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        record = await client.cancel_order_by_identifier(
            id=payload.id,
            adapter_id=payload.adapter_id,
            adapter_order_id=payload.adapter_order_id,
            client_order_id=payload.client_order_id,
            reason=payload.reason,
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.cancelled",
        symbols=[str(record.symbol).upper()] if getattr(record, "symbol", None) else [],
        params={
            "order_id": record.id,
            "status": record.status,
            "reason": payload.reason,
        },
    )
    return OrderResponse(order=record)


@router.post(
    "/modify_stop",
    response_model=OrderResponse,
    summary="Modify an active stop order price",
)
async def modify_stop_order(
    request: Request,
    payload: ModifyStopOrderRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> OrderResponse:
    client = _get_orders_client(request)
    try:
        record = await client.modify_stop_order(
            id=payload.id,
            adapter_id=payload.adapter_id,
            adapter_order_id=payload.adapter_order_id,
            client_order_id=payload.client_order_id,
            stop_price=payload.stop_price,
            reason=payload.reason,
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    _emit_audit_event(
        request,
        event_name="order.stop_modified",
        symbols=[str(record.symbol).upper()] if getattr(record, "symbol", None) else [],
        params={
            "order_id": record.id,
            "status": record.status,
            "stop_price": record.stop_price,
            "reason": payload.reason,
        },
    )
    return OrderResponse(order=record)


@router.post(
    "/cancel_all",
    summary="Cancel all active orders",
)
@router.post(
    "/bulk",
    summary="Cancel all active orders (alias)",
)
async def cancel_all_orders(
    request: Request,
    payload: CancelAllRequest | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_orders_client(request)
    try:
        result = await client.cancel_all(reason=payload.reason if payload else None)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return dict(result)


@router.post(
    "/sync",
    summary="Synchronise order state with the downstream broker",
)
async def sync_orders(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    client = _get_orders_client(request)
    timeout_base = getattr(request.app.state, "orders_client_timeout", None)
    timeout_multiplier = 3.0
    base_timeout = float(timeout_base or 5.0)
    sync_timeout = max(base_timeout * timeout_multiplier, 60.0)
    try:
        result: OrderSyncResponse = await client.sync_orders(timeout=sync_timeout)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc

    payload = {
        "accepted": bool(result.accepted),
        "job_id": result.job_id,
        "started": bool(result.started),
        "status": result.status,
        "received_at": result.received_at.isoformat(),
    }
    _emit_audit_event(
        request,
        event_name="order.sync.requested",
        level="info" if payload["accepted"] else "warn",
        params=dict(payload),
    )
    return payload


compat_router.include_router(router)
