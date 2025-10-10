from __future__ import annotations

from datetime import datetime, time

import pytest

from src.strategy import StrategyRuntimeConfig, StrategySchedule, TimeWindow


def test_default_schedule_is_full_day_and_skips_weekends():
    config = StrategyRuntimeConfig(name="demo")

    weekday_morning = datetime(2024, 4, 15, 9, 0, 0)
    weekend_morning = datetime(2024, 4, 13, 9, 0, 0)

    assert config.is_available(weekday_morning) is True
    assert config.is_available(weekend_morning) is False


def test_custom_windows_respected():
    schedule = StrategySchedule(
        windows=[(time(9, 0), time(11, 0)), TimeWindow(time(13, 0), time(15, 30))],
        skip_weekends=False,
    )
    config = StrategyRuntimeConfig(name="demo", schedule=schedule)

    inside_first = datetime(2024, 4, 15, 9, 30)
    between_windows = datetime(2024, 4, 15, 11, 30)
    inside_second = datetime(2024, 4, 15, 14, 15)

    assert config.is_available(inside_first) is True
    assert config.is_available(between_windows) is False
    assert config.is_available(inside_second) is True


def test_reject_invalid_time_window():
    with pytest.raises(ValueError):
        TimeWindow(time(10, 0), time(9, 0))

    schedule = StrategySchedule()
    with pytest.raises(TypeError):
        schedule.add_window((time(8, 0),))  # type: ignore[arg-type]


def test_update_schedule_overwrites_windows_and_skip_weekends():
    config = StrategyRuntimeConfig(name="demo")

    config.update_schedule(
        windows=[(time(8, 30), time(12, 0))],
        skip_weekends=False,
    )

    weekday = datetime(2024, 4, 15, 9, 30)
    weekend = datetime(2024, 4, 13, 9, 30)
    outside = datetime(2024, 4, 15, 12, 30)

    assert config.is_available(weekday) is True
    assert config.is_available(weekend) is True
    assert config.is_available(outside) is False


def test_describe_schedule_returns_serializable_entries():
    schedule = StrategySchedule(windows=[(time(9, 0), time(10, 0))])

    assert schedule.describe() == [{"start": "09:00:00", "end": "10:00:00"}]
