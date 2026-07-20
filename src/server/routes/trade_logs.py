"""Proxy routes for trade log operations via the Orders service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from typing import Any, Mapping
import csv
import hashlib
import json
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

import logging

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.server.orders import OrderServiceClient, OrderServiceResponseError, OrderServiceUnavailable
from src.server.routes.cloud_gateway import cloud_gateway_service_url_from_request, cloud_session_headers_from_request
from src.server.routes.llm import _language_for_user, _resolve_service_url as _resolve_llm_service_url
from src.server.security import AuthenticatedUser, get_current_user
from src.server.strategy import StrategyServiceClient

__all__ = ["router", "compat_router"]

router = APIRouter(tags=["trade_logs"])
compat_router = APIRouter(prefix="/api", tags=["trade_logs"], include_in_schema=False)

LOGGER = logging.getLogger(__name__)
_AI_GENERATION_GUARD = asyncio.Lock()
_AI_GENERATION_INFLIGHT_KEYS: set[str] = set()
_AI_CREDIT_ESTIMATE_CACHE_TTL_SECONDS = 300.0
_AI_CREDIT_ESTIMATE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_SUPPORTED_PERIODS = {"daily", "weekly", "monthly", "yearly"}
_MARKET_TZ = ZoneInfo("America/New_York")
_WEEKLY_VIOLATED_PLAN_OPTIONS: tuple[str, ...] = (
    "计划外开仓",
    "逆势加仓",
    "未按止损执行",
    "提前止盈",
    "过度交易",
    "仓位失控",
)
_WEEKLY_EMOTIONAL_FACTOR_OPTIONS: tuple[str, ...] = (
    "贪婪",
    "恐惧",
    "犹豫",
    "报复性交易",
    "FOMO",
    "疲劳交易",
)
_ORDER_REVIEW_FIELDS: tuple[str, ...] = (
    "id",
    "executed_at",
    "symbol",
    "side",
    "status",
    "order_type",
    "quantity",
    "filled_quantity",
    "avg_fill_price",
    "realized_pnl",
    "commission",
    "strategy",
    "strategy_name",
    "notes",
)
_STRATEGY_REVIEW_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "title",
    "description",
    "enabled",
    "active",
    "strategy_type",
    "primary_symbol",
    "data_source",
    "strategy_origin",
    "parameters",
)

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


def _coerce_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _normalize_credit_estimate_item(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("pnl_review_credit_estimate_missing")
    item = value
    credits = _coerce_int(item.get("credits"), 0)
    min_credits = _coerce_int(item.get("minCredits"), credits)
    max_credits = _coerce_int(item.get("maxCredits"), credits)
    if credits <= 0 or min_credits < 0 or max_credits < 0 or min_credits > max_credits:
        raise ValueError("invalid_pnl_review_credit_estimate")
    return {
        "code": "pnl_review",
        "label": str(item.get("label") or "PnL review AI generation"),
        "credits": credits,
        "minCredits": min_credits,
        "maxCredits": max_credits,
        "description": str(item.get("description") or ""),
        "source": "cloud_platform",
    }


async def _fetch_pnl_review_credit_estimate(request: Request) -> dict[str, Any]:
    gateway_url = cloud_gateway_service_url_from_request(request).rstrip("/")
    cache_key = gateway_url or "default"
    cached = _AI_CREDIT_ESTIMATE_CACHE.get(cache_key)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        return dict(cached[1])

    headers = {"Accept": "application/json", **cloud_session_headers_from_request(request)}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{gateway_url}/cloud/studio/config", headers=headers)
        response.raise_for_status()
        payload = response.json()
        credit_estimates = payload.get("creditEstimates") if isinstance(payload, Mapping) else {}
        items = credit_estimates.get("items") if isinstance(credit_estimates, Mapping) else {}
        estimate = _normalize_credit_estimate_item(items.get("pnl_review") if isinstance(items, Mapping) else None)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=exc.response.text.strip() or "Failed to load cloud credit estimate",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc) or "Failed to load cloud credit estimate",
        ) from exc

    _AI_CREDIT_ESTIMATE_CACHE[cache_key] = (now + _AI_CREDIT_ESTIMATE_CACHE_TTL_SECONDS, dict(estimate))
    return estimate


async def _run_trade_log_llm(
    request: Request,
    user: AuthenticatedUser,
    body: Mapping[str, Any],
) -> dict[str, Any]:
    base_url, timeout, warning, via_cloud_gateway = await _resolve_llm_service_url(request)
    if not base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=warning or "Agents LLM service is unavailable",
        )
    if via_cloud_gateway:
        base_url = cloud_gateway_service_url_from_request(request)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Cloud-User-Language": _language_for_user(user),
    }
    if via_cloud_gateway:
        headers.update(cloud_session_headers_from_request(request))
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
            response = await client.post("/agents/llm/run", json=dict(body), headers=headers)
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text.strip() or "Cloud Agents LLM request failed"
        raise HTTPException(status_code=exc.response.status_code, detail=detail) from exc
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc).strip() or "Cloud Agents LLM request failed",
        ) from exc
    if not isinstance(payload, Mapping):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Cloud Agents LLM returned an unexpected payload",
        )
    return dict(payload)


def _handle_response_error(exc: OrderServiceResponseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _normalize_identity_header_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isascii():
        return text
    digest = hashlib.sha256(text.encode("utf-8")).digest()[:8]
    return str(int.from_bytes(digest, "big", signed=False))


def _extract_identity_headers(
    request: Request, user: AuthenticatedUser | None = None
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header_name in ("X-User-Id", "X-Account-Id"):
        value = _normalize_identity_header_value(request.headers.get(header_name))
        if value:
            headers[header_name] = value
    if "X-User-Id" not in headers and user is not None:
        fallback = _normalize_identity_header_value(user.username)
        if fallback:
            headers["X-User-Id"] = fallback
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


def _resolve_period_bounds(
    period_type: str, anchor: date
) -> tuple[datetime, datetime, datetime, datetime]:
    normalized = period_type.strip().lower()
    if normalized == "daily":
        start_local = datetime.combine(anchor, datetime.min.time(), tzinfo=_MARKET_TZ)
        end_local = start_local + timedelta(days=1)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), start_local, end_local
    if normalized == "weekly":
        monday = anchor - timedelta(days=anchor.weekday())
        start_local = datetime.combine(monday, datetime.min.time(), tzinfo=_MARKET_TZ)
        end_local = start_local + timedelta(days=7)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), start_local, end_local
    if normalized == "monthly":
        start_local = datetime(anchor.year, anchor.month, 1, tzinfo=_MARKET_TZ)
        if anchor.month == 12:
            end_local = datetime(anchor.year + 1, 1, 1, tzinfo=_MARKET_TZ)
        else:
            end_local = datetime(anchor.year, anchor.month + 1, 1, tzinfo=_MARKET_TZ)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), start_local, end_local
    if normalized == "yearly":
        start_local = datetime(anchor.year, 1, 1, tzinfo=_MARKET_TZ)
        end_local = datetime(anchor.year + 1, 1, 1, tzinfo=_MARKET_TZ)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), start_local, end_local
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
        if key not in generated:
            continue
        value = generated[key]
        if key in {
            "overall_feeling",
            "fact_record",
            "learning_points",
            "improvement_direction",
            "self_affirmation",
            "next_good_habit",
            "next_mistake_to_avoid",
            "next_specific_actions",
            "weekly_affirmation",
            "system_strategy_improvement",
        } and isinstance(value, (Mapping, list)):
            payload[key] = json.dumps(value, ensure_ascii=False, indent=2)
            continue
        payload[key] = value

    alias_map = {
        "planned_trades": "success_planned_trades",
        "violated_plans": "mistake_violated_plans",
        "emotional_factors": "mistake_emotional_factors",
        "good_habit_to_keep": "next_good_habit",
        "mistake_to_avoid": "next_mistake_to_avoid",
        "specific_actions": "next_specific_actions",
    }
    for source_key, target_key in alias_map.items():
        if target_key in payload or source_key not in generated:
            continue
        payload[target_key] = generated[source_key]

    if "success_planned_trades" not in payload and "emotional_stability" in generated:
        payload["success_planned_trades"] = generated["emotional_stability"]

    stats_payload = generated.get("stats")
    if "trades_count" not in payload and isinstance(stats_payload, Mapping):
        realized_trade_events = stats_payload.get("realized_trade_events")
        total_orders_in_range = stats_payload.get("total_orders_in_range")
        if isinstance(realized_trade_events, (int, float)):
            payload["trades_count"] = int(realized_trade_events)
        elif isinstance(total_orders_in_range, (int, float)):
            payload["trades_count"] = int(total_orders_in_range)
    if llm_log_id:
        payload["llm_log_id"] = llm_log_id
    return payload


def _extract_json_mapping_from_text(text: Any) -> Mapping[str, Any] | None:
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
    if isinstance(parsed, Mapping):
        return parsed
    try:
        match = json.loads(raw[raw.find("{") : raw.rfind("}") + 1]) if "{" in raw and "}" in raw else None
    except Exception:
        match = None
    if isinstance(match, Mapping):
        return match
    return None


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compact_order_for_review(raw: Mapping[str, Any]) -> dict[str, Any]:
    reduced: dict[str, Any] = {}
    for key in _ORDER_REVIEW_FIELDS:
        reduced[key] = raw.get(key)
    return reduced


def _compact_strategy_for_review(raw: Mapping[str, Any]) -> dict[str, Any]:
    reduced: dict[str, Any] = {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "title": raw.get("title"),
        "description": raw.get("description"),
        "enabled": raw.get("enabled"),
        "active": raw.get("active"),
        "strategy_type": raw.get("strategy_type"),
        "primary_symbol": raw.get("primary_symbol") or raw.get("symbol"),
        "data_source": raw.get("data_source"),
        "strategy_origin": raw.get("strategy_origin"),
    }
    parameters = raw.get("parameters")
    if isinstance(parameters, list):
        reduced["parameters"] = [
            {
                "name": item.get("name"),
                "value": item.get("value"),
            }
            for item in parameters
            if isinstance(item, Mapping) and item.get("name")
        ]
    elif isinstance(parameters, Mapping):
        reduced["parameters"] = dict(parameters)
    else:
        reduced["parameters"] = None
    return reduced


def _rows_to_csv(rows: list[Mapping[str, Any]], headers: tuple[str, ...]) -> str:
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(headers), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        normalized: dict[str, Any] = {}
        for key in headers:
            value = row.get(key)
            if isinstance(value, (dict, list)):
                normalized[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            elif value is None:
                normalized[key] = ""
            else:
                normalized[key] = value
        writer.writerow(normalized)
    return buffer.getvalue()


@router.get("/trade_logs", summary="List trade logs")
async def list_trade_logs(
    request: Request,
    start: date | None = Query(None, description="Filter logs after this date"),
    end: date | None = Query(None, description="Filter logs before this date"),
    user_id: int | None = Query(None, description="Filter by user identifier"),
    account_id: int | None = Query(None, description="Filter by account identifier"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    client = _get_orders_client(request)
    params = _build_query_params(start, end, user_id, account_id)
    headers = _extract_identity_headers(request, user)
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
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request, user)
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
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request, user)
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
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request, user)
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
    client = _get_orders_client(request)
    params = _build_query_params(None, None, user_id, account_id)
    headers = _extract_identity_headers(request, user)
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


@router.get(
    "/trade_logs/ai/credit-estimate",
    summary="Retrieve cached cloud credit estimate for trade log AI generation",
)
async def get_trade_log_ai_credit_estimate(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    del user
    estimate = await _fetch_pnl_review_credit_estimate(request)
    return {"estimate": estimate}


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
    period_type = body.period_type.strip().lower()
    if period_type not in _SUPPORTED_PERIODS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="period_type must be daily/weekly/monthly/yearly",
        )
    anchor = _parse_date_or_400(body.date)
    start_dt, end_dt, start_local, end_local = _resolve_period_bounds(period_type, anchor)
    request_id = f"pnl-review-{uuid4()}"

    orders_client = _get_orders_client(request)
    strategy_client = _get_strategy_client(request)
    headers = _extract_identity_headers(request, user)

    user_scope = headers.get("X-User-Id", "anon-user")
    account_scope = headers.get("X-Account-Id", "anon-account")
    inflight_key = f"{user_scope}:{account_scope}:{period_type}:{anchor.isoformat()}"
    async with _AI_GENERATION_GUARD:
        if inflight_key in _AI_GENERATION_INFLIGHT_KEYS:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An AI generation request for this period is already in progress",
            )
        _AI_GENERATION_INFLIGHT_KEYS.add(inflight_key)

    async def _iterator() -> AsyncIterator[bytes]:
        try:
            LOGGER.info(
                "trade_logs.ai.generate.start request_id=%s key=%s period=%s date=%s",
                request_id,
                inflight_key,
                period_type,
                anchor.isoformat(),
            )
            yield _build_stream_event(
                "processing",
                message="开始准备复盘上下文",
                stage="init",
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

            raw_orders = [item.model_dump(mode="json") for item in orders_payload.items]
            compact_orders: list[dict[str, Any]] = []
            for raw_order in raw_orders:
                executed_at = _parse_timestamp(raw_order.get("executed_at"))
                created_at = _parse_timestamp(raw_order.get("created_at"))
                target_ts = executed_at or created_at
                if target_ts is None:
                    continue
                if not (start_dt <= target_ts < end_dt):
                    continue
                compact_orders.append(_compact_order_for_review(raw_order))
            orders_csv = _rows_to_csv(compact_orders, _ORDER_REVIEW_FIELDS)
            yield _build_stream_event(
                "processing",
                message=f"已查询订单（{len(compact_orders)}条）",
                stage="orders_loaded",
            )

            trade_logs_client_payload: Any = []
            try:
                trade_logs_client_payload = await orders_client.list_trade_logs(
                    params={"start": anchor.isoformat(), "end": anchor.isoformat()},
                    headers=headers,
                )
            except Exception:
                trade_logs_client_payload = []

            strategies_payload: list[dict[str, Any]] = []
            if strategy_client is not None:
                try:
                    listing = await strategy_client.list_strategies(compact=True)
                    raw_strategies = [entry.model_dump(mode="json") for entry in listing.strategies]
                    all_strategies_payload = [
                        _compact_strategy_for_review(item) for item in raw_strategies
                    ]
                    referenced_strategy_ids = {
                        str(item.get("strategy") or "").strip()
                        for item in compact_orders
                        if str(item.get("strategy") or "").strip()
                    }
                    referenced_strategy_names = {
                        str(item.get("strategy_name") or "").strip()
                        for item in compact_orders
                        if str(item.get("strategy_name") or "").strip()
                    }
                    strategies_payload = [
                        item
                        for item in all_strategies_payload
                        if (
                            str(item.get("id") or "").strip() in referenced_strategy_ids
                            or str(item.get("name") or "").strip() in referenced_strategy_names
                        )
                    ]
                except Exception:
                    strategies_payload = []
            strategies_csv = _rows_to_csv(strategies_payload, _STRATEGY_REVIEW_FIELDS)
            yield _build_stream_event(
                "processing",
                message=f"已查询策略（{len(strategies_payload)}条）",
                stage="strategies_loaded",
            )

            orders_file_base = f"orders_{period_type}_{anchor.isoformat()}"
            strategies_file_base = f"strategies_{period_type}_{anchor.isoformat()}"
            llm_files = [
                {"name": f"{orders_file_base}.csv", "format": "csv", "content": orders_csv},
                {"name": f"{strategies_file_base}.csv", "format": "csv", "content": strategies_csv},
                {
                    "name": "review_context.json",
                    "format": "json",
                    "content": json.dumps(
                        {
                            "ordersSchema": _ORDERS_SCHEMA_WITH_COMMENT,
                            "tradeLogsSchema": _TRADE_LOGS_SCHEMA_WITH_COMMENT,
                            "existingTradeLogs": trade_logs_client_payload,
                            "currentLog": body.current_log or {},
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=str,
                    ),
                },
            ]

            llm_body = {
                "module": "pnl_review",
                "template_id": "pnl-review-weekly" if period_type == "weekly" else "pnl-review-default",
                "request_id": request_id,
                "variables": {
                    "period_type": period_type,
                    "start_date": start_local.isoformat(),
                    "end_date": end_local.isoformat(),
                    "timezone": "America/New_York",
                    "orders": f"见附件 {orders_file_base}.csv",
                    "strategies": f"见附件 {strategies_file_base}.csv",
                    "orders_count": len(compact_orders),
                    "strategies_count": len(strategies_payload),
                    "orders_file_name_csv": f"{orders_file_base}.csv",
                    "strategies_file_name_csv": f"{strategies_file_base}.csv",
                    "files": llm_files,
                    "violated_plan_options": list(_WEEKLY_VIOLATED_PLAN_OPTIONS),
                    "emotional_factor_options": list(_WEEKLY_EMOTIONAL_FACTOR_OPTIONS),
                },
            }

            yield _build_stream_event(
                "processing",
                message="已生成Prompt上下文",
                stage="prompt_ready",
            )
            yield _build_stream_event(
                "processing",
                message="已提交AI服务器，等待返回",
                stage="llm_submitted",
            )
            LOGGER.info("trade_logs.ai.generate.llm_call request_id=%s", request_id)
            try:
                llm_result = await _run_trade_log_llm(request, user, llm_body)
            except HTTPException as exc:
                yield _build_stream_event("error", message=str(exc.detail or "LLM service request failed"))
                return

            generated_json = llm_result.get("json")
            if not isinstance(generated_json, Mapping):
                generated_json = _extract_json_mapping_from_text(llm_result.get("text"))

            llm_log_id = str(llm_result.get("log_id") or "").strip() or None
            if not isinstance(generated_json, Mapping):
                generated_json = {}

            normalized_payload = _normalize_generated_trade_log_payload(
                generated_json,
                period_type=period_type,
                anchor_date=anchor,
                llm_log_id=llm_log_id,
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
                    "request_id": request_id,
                },
            )
            LOGGER.info(
                "trade_logs.ai.generate.done request_id=%s llm_ok=%s log_id=%s",
                request_id,
                bool(llm_result.get("ok")),
                str(llm_result.get("log_id") or ""),
            )
        finally:
            async with _AI_GENERATION_GUARD:
                _AI_GENERATION_INFLIGHT_KEYS.discard(inflight_key)

    return StreamingResponse(_iterator(), media_type="application/x-ndjson")
