"""Persisted Copilot task configuration and exchange-aligned scheduling."""
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    mode: Literal["scheduled", "event", "hybrid"]
    prompt: str = Field(min_length=1, max_length=6000)
    autoExecute: bool = False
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


def windows(config, sessions):
    """Intersect the chosen window with actual broker matching intervals."""
    zone = ZoneInfo(config.timezone)
    for session in sessions.sessions:
        matching = session.matching_intervals or [(session.opened, session.closed)]
        if config.start is None:
            yield from matching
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
                    yield a, b


def schedule(config, start, end, now, runtime):
    if not start <= now < end:
        return None, start if now < start else None
    interval = timedelta(minutes=config.interval)
    last = runtime.get("lastStart", 0)
    initialized = last >= start.timestamp()
    if config.mode == "scheduled":
        slot = start + ((now - start) // interval) * interval
        upcoming = slot + interval
        return ("scheduled" if last < slot.timestamp() else None,
                upcoming if upcoming < end else None)
    if not initialized:
        return "session_open", None
    watches = runtime.get("watches", [])
    if watches and any(watch["until"] <= now.timestamp() for watch in watches):
        return "watch_expired", None
    next_review = datetime.fromtimestamp(last, UTC) + interval
    if config.mode == "hybrid" or not watches:
        return ("review" if now >= next_review else None, next_review if next_review < end else None)
    return None, None
