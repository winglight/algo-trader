from __future__ import annotations

from datetime import datetime, timezone

from src.strategy.schedule import StrategySchedule, TimeWindow


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def test_next_active_at_for_cme_weekend_open() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    next_open = schedule.next_active_at(_utc(2026, 1, 4, 22, 59), symbol="MNQ")
    assert next_open is not None
    assert next_open.astimezone(timezone.utc).isoformat().startswith("2026-01-04T23:00:00")


def test_next_active_at_for_us_equity_premarket() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 09:00 America/New_York -> next open should be 09:30
    next_open = schedule.next_active_at(_utc(2026, 2, 17, 14, 0), symbol="AAPL")
    assert next_open is not None
    assert next_open.astimezone(timezone.utc).isoformat().startswith("2026-02-17T14:30:00")


def test_next_active_at_respects_custom_windows() -> None:
    schedule = StrategySchedule(
        skip_weekends=True,
        timezone="America/New_York",
        windows=[TimeWindow("10:00:00", "11:00:00")],
    )
    # 09:00 America/New_York on a trading day -> next active should be 10:00.
    next_open = schedule.next_active_at(_utc(2026, 2, 17, 14, 0), symbol="MSFT")
    assert next_open is not None
    assert next_open.astimezone(timezone.utc).isoformat().startswith("2026-02-17T15:00:00")
