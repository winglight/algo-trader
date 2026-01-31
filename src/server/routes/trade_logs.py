"""Proxy routes for trade log operations via the Orders service."""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping

import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status

from src.server.orders import OrderServiceClient, OrderServiceResponseError, OrderServiceUnavailable
from src.server.security import AuthenticatedUser, get_current_user

__all__ = ["router", "compat_router"]

router = APIRouter(tags=["trade_logs"])
compat_router = APIRouter(prefix="/api", tags=["trade_logs"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)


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


def _extract_identity_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header_name in ("X-User-Id", "X-Account-Id"):
        value = request.headers.get(header_name)
        if value:
            headers[header_name] = value
    return headers


def _build_query_params(
    start: date | None,
    end: date | None,
    user_id: int | None,
    account_id: int | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if start is not None:
        params["start"] = start.isoformat()
    if end is not None:
        params["end"] = end.isoformat()
    if user_id is not None:
        params["user_id"] = user_id
    if account_id is not None:
        params["account_id"] = account_id
    return params


@router.get("/trade_logs", summary="List trade logs")
async def list_trade_logs(
    request: Request,
    start: date | None = Query(None, description="Filter logs after this date"),
    end: date | None = Query(None, description="Filter logs before this date"),
    user_id: int | None = Query(None, description="Filter by user identifier"),
    account_id: int | None = Query(None, description="Filter by account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    del user
    client = _get_orders_client(request)
    params = _build_query_params(start, end, user_id, account_id)
    headers = _extract_identity_headers(request)
    try:
        return await client.list_trade_logs(params=params, headers=headers)
    except OrderServiceUnavailable as exc:
        LOGGER.warning("Orders service unavailable while listing trade logs", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service unavailable",
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/trade_logs/{log_id}", summary="Get trade log by id")
async def get_trade_log(
    request: Request,
    log_id: int,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    del user
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request)
    try:
        return await client.get_trade_log(log_id, params=params, headers=headers)
    except OrderServiceUnavailable as exc:
        LOGGER.warning("Orders service unavailable while loading trade log", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service unavailable",
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.post("/trade_logs", status_code=status.HTTP_201_CREATED, summary="Create trade log")
async def create_trade_log(
    request: Request,
    payload: Mapping[str, Any] = Body(...),
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    del user
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request)
    try:
        return await client.create_trade_log(payload, params=params, headers=headers)
    except OrderServiceUnavailable as exc:
        LOGGER.warning("Orders service unavailable while creating trade log", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service unavailable",
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.patch("/trade_logs/{log_id}", summary="Update trade log")
async def update_trade_log(
    request: Request,
    log_id: int,
    payload: Mapping[str, Any] = Body(...),
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    del user
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request)
    try:
        return await client.update_trade_log(log_id, payload, params=params, headers=headers)
    except OrderServiceUnavailable as exc:
        LOGGER.warning("Orders service unavailable while updating trade log", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service unavailable",
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.delete(
    "/trade_logs/{log_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete trade log",
)
async def delete_trade_log(
    request: Request,
    log_id: int,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    del user
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request)
    try:
        await client.delete_trade_log(log_id, params=params, headers=headers)
    except OrderServiceUnavailable as exc:
        LOGGER.warning("Orders service unavailable while deleting trade log", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service unavailable",
        ) from exc
    except OrderServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


compat_router.include_router(router)
