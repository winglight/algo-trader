from __future__ import annotations

from datetime import datetime, timezone

from src.strategy.schedule import StrategySchedule


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def test_cme_index_futures_sunday_open_window() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # Sunday 17:59 America/New_York -> still closed
    assert schedule.is_market_open(_utc(2026, 1, 4, 22, 59), symbol="MNQ") is False
    # Sunday 18:01 America/New_York -> opened
    assert schedule.is_market_open(_utc(2026, 1, 4, 23, 1), symbol="MNQ") is True


def test_cme_index_futures_daily_maintenance_halt() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # Monday 17:30 America/New_York -> maintenance halt
    assert schedule.is_market_open(_utc(2026, 1, 5, 22, 30), symbol="MES") is False


def test_cme_presidents_day_day_session_remains_available() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 2026-02-16 is Presidents' Day in New York; CME index futures still have
    # partial/adjusted sessions, so core runtime gate should not force-close.
    assert schedule.is_market_open(_utc(2026, 2, 16, 15, 0), symbol="M2K") is True


def test_m2k_sunday_evening_is_recognized_as_cme_session() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # Sunday 18:30 America/New_York -> should be open for CME index futures.
    assert schedule.is_market_open(_utc(2026, 1, 4, 23, 30), symbol="M2K") is True


def test_nasdaq_regular_session_open() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 10:00 America/New_York
    assert schedule.is_market_open(_utc(2026, 2, 17, 15, 0), symbol="NVDA") is True


def test_nasdaq_premarket_is_closed_for_schedule_gate() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 09:00 America/New_York
    assert schedule.is_market_open(_utc(2026, 2, 17, 14, 0), symbol="AAPL") is False


def test_nasdaq_holiday_closure_observed() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 2026-07-03 is observed Independence Day closure.
    assert schedule.is_market_open(_utc(2026, 7, 3, 15, 0), symbol="MSFT") is False


def test_nasdaq_dst_mapping_in_summer() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # 13:45 UTC in July -> 09:45 America/New_York (EDT), should be open.
    assert schedule.is_market_open(_utc(2026, 7, 14, 13, 45), symbol="TSLA") is True


def test_non_index_future_can_use_exchange_and_sec_type_hints() -> None:
    schedule = StrategySchedule(skip_weekends=True, timezone="UTC")
    # Sunday 18:30 America/New_York equivalent -> open for CME futures.
    assert (
        schedule.is_market_open(
            _utc(2026, 1, 4, 23, 30),
            symbol="CL",
            exchange="CME",
            sec_type="FUT",
        )
        is True
    )
