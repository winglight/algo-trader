"""Versioned US cash-equity RTH calendar using the same XNYS source as Cloud.

No live broker calendar or weekday/16:00 approximation is a fallback. Calendar
construction runs off the request/event-loop thread and performs no network I/O.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from importlib.metadata import version
from typing import Any

from .combination_jobs import input_digest


@dataclass(frozen=True)
class CashSession:
    session_date: date
    session_open: datetime | None
    session_close: datetime | None
    source_version: str
    calendar_hash: str

    @property
    def closed(self) -> bool:
        return self.session_open is None

    def payload(self) -> dict[str, Any]:
        return {"schemaVersion": "report-cash-calendar.v1", "schedule": "XNYS",
                "sessionProfile": "US_EQUITY_RTH", "timeZone": "America/New_York",
                "sessionDate": self.session_date.isoformat(), "closed": self.closed,
                "sessionOpen": self.session_open.isoformat() if self.session_open else None,
                "sessionClose": self.session_close.isoformat() if self.session_close else None,
                "source": "exchange_calendars", "sourceVersion": self.source_version,
                "calendarHash": self.calendar_hash}


@lru_cache(maxsize=8)
def _calendar(year: int):
    import exchange_calendars
    # Calendar bounds are session dates: Jan 1 / Dec 31 may lie outside a
    # requested year's first/last session. Buffer both ends for closed-day reads.
    return exchange_calendars.get_calendar("XNYS", start=f"{year-1}-12-01", end=f"{year+1}-01-31")


def _read_session(day: date) -> CashSession:
    calendar = _calendar(day.year)
    source_version = version("exchange_calendars")
    is_open = calendar.is_session(day.isoformat())
    opened = calendar.session_open(day.isoformat()).to_pydatetime().astimezone(timezone.utc) if is_open else None
    closed = calendar.session_close(day.isoformat()).to_pydatetime().astimezone(timezone.utc) if is_open else None
    evidence = {"schemaVersion": "report-cash-calendar.v1", "schedule": "XNYS",
                "sourceVersion": source_version, "sessionDate": day.isoformat(),
                "sessionOpen": opened.isoformat() if opened else None,
                "sessionClose": closed.isoformat() if closed else None}
    return CashSession(day, opened, closed, source_version, input_digest(evidence))


class CashEquityCalendar:
    async def session(self, day: date) -> CashSession:
        try:
            return await asyncio.to_thread(_read_session, day)
        except Exception as exc:
            raise ValueError("REPORT_CALENDAR_UNAVAILABLE") from exc
