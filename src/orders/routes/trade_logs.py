"""Trade log CRUD routes for the Orders service."""


import datetime
import hashlib
import logging
from typing import Any, List, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from src.orders.models import TradeLogType
from src.orders.repository import OrderRepository, TradeLogRepository
from src.orders.services.trade_logs import compute_weekly_trade_log_metrics

__all__ = ["router"]


router = APIRouter(tags=["trade_logs"])
LOGGER = logging.getLogger(__name__)


WEEKLY_READONLY_FIELDS = {
    "weekly_total_trades",
    "weekly_pnl_result",
    "weekly_max_win",
    "weekly_max_loss",
    "weekly_win_rate",
    "follows_daily_limit",
}


class TradeLogPayload(BaseModel):
    date: datetime.date = Field(..., description="Log date")
    type: TradeLogType = Field(..., description="daily or weekly")
    user_id: int | None = None
    account_id: int | None = None
    trades_count: int | None = None
    overall_feeling: str | None = None
    fact_record: str | None = None
    learning_points: str | None = None
    improvement_direction: str | None = None
    self_affirmation: str | None = None
    associated_trades: Any | None = None
    weekly_total_trades: int | None = None
    weekly_pnl_result: float | None = None
    weekly_max_win: float | None = None
    weekly_max_loss: float | None = None
    weekly_win_rate: float | None = None
    follows_daily_limit: bool | None = None
    success_planned_trades: list[str] | str | None = None
    mistake_violated_plans: list[str] | str | None = None
    mistake_emotional_factors: list[str] | str | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None
    system_strategy_improvement: str | None = None
    llm_log_id: str | None = None


class TradeLogUpdatePayload(BaseModel):
    date: datetime.date | None = None
    type: TradeLogType | None = None
    user_id: int | None = None
    account_id: int | None = None
    trades_count: int | None = None
    overall_feeling: str | None = None
    fact_record: str | None = None
    learning_points: str | None = None
    improvement_direction: str | None = None
    self_affirmation: str | None = None
    associated_trades: Any | None = None
    weekly_total_trades: int | None = None
    weekly_pnl_result: float | None = None
    weekly_max_win: float | None = None
    weekly_max_loss: float | None = None
    weekly_win_rate: float | None = None
    follows_daily_limit: bool | None = None
    success_planned_trades: list[str] | str | None = None
    mistake_violated_plans: list[str] | str | None = None
    mistake_emotional_factors: list[str] | str | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None
    system_strategy_improvement: str | None = None
    llm_log_id: str | None = None


def _get_trade_log_repository(request: Request) -> TradeLogRepository:
    repository = getattr(request.app.state, "trade_log_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Trade log repository unavailable",
        )
    return repository


def _get_order_repository(request: Request) -> OrderRepository:
    repository = getattr(request.app.state, "order_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Order repository unavailable",
        )
    return repository


def _hash_identity_value(value: str) -> int:
    digest = hashlib.sha256(value.encode("utf-8")).digest()[:8]
    return int.from_bytes(digest, "big", signed=False)


def _parse_identity_value(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return _hash_identity_value(text)


def _resolve_identity(
    request: Request,
    user_id: int | None,
    account_id: int | None,
) -> tuple[int | None, int | None]:
    resolved_user_id = user_id
    resolved_account_id = account_id
    if resolved_user_id is None:
        resolved_user_id = _parse_identity_value(request.headers.get("X-User-Id"))
    if resolved_account_id is None:
        resolved_account_id = _parse_identity_value(request.headers.get("X-Account-Id"))
    if resolved_user_id is None and resolved_account_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing trade log identity",
        )
    return resolved_user_id, resolved_account_id


def _ensure_identity_matches(payload: Mapping[str, Any], user_id: int | None, account_id: int | None) -> None:
    if user_id is not None and payload.get("user_id") not in (None, user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Trade log user mismatch",
        )
    if account_id is not None and payload.get("account_id") not in (None, account_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Trade log account mismatch",
        )


def _apply_identity(payload: dict[str, Any], user_id: int | None, account_id: int | None) -> None:
    if user_id is not None:
        payload["user_id"] = user_id
    if account_id is not None:
        payload["account_id"] = account_id


def _is_missing_trade_logs_table_error(exc: Exception) -> bool:
    original = getattr(exc, "orig", None)
    args = getattr(original, "args", None)
    if isinstance(args, tuple) and args:
        code = args[0]
        if code == 1146:
            return True

    message = str(exc).lower()
    if "trade_logs" not in message:
        return False
    return (
        "doesn't exist" in message
        or "does not exist" in message
        or "no such table" in message
    )


def _is_weekly_log_type(value: Any) -> bool:
    if isinstance(value, TradeLogType):
        return value.value == TradeLogType.WEEKLY.value
    if isinstance(value, str):
        return value.strip().lower() == TradeLogType.WEEKLY.value
    return False


async def _apply_weekly_metrics(
    payload: dict[str, Any],
    request: Request,
    target_date: datetime.date,
) -> None:
    order_repository = _get_order_repository(request)
    metrics = await compute_weekly_trade_log_metrics(order_repository, target_date)
    for field in WEEKLY_READONLY_FIELDS:
        if field in metrics:
            payload[field] = metrics[field]


@router.get("/trade_logs", summary="List trade logs")
async def list_trade_logs(
    request: Request,
    start: datetime.date | None = Query(None, description="Filter logs after this date"),
    end: datetime.date | None = Query(None, description="Filter logs before this date"),
    user_id: int | None = Query(None, description="Filter by user identifier"),
    account_id: int | None = Query(None, description="Filter by account identifier"),
) -> List[dict[str, Any]]:
    repository = _get_trade_log_repository(request)
    resolved_user_id, resolved_account_id = _resolve_identity(request, user_id, account_id)
    try:
        records = await repository.list(
            start=start,
            end=end,
            user_id=resolved_user_id,
            account_id=resolved_account_id,
        )
    except Exception as exc:
        if _is_missing_trade_logs_table_error(exc):
            LOGGER.warning("trade_logs table is missing; returning empty trade logs list")
            return []
        raise
    return [record.as_dict() for record in records]


@router.get("/trade_logs/{log_id}", summary="Get trade log by id")
async def get_trade_log(
    request: Request,
    log_id: int,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    resolved_user_id, resolved_account_id = _resolve_identity(request, user_id, account_id)
    record = await repository.get_by_id_for_owner(
        log_id,
        user_id=resolved_user_id,
        account_id=resolved_account_id,
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")
    return record.as_dict()


@router.post("/trade_logs", status_code=status.HTTP_201_CREATED, summary="Create trade log")
async def create_trade_log(
    request: Request,
    payload: TradeLogPayload,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    resolved_user_id, resolved_account_id = _resolve_identity(request, user_id, account_id)
    payload_dict = payload.model_dump()
    _ensure_identity_matches(payload_dict, resolved_user_id, resolved_account_id)
    _apply_identity(payload_dict, resolved_user_id, resolved_account_id)

    if _is_weekly_log_type(payload.type) and payload.date is not None:
        await _apply_weekly_metrics(payload_dict, request, payload.date)

    record = await repository.create(payload_dict)
    return record.as_dict()


@router.patch("/trade_logs/{log_id}", summary="Update trade log")
async def update_trade_log(
    request: Request,
    log_id: int,
    payload: TradeLogUpdatePayload,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    resolved_user_id, resolved_account_id = _resolve_identity(request, user_id, account_id)
    existing = await repository.get_by_id_for_owner(
        log_id,
        user_id=resolved_user_id,
        account_id=resolved_account_id,
    )
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")

    payload_dict = payload.model_dump(exclude_unset=True)
    _ensure_identity_matches(payload_dict, resolved_user_id, resolved_account_id)
    _apply_identity(payload_dict, resolved_user_id, resolved_account_id)

    target_type = payload_dict.get("type", existing.type)
    target_date = payload_dict.get("date", existing.date)
    if _is_weekly_log_type(target_type) and target_date is not None:
        await _apply_weekly_metrics(payload_dict, request, target_date)
    elif _is_weekly_log_type(target_type):
        for field in WEEKLY_READONLY_FIELDS:
            payload_dict.pop(field, None)

    record = await repository.update_for_owner(
        log_id,
        payload_dict,
        user_id=resolved_user_id,
        account_id=resolved_account_id,
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")
    return record.as_dict()


@router.delete("/trade_logs/{log_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete trade log")
async def delete_trade_log(
    request: Request,
    log_id: int,
    user_id: int | None = Query(None, description="User identifier"),
    account_id: int | None = Query(None, description="Account identifier"),
) -> None:
    repository = _get_trade_log_repository(request)
    resolved_user_id, resolved_account_id = _resolve_identity(request, user_id, account_id)
    deleted = await repository.delete_for_owner(
        log_id,
        user_id=resolved_user_id,
        account_id=resolved_account_id,
    )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")
