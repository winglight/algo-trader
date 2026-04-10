from __future__ import annotations

from datetime import UTC, datetime

from src.news_service.news_config import (
    build_sources_from_business_config,
    is_scheduler_weekend,
    is_within_scheduler_window,
    is_within_utc_schedule_window,
    NewsBusinessConfig,
    NewsSourceDefinition,
    NewsSubscriptionConfig,
    next_non_weekend_cron_time,
    next_non_weekend_schedule_time,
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


def test_normalize_cron_supports_two_hour_interval() -> None:
    assert normalize_cron(None, interval_minutes=120) == "0 */2 * * 1-5"


def test_next_non_weekend_cron_time_skips_weekends() -> None:
    saturday = datetime(2026, 3, 14, 12, 0, tzinfo=UTC)
    next_run = next_non_weekend_cron_time("*/30 * * * *", saturday)
    assert next_run.weekday() in {0, 1}
    assert not is_scheduler_weekend(next_run)


def test_next_non_weekend_schedule_time_uses_interval_minutes_for_default_schedule() -> None:
    moment = datetime(2026, 3, 16, 13, 5, tzinfo=UTC)
    next_run = next_non_weekend_schedule_time(
        after=moment,
        interval_minutes=120,
        cron=normalize_cron(None, interval_minutes=120),
    )

    assert next_run == datetime(2026, 3, 16, 14, 0, tzinfo=UTC)


def test_is_within_utc_schedule_window_supports_day_window() -> None:
    inside = datetime(2026, 3, 16, 17, 0, tzinfo=UTC)
    outside = datetime(2026, 3, 16, 12, 0, tzinfo=UTC)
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


def test_is_within_scheduler_window_interprets_schedule_clock_in_new_york() -> None:
    inside = datetime(2026, 3, 16, 13, 0, tzinfo=UTC)  # 09:00 America/New_York
    outside = datetime(2026, 3, 17, 0, 0, tzinfo=UTC)  # 20:00 America/New_York

    assert is_within_scheduler_window(
        inside,
        start_time_local="09:00",
        end_time_local="19:00",
    )
    assert not is_within_scheduler_window(
        outside,
        start_time_local="09:00",
        end_time_local="19:00",
    )


def test_url_template_source_defaults_to_fast_refresh_params() -> None:
    config = NewsBusinessConfig(
        subscriptions=[
            NewsSubscriptionConfig(symbol="NQ", enabled=True, intervalMinutes=30),
        ],
        sources=[
            NewsSourceDefinition(
                sourceId="google-news",
                name="Google News",
                type="url_template",
                enabled=True,
                limitPerSymbol=20,
                urlTemplate="https://news.google.com/rss/search?q={{query}}&hl=en-US&gl=US&ceid=US:en",
            )
        ],
    )
    sources = build_sources_from_business_config(config)
    assert len(sources) == 1
    params = sources[0].params
    assert params["enable_browser_fallback"] is False
    assert params["enable_rendered_detail_fallback"] is False
    assert params["rss_detail_enrichment_limit"] == 5
    assert params["refresh_timeout_seconds"] == 180
