from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src.server.routes import pnl_shares
from src.server.routes.pnl_shares import _cloud, _monthly_equity, _previous_months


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


@pytest.mark.asyncio
async def test_cloudflare_html_challenge_is_reported_as_gateway_error(monkeypatch) -> None:
    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, *args, **kwargs):
            return httpx.Response(
                403,
                headers={"content-type": "text/html", "server": "cloudflare"},
                text="<title>Just a moment...</title>",
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: FakeClient())
    monkeypatch.setattr(
        pnl_shares,
        "cloud_gateway_service_url_from_request",
        lambda request: "https://gateway.example",
    )
    monkeypatch.setattr(
        pnl_shares,
        "_cloud_headers",
        lambda request: {
            "Authorization": "Bearer redacted",
            "User-Agent": "ATI-Local-Trading/1.0",
        },
    )

    with pytest.raises(HTTPException) as captured:
        await _cloud(SimpleNamespace(), "GET", "/cloud/pnl-calendar/share")

    assert captured.value.status_code == 502
    assert captured.value.detail == "cloud_gateway_edge_challenge"
