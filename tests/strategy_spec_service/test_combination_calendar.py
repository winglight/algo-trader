from datetime import date

import pytest

from src.strategy_spec_service.combination_calendar import CashEquityCalendar


@pytest.mark.asyncio
async def test_cash_calendar_holiday_half_day_and_dst_are_versioned():
    calendar = CashEquityCalendar()
    holiday = await calendar.session(date(2026, 12, 25))
    assert holiday.closed
    half = await calendar.session(date(2026, 11, 27))
    assert half.session_open.isoformat() == "2026-11-27T14:30:00+00:00"
    assert half.session_close.isoformat() == "2026-11-27T18:00:00+00:00"
    dst_before = await calendar.session(date(2026, 3, 6))
    dst_after = await calendar.session(date(2026, 3, 9))
    assert dst_before.session_open.hour == 14
    assert dst_after.session_open.hour == 13
    assert half.source_version
    assert len(half.calendar_hash) == 64
    assert (await calendar.session(date(2026, 11, 27))).calendar_hash == half.calendar_hash
    assert half.payload()["sessionProfile"] == "US_EQUITY_RTH"


@pytest.mark.asyncio
async def test_calendar_closed_days_at_year_edges_are_inside_frozen_bounds():
    calendar = CashEquityCalendar()
    for value in (date(2026, 1, 1), date(2023, 12, 31), date(2027, 1, 1)):
        session = await calendar.session(value)
        assert session.closed and session.session_date == value
        assert len(session.calendar_hash) == 64
    assert not (await calendar.session(date(2025, 12, 31))).closed
    assert not (await calendar.session(date(2026, 1, 2))).closed
