"""Trade log metric helpers."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from ..models import OrderFillRecord
from ..repository import OrderRepository

__all__ = ["compute_weekly_trade_log_metrics"]


def _week_bounds(target_date: date) -> tuple[datetime, datetime]:
    """Return ISO week bounds [start, end) in UTC for the given date."""
    week_start = target_date - timedelta(days=target_date.weekday())
    week_end = week_start + timedelta(days=7)
    start_dt = datetime.combine(week_start, time.min, tzinfo=timezone.utc)
    end_dt = datetime.combine(week_end, time.min, tzinfo=timezone.utc)
    return start_dt, end_dt


def _normalize_fill_pnl(fill: OrderFillRecord) -> float | None:
    realized = fill.realized_pnl
    if realized is None:
        return None
    multiplier = fill.price_multiplier if fill.price_multiplier is not None else 1.0
    try:
        return float(realized) * float(multiplier or 1.0)
    except (TypeError, ValueError):
        return None


def _fill_date(fill: OrderFillRecord) -> date | None:
    fill_time = fill.fill_time
    if fill_time is None:
        return None
    if fill_time.tzinfo is None:
        fill_time = fill_time.replace(tzinfo=timezone.utc)
    else:
        fill_time = fill_time.astimezone(timezone.utc)
    return fill_time.date()


async def compute_weekly_trade_log_metrics(
    repository: OrderRepository,
    target_date: date,
) -> dict[str, Any]:
    start_dt, end_dt = _week_bounds(target_date)
    fills = await repository.list_filled_pnl_fills(start_dt, end_dt)

    pnl_values: list[float] = []
    daily_totals: dict[date, float] = {}

    for fill in fills:
        pnl_value = _normalize_fill_pnl(fill)
        if pnl_value is None:
            continue
        pnl_values.append(pnl_value)
        fill_day = _fill_date(fill)
        if fill_day is not None:
            daily_totals[fill_day] = daily_totals.get(fill_day, 0.0) + pnl_value

    total_trades = len(fills)
    if total_trades == 0:
        return {
            "weekly_total_trades": 0,
            "weekly_pnl_result": 0.0,
            "weekly_max_win": None,
            "weekly_max_loss": None,
            "weekly_win_rate": None,
            "follows_daily_limit": None,
        }

    wins = [value for value in pnl_values if value > 0]
    losses = [value for value in pnl_values if value < 0]
    max_win = max(wins) if wins else None
    max_loss = min(losses) if losses else None
    win_rate = (len(wins) / total_trades) if total_trades else None
    follows_daily_limit = None
    if daily_totals:
        follows_daily_limit = all(total >= 0 for total in daily_totals.values())

    return {
        "weekly_total_trades": total_trades,
        "weekly_pnl_result": float(sum(pnl_values)),
        "weekly_max_win": max_win,
        "weekly_max_loss": max_loss,
        "weekly_win_rate": win_rate,
        "follows_daily_limit": follows_daily_limit,
    }
