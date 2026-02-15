"""Proxy routes for trade log operations via the Orders service."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping
import json

import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.server.orders import OrderServiceClient, OrderServiceResponseError, OrderServiceUnavailable
from src.server.security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceClient, StrategyServiceResponseError, StrategyServiceUnavailable

__all__ = ["router", "compat_router"]

router = APIRouter(tags=["trade_logs"])
compat_router = APIRouter(prefix="/api", tags=["trade_logs"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)

_SUPPORTED_PERIODS = {"daily", "weekly", "monthly", "yearly"}

_ORDERS_SCHEMA_WITH_COMMENT = [
    {"field": "id", "type": "BIGINT", "comment": "订单主键"},
    {"field": "symbol", "type": "VARCHAR", "comment": "交易标的符号"},
    {"field": "side", "type": "VARCHAR", "comment": "买卖方向"},
    {"field": "status", "type": "VARCHAR", "comment": "订单状态"},
    {"field": "quantity", "type": "DOUBLE", "comment": "下单数量"},
    {"field": "filled_quantity", "type": "DOUBLE", "comment": "成交数量"},
    {"field": "order_type", "type": "VARCHAR", "comment": "订单类型"},
    {"field": "strategy", "type": "VARCHAR", "comment": "策略标识"},
    {"field": "strategy_name", "type": "VARCHAR", "comment": "策略名称"},
    {"field": "executed_at", "type": "DATETIME", "comment": "成交时间"},
    {"field": "realized_pnl", "type": "DOUBLE", "comment": "已实现盈亏"},
    {"field": "commission", "type": "DOUBLE", "comment": "手续费"},
    {"field": "created_at", "type": "DATETIME", "comment": "创建时间"},
]

_TRADE_LOGS_SCHEMA_WITH_COMMENT = [
    {"field": "date", "type": "DATE", "comment": "复盘日期（周期锚点）"},
    {"field": "type", "type": "VARCHAR", "comment": "复盘周期: daily/weekly/monthly/yearly"},
    {"field": "overall_feeling", "type": "TEXT", "comment": "总体感受"},
    {"field": "fact_record", "type": "TEXT", "comment": "事实记录"},
    {"field": "learning_points", "type": "TEXT", "comment": "学习点"},
    {"field": "improvement_direction", "type": "TEXT", "comment": "改进方向"},
    {"field": "self_affirmation", "type": "TEXT", "comment": "自我肯定"},
    {"field": "system_strategy_improvement", "type": "TEXT", "comment": "系统及策略改进建议（Markdown）"},
    {"field": "associated_trades", "type": "JSON", "comment": "关联订单ID列表"},
    {"field": "llm_log_id", "type": "VARCHAR", "comment": "对应 LLM 调用日志 ID"},
]


class TradeLogAiGenerateRequest(BaseModel):
    period_type: str = Field(..., description="daily|weekly|monthly|yearly")
    date: str = Field(..., description="anchor date in YYYY-MM-DD")
    current_log: dict[str, Any] | None = Field(default=None)


class TradeLogAiGenerateResponse(BaseModel):
    payload: dict[str, Any]
    llm: dict[str, Any]


def _build_stream_event(event_type: str, **payload: Any) -> bytes:
    envelope = {"type": event_type, **payload}
    return f"{json.dumps(envelope, ensure_ascii=False)}\n".encode("utf-8")


def _get_orders_client(request: Request) -> OrderServiceClient:
    client = getattr(request.app.state, "orders_client", None)
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Orders service client is not configured",
        )
    return client


def _get_strategy_client(request: Request) -> StrategyServiceClient | None:
    client = getattr(request.app.state, "strategy_client", None)
    return client if isinstance(client, StrategyServiceClient) else None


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


def _parse_date_or_400(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date must be YYYY-MM-DD",
        ) from exc


def _resolve_period_bounds(period_type: str, anchor: date) -> tuple[datetime, datetime]:
    normalized = period_type.strip().lower()
    if normalized == "daily":
        start = datetime.combine(anchor, datetime.min.time(), tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        return start, end
    if normalized == "weekly":
        monday = anchor - timedelta(days=anchor.weekday())
        start = datetime.combine(monday, datetime.min.time(), tzinfo=timezone.utc)
        end = start + timedelta(days=7)
        return start, end
    if normalized == "monthly":
        start = datetime(anchor.year, anchor.month, 1, tzinfo=timezone.utc)
        if anchor.month == 12:
            end = datetime(anchor.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            end = datetime(anchor.year, anchor.month + 1, 1, tzinfo=timezone.utc)
        return start, end
    if normalized == "yearly":
        start = datetime(anchor.year, 1, 1, tzinfo=timezone.utc)
        end = datetime(anchor.year + 1, 1, 1, tzinfo=timezone.utc)
        return start, end
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="period_type must be daily/weekly/monthly/yearly",
    )


def _normalize_generated_trade_log_payload(
    generated: Mapping[str, Any],
    *,
    period_type: str,
    anchor_date: date,
    llm_log_id: str | None,
) -> dict[str, Any]:
    allowed_keys = {
        "trades_count",
        "overall_feeling",
        "fact_record",
        "learning_points",
        "improvement_direction",
        "self_affirmation",
        "associated_trades",
        "success_planned_trades",
        "mistake_violated_plans",
        "mistake_emotional_factors",
        "next_good_habit",
        "next_mistake_to_avoid",
        "next_specific_actions",
        "weekly_affirmation",
        "system_strategy_improvement",
    }
    payload: dict[str, Any] = {"date": anchor_date.isoformat(), "type": period_type}
    for key in allowed_keys:
        if key in generated:
            payload[key] = generated[key]
    if llm_log_id:
        payload["llm_log_id"] = llm_log_id
    return payload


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


@router.post(
    "/trade_logs/ai/generate",
    summary="Generate trade log payload with AI",
    response_class=StreamingResponse,
)
async def generate_trade_log_by_ai(
    request: Request,
    body: TradeLogAiGenerateRequest = Body(...),
    user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    del user
    period_type = body.period_type.strip().lower()
    if period_type not in _SUPPORTED_PERIODS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_type must be daily/weekly/monthly/yearly",
        )
    anchor = _parse_date_or_400(body.date)
    start_dt, end_dt = _resolve_period_bounds(period_type, anchor)

    orders_client = _get_orders_client(request)
    strategy_client = _get_strategy_client(request)
    headers = _extract_identity_headers(request)
    if strategy_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy service unavailable for LLM generation",
        )

    async def _iterator() -> AsyncIterator[bytes]:
        yield _build_stream_event(
            "processing",
            message="AI generating review payload",
            stage="collect_context",
        )
        try:
            orders_payload = await orders_client.list_orders(
                params={
                    "created_from": start_dt.isoformat(),
                    "created_to": end_dt.isoformat(),
                    "page": 1,
                    "page_size": 500,
                    "include_deleted": False,
                }
            )
        except OrderServiceUnavailable:
            yield _build_stream_event("error", message="Orders service unavailable")
            return
        except OrderServiceResponseError as exc:
            yield _build_stream_event("error", message=exc.detail or "Orders service request failed")
            return

        trade_logs_client_payload: Any = []
        try:
            trade_logs_client_payload = await orders_client.list_trade_logs(
                params={"start": anchor.isoformat(), "end": anchor.isoformat()},
                headers=headers,
            )
        except Exception:
            trade_logs_client_payload = []

        strategies_payload: list[dict[str, Any]] = []
        try:
            listing = await strategy_client.list_strategies(compact=True)
            strategies_payload = [entry.model_dump(mode="json") for entry in listing.strategies]
        except Exception:
            strategies_payload = []

        llm_body = {
            "module": "pnl_review",
            "variables": {
                "period_type": period_type,
                "start_date": start_dt.isoformat(),
                "end_date": end_dt.isoformat(),
                "orders": [item.model_dump(mode="json") for item in orders_payload.items],
                "strategies": strategies_payload,
                "orders_schema": _ORDERS_SCHEMA_WITH_COMMENT,
                "trade_logs_schema": _TRADE_LOGS_SCHEMA_WITH_COMMENT,
                "existing_trade_logs": trade_logs_client_payload,
                "current_log": body.current_log or {},
            },
        }

        yield _build_stream_event(
            "processing",
            message="Context ready, running LLM",
            stage="run_llm",
        )
        try:
            llm_result = await strategy_client.run_llm(llm_body)
        except StrategyServiceUnavailable:
            yield _build_stream_event("error", message="Strategy service unavailable for LLM generation")
            return
        except StrategyServiceResponseError as exc:
            yield _build_stream_event("error", message=exc.detail or "LLM service request failed")
            return

        generated_json = llm_result.get("json")
        if not isinstance(generated_json, Mapping):
            text = llm_result.get("text")
            try:
                parsed = json.loads(text) if isinstance(text, str) and text.strip() else None
            except Exception:
                parsed = None
            generated_json = parsed if isinstance(parsed, Mapping) else {}

        normalized_payload = _normalize_generated_trade_log_payload(
            generated_json,
            period_type=period_type,
            anchor_date=anchor,
            llm_log_id=str(llm_result.get("log_id") or "").strip() or None,
        )
        yield _build_stream_event(
            "result",
            payload=normalized_payload,
            llm={
                "ok": bool(llm_result.get("ok")),
                "error": llm_result.get("error"),
                "log_id": llm_result.get("log_id"),
                "model": llm_result.get("model"),
                "duration_ms": llm_result.get("duration_ms"),
            },
        )

    return StreamingResponse(_iterator(), media_type="application/x-ndjson")
