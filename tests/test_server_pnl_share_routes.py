from datetime import date

from src.server.routes.pnl_shares import _previous_months


def test_previous_months_crosses_year_boundary() -> None:
    assert _previous_months(date(2026, 1, 31)) == [
        date(2026, 1, 1),
        date(2025, 12, 1),
        date(2025, 11, 1),
    ]


def test_previous_months_only_returns_requested_calendar_months() -> None:
    assert _previous_months(date(2026, 8, 31), count=3) == [
        date(2026, 8, 1),
        date(2026, 7, 1),
        date(2026, 6, 1),
    ]
