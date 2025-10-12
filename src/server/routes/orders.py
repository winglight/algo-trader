"""Proxy routes aggregating operations from the Orders microservice."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict

from ..orders import (
    OrderListResponse,
    OrderRecordPayload,
    OrderServiceClient,
    OrderServiceResponseError,
    OrderServiceUnavailable,
)
from ..security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/orders", tags=["orders"])
compat_router = APIRouter(prefix="/api", tags=["orders"], include_in_schema=False)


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
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str | None = None
    order_source: str | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    notes: str | None = None
    raw_payload: dict[str, Any] | None = None


class OrderResponse(BaseModel):
    """Envelope returned for single-order operations."""

    order: OrderRecordPayload


class CancelOrderRequest(BaseModel):
    """Payload accepted by the bulk cancel alias endpoint."""

    order_id: int
    reason: str | None = None


class CancelAllRequest(BaseModel):
    """Payload accepted when cancelling all orders."""

    reason: str | None = None


def _get_orders_client(request: Request) -> OrderServiceClient:
    client = getattr(request.app.state, "orders_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service client is not configured",
        )
    return client


def _handle_response_error(exc: OrderServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("", response_model=OrderListResponse, summary="List orders")
async def list_orders(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    symbol: str | None = Query(None, description="Filter by symbol"),
    status: list[str] = Query(default_factory=list, description="Filter by status"),
    strategy: str | None = Query(None, description="Filter by strategy identifier"),
    order_source: str | None = Query(
        None,
        description="Filter by order source",
        alias="source",
    ),
    account: str | None = Query(None, description="Filter by IB account"),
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
    }
    if symbol:
        params["symbol"] = symbol
    if status:
        params["status"] = status
    if strategy:
        params["strategy"] = strategy
    if order_source:
        params["order_source"] = order_source
    if account:
        params["account"] = account
    if start:
        params["start"] = start.isoformat()
    if end:
        params["end"] = end.isoformat()

    try:
        return await client.list_orders(params)
    except OrderServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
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
        record = await client.submit_order(payload.model_dump())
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
    return await cancel_order(
        payload.order_id,
        request,
        user,
        reason=payload.reason,
    )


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


compat_router.include_router(router)
