"""Timezone utilities shared across the news service."""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

NEWS_STORAGE_TIMEZONE = UTC
NEWS_SCHEDULER_TIMEZONE = ZoneInfo("America/New_York")
NEWS_DISPLAY_TIMEZONE = ZoneInfo("Asia/Shanghai")
NEWS_PUBLISHED_AT_FALLBACK_TIMEZONE = NEWS_SCHEDULER_TIMEZONE


def ensure_timezone(value: datetime, *, assume_tz: tzinfo = NEWS_STORAGE_TIMEZONE) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=assume_tz)
    return value


def to_utc(value: datetime, *, assume_tz: tzinfo = NEWS_STORAGE_TIMEZONE) -> datetime:
    return ensure_timezone(value, assume_tz=assume_tz).astimezone(NEWS_STORAGE_TIMEZONE)


def parse_timestamp(
    value: object,
    *,
    assume_tz: tzinfo = NEWS_STORAGE_TIMEZONE,
) -> datetime | None:
    if isinstance(value, datetime):
        return to_utc(value, assume_tz=assume_tz)
    token = str(value or "").strip()
    if not token:
        return None
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_utc(parsed, assume_tz=assume_tz)


def utc_now() -> datetime:
    return datetime.now(NEWS_STORAGE_TIMEZONE)


__all__ = [
    "NEWS_DISPLAY_TIMEZONE",
    "NEWS_PUBLISHED_AT_FALLBACK_TIMEZONE",
    "NEWS_SCHEDULER_TIMEZONE",
    "NEWS_STORAGE_TIMEZONE",
    "ensure_timezone",
    "parse_timestamp",
    "to_utc",
    "utc_now",
]
