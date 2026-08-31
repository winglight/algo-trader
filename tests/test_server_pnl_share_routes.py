from datetime import date

from src.server.routes.pnl_shares import _monthly_equity, _previous_months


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


def test_share_months_use_broker_equity_without_order_pnl_fallback() -> None:
    months = _monthly_equity(
        {
            "items": [
                {
                    "trading_date_ny": "2026-08-28",
                    "opening_equity": "100000",
                    "latest_equity": "101000",
                    "adjusted_equity_change": "1000",
                },
                {
                    "trading_date_ny": "2026-08-31",
                    "opening_equity": "101000",
                    "latest_equity": "100500",
                    "adjusted_equity_change": "-500",
                },
            ]
        }
    )

    assert months[0]["overview"]["charts"]["equity"]["data"] == [
        101000.0,
        100500.0,
    ]
    assert months[0]["overview"]["month_summary"]["netPnl"] == 500.0
    assert months[0]["overview"]["month_summary"]["tradeCount"] == 0
