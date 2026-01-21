"""Trade log CRUD routes for the Orders service."""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from ..models import TradeLogRecord, TradeLogType
from ..repository import TradeLogRepository

__all__ = ["router"]


router = APIRouter(tags=["trade_logs"])


WEEKLY_READONLY_FIELDS = {
    "weekly_total_trades",
    "weekly_pnl_result",
    "weekly_max_win",
    "weekly_max_loss",
    "weekly_win_rate",
}


class TradeLogPayload(BaseModel):
    date: date = Field(..., description="Log date")
    type: TradeLogType = Field(..., description="daily or weekly")
    user_id: int | None = None
    account_id: int | None = None
    trades_count: int | None = None
    overall_feeling: str | None = None
    fact_record: str | None = None
    learning_points: str | None = None
    improvement_direction: str | None = None
    self_affirmation: str | None = None
    associated_trades: list[Mapping[str, Any]] | list[Any] | None = None
    weekly_total_trades: int | None = None
    weekly_pnl_result: float | None = None
    weekly_max_win: float | None = None
    weekly_max_loss: float | None = None
    weekly_win_rate: float | None = None
    follows_daily_limit: bool | None = None
    success_planned_trades: int | None = None
    mistake_violated_plans: int | None = None
    mistake_emotional_factors: int | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None


class TradeLogUpdatePayload(BaseModel):
    date: date | None = None
    type: TradeLogType | None = None
    user_id: int | None = None
    account_id: int | None = None
    trades_count: int | None = None
    overall_feeling: str | None = None
    fact_record: str | None = None
    learning_points: str | None = None
    improvement_direction: str | None = None
    self_affirmation: str | None = None
    associated_trades: list[Mapping[str, Any]] | list[Any] | None = None
    weekly_total_trades: int | None = None
    weekly_pnl_result: float | None = None
    weekly_max_win: float | None = None
    weekly_max_loss: float | None = None
    weekly_win_rate: float | None = None
    follows_daily_limit: bool | None = None
    success_planned_trades: int | None = None
    mistake_violated_plans: int | None = None
    mistake_emotional_factors: int | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None


def _get_trade_log_repository(request: Request) -> TradeLogRepository:
    repository = getattr(request.app.state, "trade_log_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Trade log repository unavailable",
        )
    return repository


def _extract_trade_pnl(entry: Any) -> float | None:
    if entry is None:
        return None
    if isinstance(entry, (int, float)):
        return float(entry)
    if isinstance(entry, Mapping):
        for key in ("pnl", "profit", "return"):
            if key in entry and entry[key] is not None:
                try:
                    return float(entry[key])
                except (TypeError, ValueError):
                    continue
    return None


def _compute_weekly_metrics(associated_trades: Iterable[Any] | Mapping[str, Any] | None) -> dict[str, Any]:
    if isinstance(associated_trades, Mapping):
        trades_list = list(associated_trades.values())
    else:
        trades_list = list(associated_trades) if associated_trades else []
    if not trades_list:
        return {
            "weekly_total_trades": 0,
            "weekly_pnl_result": 0.0,
            "weekly_max_win": None,
            "weekly_max_loss": None,
            "weekly_win_rate": None,
        }

    pnl_values: list[float] = []
    for entry in trades_list:
        pnl_value = _extract_trade_pnl(entry)
        if pnl_value is not None:
            pnl_values.append(pnl_value)

    weekly_total = len(trades_list)
    pnl_total = float(sum(pnl_values)) if pnl_values else 0.0
    wins = [value for value in pnl_values if value > 0]
    losses = [value for value in pnl_values if value < 0]
    max_win = max(wins) if wins else None
    max_loss = min(losses) if losses else None
    win_rate = (len(wins) / len(pnl_values)) if pnl_values else None

    return {
        "weekly_total_trades": weekly_total,
        "weekly_pnl_result": pnl_total,
        "weekly_max_win": max_win,
        "weekly_max_loss": max_loss,
        "weekly_win_rate": win_rate,
    }


def _apply_trade_log_rules(
    payload: dict[str, Any],
    *,
    log_type: TradeLogType,
    associated_trades: Iterable[Any] | Mapping[str, Any] | None,
) -> dict[str, Any]:
    normalized = dict(payload)
    if log_type == TradeLogType.WEEKLY:
        normalized.update(_compute_weekly_metrics(associated_trades))
    else:
        for field in WEEKLY_READONLY_FIELDS:
            normalized[field] = None
    return normalized


@router.get("/api/trade_logs", summary="List trade logs")
async def list_trade_logs(
    request: Request,
    start: date | None = Query(None, description="Start date, inclusive"),
    end: date | None = Query(None, description="End date, inclusive"),
) -> dict[str, Any]:
    if start and end and start > end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start must be before or equal to end",
        )

    repository = _get_trade_log_repository(request)
    records = await repository.list(start=start, end=end)
    return {"items": [record.as_dict() for record in records]}


@router.post(
    "/api/trade_logs",
    status_code=status.HTTP_201_CREATED,
    summary="Create a trade log",
)
async def create_trade_log(request: Request, payload: TradeLogPayload) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    log_type = payload.type
    normalized = _apply_trade_log_rules(
        payload.model_dump(),
        log_type=log_type,
        associated_trades=payload.associated_trades,
    )
    record = TradeLogRecord(**normalized)
    created = await repository.create(record)
    return {"trade_log": created.as_dict()}


@router.put("/api/trade_logs/{log_id}", summary="Update a trade log")
async def update_trade_log(
    log_id: int,
    request: Request,
    payload: TradeLogUpdatePayload,
) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    existing = await repository.get_by_id(log_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")

    update_payload = payload.model_dump(exclude_unset=True)
    if "date" in update_payload and update_payload["date"] is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="date cannot be null")
    if "type" in update_payload and update_payload["type"] is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="type cannot be null")

    log_type = update_payload.get("type") or existing.type
    if log_type is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="type is required")

    associated_trades = update_payload.get("associated_trades", existing.associated_trades)
    update_payload = _apply_trade_log_rules(
        update_payload,
        log_type=log_type,
        associated_trades=associated_trades,
    )
    update_payload["type"] = log_type

    updated = await repository.update(log_id, update_payload)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")
    return {"trade_log": updated.as_dict()}


@router.delete("/api/trade_logs/{log_id}", summary="Delete a trade log")
async def delete_trade_log(log_id: int, request: Request) -> dict[str, Any]:
    repository = _get_trade_log_repository(request)
    deleted = await repository.delete(log_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trade log not found")
    return {"deleted": True}
