from __future__ import annotations

from datetime import UTC, datetime

from src.news_service.news_config import (
    is_within_utc_schedule_window,
    NewsBusinessConfig,
    NewsSubscriptionConfig,
    next_non_weekend_cron_time,
    normalize_cron,
    _sanitize_business_config,
)


def test_sanitize_business_config_excludes_subscription_symbol_from_aliases() -> None:
    config = NewsBusinessConfig(
        subscriptions=[
            NewsSubscriptionConfig(
                symbol="MNQ",
                aliases=["NQ"],
                enabled=True,
                intervalMinutes=30,
            )
        ]
    )

    sanitized = _sanitize_business_config(config)

    assert len(sanitized.subscriptions) == 1
    assert sanitized.subscriptions[0].symbol == "MNQ"
    assert "NQ" in sanitized.subscriptions[0].aliases
    assert "MNQ" not in sanitized.subscriptions[0].aliases


def test_normalize_cron_defaults_to_weekdays_only() -> None:
    assert normalize_cron(None, interval_minutes=30) == "*/30 * * * 1-5"


def test_next_non_weekend_cron_time_skips_weekends() -> None:
    saturday = datetime(2026, 3, 14, 12, 0, tzinfo=UTC)
    next_run = next_non_weekend_cron_time("*/30 * * * *", saturday)
    assert next_run.weekday() == 0


def test_is_within_utc_schedule_window_supports_day_window() -> None:
    inside = datetime(2026, 3, 16, 14, 0, tzinfo=UTC)
    outside = datetime(2026, 3, 16, 2, 0, tzinfo=UTC)
    assert is_within_utc_schedule_window(inside, start_time_utc="13:00", end_time_utc="23:00")
    assert not is_within_utc_schedule_window(
        outside,
        start_time_utc="13:00",
        end_time_utc="23:00",
    )


def test_is_within_utc_schedule_window_supports_cross_day_window() -> None:
    inside = datetime(2026, 3, 16, 2, 0, tzinfo=UTC)
    outside = datetime(2026, 3, 16, 10, 0, tzinfo=UTC)
    assert is_within_utc_schedule_window(inside, start_time_utc="22:00", end_time_utc="06:00")
    assert not is_within_utc_schedule_window(
        outside,
        start_time_utc="22:00",
        end_time_utc="06:00",
    )
