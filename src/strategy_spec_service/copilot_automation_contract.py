"""Persisted Copilot task configuration and exchange-aligned scheduling."""
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_MAX_INITIAL_STOP_POINTS = 100
INITIAL_STOP_TOO_WIDE = "COPILOT_AUTOMATION_INITIAL_STOP_TOO_WIDE"

TASKS = """CREATE TABLE IF NOT EXISTS copilot_trading_tasks (
    id CHAR(32) PRIMARY KEY, owner CHAR(64) NOT NULL, principal VARCHAR(255) NOT NULL,
    revision BIGINT NOT NULL, enabled BOOLEAN NOT NULL, config_json LONGTEXT NOT NULL,
    binding_json LONGTEXT NOT NULL, runtime_json LONGTEXT NOT NULL, deleted_at DOUBLE NULL,
    INDEX copilot_task_owner(owner), INDEX copilot_task_enabled(enabled)
)"""


class TaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    symbol: str = Field(pattern=r"^[A-Z0-9.-]{1,24}$")
    timeframe: Literal["1m", "5m", "15m", "30m", "1h"]
    session: Literal["RTH", "ETH"]
    timezone: str = Field(max_length=100)
    start: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    interval: int = Field(ge=1, le=240)
    cooldownMinutes: int = Field(default=5, ge=1, le=240, strict=True)
    mode: Literal["scheduled", "event", "hybrid"]
    prompt: str = Field(min_length=1, max_length=6000)
    autoExecute: bool = False
    trailStop: bool = True
    maxInitialStopPoints: float = Field(default=DEFAULT_MAX_INITIAL_STOP_POINTS, gt=0, allow_inf_nan=False, strict=True)
    quantity: int = Field(default=1, ge=1, le=100)

    @model_validator(mode="after")
    def check_window(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Unknown market timezone") from exc
        if (self.start is None) != (self.end is None) or self.start is not None and self.start == self.end:
            raise ValueError("Provide distinct start and end times, or leave both blank")
        if self.autoExecute and self.timeframe != "5m":
            raise ValueError("Automatic execution currently requires 5m")
        return self


def initial_stop_exceeds_limit(entry, stop, limit):
    return abs(Decimal(str(entry)) - Decimal(str(stop))) > Decimal(str(limit))


class TaskWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    requestId: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    enabled: bool = False
    config: TaskConfig


class TaskToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    enabled: bool


class TradingWindow(NamedTuple):
    start: datetime
    end: datetime
    anchor: datetime


def windows(config, sessions):
    """Intersect the chosen window with actual broker matching intervals."""
    zone = ZoneInfo(config.timezone)
    for session in sessions.sessions:
        matching = session.matching_intervals or [(session.opened, session.closed)]
        if config.start is None:
            for opened, closed in matching:
                yield TradingWindow(opened, closed, session.opened)
            continue
        start, end = time.fromisoformat(config.start), time.fromisoformat(config.end)
        first = session.opened.astimezone(zone).date() - timedelta(days=1)
        last = session.closed.astimezone(zone).date()
        for day_offset in range((last - first).days + 1):
            day = first + timedelta(days=day_offset)
            left = datetime.combine(day, start, zone).astimezone(UTC)
            right = datetime.combine(day + timedelta(days=end < start), end, zone).astimezone(UTC)
            for opened, closed in matching:
                a, b = max(left, opened), min(right, closed)
                if a < b:
                    yield TradingWindow(a, b, left)


REVIEW_GRID = timedelta(minutes=5)
# The scheduler checks once a second. Allow a short dispatch window without replaying missed slots.
REVIEW_GRACE = timedelta(seconds=3)


def review_interval(config):
    return REVIEW_GRID * ((config.interval + 4) // 5)


def first_review(config, window):
    local = window.anchor.astimezone(ZoneInfo(config.timezone))
    first = local.replace(minute=local.minute - local.minute % 5, second=5, microsecond=0).astimezone(UTC)
    if first < window.anchor:
        first += REVIEW_GRID
    interval = review_interval(config)
    # Broker openings and matching breaks restrict eligible slots without resetting the cadence.
    first += max(0, -((first - window.start) // interval)) * interval
    return first if first < window.end else None


def schedule(config, window, now, runtime):
    if now >= window.end:
        return None, None, None
    last = runtime.get("lastStart", 0)
    initialized = last >= window.start.timestamp()
    if config.mode != "scheduled" and initialized and now >= window.start:
        watches = runtime.get("watches", [])
        if any(watch["until"] <= now.timestamp() for watch in watches):
            return "watch_expired", None, None
        if config.mode == "event" and watches:
            return None, None, None
    first = first_review(config, window)
    if first is None or now < first:
        return None, None, first
    interval = review_interval(config)
    slot = first + ((now - first) // interval) * interval
    upcoming = slot + interval
    next_at = upcoming if upcoming < window.end else None
    if now - slot >= REVIEW_GRACE or last >= slot.timestamp():
        return None, None, next_at
    cause = "scheduled" if config.mode == "scheduled" else "review" if initialized else "session_open"
    return cause, slot, next_at
