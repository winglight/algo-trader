"""Trade log CRUD routes for the Orders service."""


import datetime
from typing import Any, List, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from ..models import TradeLogRecord, TradeLogType
from ..repository import OrderRepository, TradeLogRepository
from ..services.trade_logs import compute_weekly_trade_log_metrics

__all__ = ["router"]


router = APIRouter(tags=["trade_logs"])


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
    success_planned_trades: int | None = None
    mistake_violated_plans: int | None = None
    mistake_emotional_factors: int | None = None
    next_good_habit: str | None = None
    next_mistake_to_avoid: str | None = None
    next_specific_actions: str | None = None
    weekly_affirmation: str | None = None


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


def _get_order_repository(request: Request) -> OrderRepository:
    repository = getattr(request.app.state, "order_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Order repository unavailable",
        )
    return repository
