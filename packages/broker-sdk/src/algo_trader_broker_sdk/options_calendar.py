"""Scoped calendar facts. Broker limits and ATI policy buffers stay separate."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo
import re

from .options import OptionDTO, OptionScope, BrokerOptionBinding, check, timestamp
from .errors import BrokerContractError


def calendar_date(value):
    check(type(value) is str and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)), "Expected a market date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise BrokerContractError("Invalid market date") from exc


@dataclass(frozen=True, slots=True)
class OptionCalendarQuery(OptionScope):
    bindings: tuple[BrokerOptionBinding, ...]
    trade_date: str

    def __post_init__(self):
        OptionScope.__post_init__(self)
        calendar_date(self.trade_date)
        check(1 <= len(self.bindings) <= 100 and len({b.canonical_id for b in self.bindings}) == len(self.bindings), "Calendar needs distinct bound contracts")
        check(all(b.account_scope == self.account and b.environment == self.environment for b in self.bindings), "Calendar binding scope differs")


@dataclass(frozen=True, slots=True)
class OptionCalendarSource(OptionDTO):
    source_url: str
    checked_at: str
    valid_from: str
    valid_until: str
    rule_revision: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(self.source_url.startswith("https://") and bool(self.rule_revision.strip()), "Calendar evidence needs a source and revision")
        checked, start, end = map(timestamp, (self.checked_at, self.valid_from, self.valid_until))
        check(start <= checked < end, "Invalid calendar evidence validity")


@dataclass(frozen=True, slots=True)
class OptionEarlySession(OptionDTO):
    open_at: str
    close_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(timestamp(self.open_at) < timestamp(self.close_at), "Invalid early option session interval")


def intersect_early_option_sessions(sessions: Iterable[OptionEarlySession | None]) -> tuple[datetime, datetime] | None:
    windows = tuple(sessions)
    if not windows or any(window is None for window in windows):
        return None
    opens = max(timestamp(window.open_at) for window in windows)
    closes = min(timestamp(window.close_at) for window in windows)
    return (opens, closes) if opens < closes else None


@dataclass(frozen=True, slots=True)
class OptionTradingSession(OptionDTO):
    canonical_id: str
    trade_date: str
    is_trading_day: bool
    session_open_at: str | None
    session_close_at: str | None
    broker_entry_cutoff_at: str | None
    broker_close_cutoff_at: str | None
    exercise_cutoff_at: str | None
    reason_codes: tuple[str, ...]
    early_session: OptionEarlySession | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.canonical_id)), "Invalid calendar contract")
        calendar_date(self.trade_date)
        times = (self.session_open_at, self.session_close_at, self.broker_entry_cutoff_at,
                 self.broker_close_cutoff_at, self.exercise_cutoff_at)
        for value in times:
            if value is not None: timestamp(value)
        if not self.is_trading_day:
            check(all(value is None for value in times), "Closed market cannot supply trading times")
        elif self.session_open_at is not None and self.session_close_at is not None:
            check(timestamp(self.session_open_at) < timestamp(self.session_close_at), "Invalid session interval")
            check(all(timestamp(self.session_open_at) <= timestamp(value) <= timestamp(self.session_close_at)
                      for value in times[2:4] if value is not None), "Broker trading cutoff lies outside session")
            if self.exercise_cutoff_at is not None:
                exercise = timestamp(self.exercise_cutoff_at)
                check(timestamp(self.session_open_at) <= exercise and exercise.astimezone(ZoneInfo("America/New_York")).date().isoformat() == self.trade_date,
                      "Exercise cutoff must belong to the same market day")
        if not self.reason_codes:
            check(self.is_trading_day and all(value is not None for value in times[:4]), "Usable calendar requires all entry/close facts")
        if self.early_session is not None:
            early_open, early_close = map(timestamp, (self.early_session.open_at, self.early_session.close_at))
            check(self.is_trading_day and self.session_open_at is not None
                  and early_close <= timestamp(self.session_open_at)
                  and early_open.astimezone(ZoneInfo("America/New_York")).date().isoformat() == self.trade_date,
                  "Early option session must precede the regular session on the same market day")


@dataclass(frozen=True, slots=True)
class OptionCalendar(OptionDTO):
    scope: OptionScope
    trade_date: str
    timezone: str
    observed_at: str
    expires_at: str
    revision: str
    sources: tuple[OptionCalendarSource, ...]
    sessions: tuple[OptionTradingSession, ...]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        calendar_date(self.trade_date)
        check(self.timezone == "America/New_York", "Unsupported P0 calendar zone")
        check(timestamp(self.observed_at) < timestamp(self.expires_at) and bool(self.revision), "Invalid calendar observation")
        check(bool(self.sources) and 1 <= len(self.sessions) <= 100, "Calendar evidence is required")
        check(len({s.canonical_id for s in self.sessions}) == len(self.sessions) and all(s.trade_date == self.trade_date for s in self.sessions), "Calendar rows differ or repeat")
