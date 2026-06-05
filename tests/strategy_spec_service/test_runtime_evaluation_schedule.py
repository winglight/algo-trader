from __future__ import annotations

from datetime import UTC, datetime

from src.strategy_spec_service.runtime_evaluation_schemas import StrategySpecRuntimeEvaluationSettings
from src.strategy_spec_service.runtime_evaluation_service import (
    REPORT_TIMEZONE,
    StrategySpecRuntimeEvaluationService,
)


def _utc(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    return datetime.fromisoformat(text).astimezone(UTC)


def test_daily_schedule_uses_previous_new_york_trading_day_and_utc_boundaries() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-05T05:00:00Z"),
    )

    daily = [item for item in due if item[0] == "daily"]
    assert len(daily) == 1
    _, start, end, metadata = daily[0]
    assert start == _utc("2026-06-04T04:00:00Z")
    assert end == _utc("2026-06-05T04:00:00Z")
    assert metadata["timezone"] == REPORT_TIMEZONE
    assert metadata["localDate"] == "2026-06-04"


def test_daily_schedule_skips_weekend_reports() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    saturday_due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-07T05:00:00Z"),
    )

    assert [item for item in saturday_due if item[0] == "daily"] == []


def test_weekly_schedule_generates_previous_new_york_week_on_monday() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00", weeklyReportDay="MON")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-06-08T05:00:00Z"),
    )

    weekly = [item for item in due if item[0] == "weekly"]
    assert len(weekly) == 1
    _, start, end, metadata = weekly[0]
    assert start == _utc("2026-06-01T04:00:00Z")
    assert end == _utc("2026-06-08T04:00:00Z")
    assert metadata["localWeekStart"] == "2026-06-01"
    assert metadata["localWeekEnd"] == "2026-06-07"


def test_monthly_schedule_generates_previous_new_york_month_on_first_day() -> None:
    settings = StrategySpecRuntimeEvaluationSettings(dailyReportTime="01:00")

    due = StrategySpecRuntimeEvaluationService.resolve_due_scheduled_periods(
        settings,
        now=_utc("2026-07-01T05:00:00Z"),
    )

    monthly = [item for item in due if item[0] == "monthly"]
    assert len(monthly) == 1
    _, start, end, metadata = monthly[0]
    assert start == _utc("2026-06-01T04:00:00Z")
    assert end == _utc("2026-07-01T04:00:00Z")
    assert metadata["localMonth"] == "2026-06"
