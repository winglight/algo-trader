from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src.server.routes import pnl_shares
from src.server.routes.pnl_shares import _cloud, _monthly_pnl, _previous_months, share_source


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


def test_share_months_use_pnl_calendar_days_and_skip_empty_months() -> None:
    months = _monthly_pnl(
        {
            "days": [
                {
                    "date": "2026-08-25",
                    "netPnl": 471.40,
                    "tradeCount": 2,
                },
                {
                    "date": "2026-08-24",
                    "netPnl": -501.04,
                    "tradeCount": 1,
                },
                {"date": "2026-06-30", "netPnl": 99.0, "tradeCount": 1},
            ]
        },
        [date(2026, 9, 1), date(2026, 8, 1), date(2026, 7, 1)],
    )

    assert [item["month"] for item in months] == ["2026-08"]
    assert months[0]["overview"]["days"] == [
        {"date": "2026-08-24", "netPnl": -501.04, "tradeCount": 1},
        {"date": "2026-08-25", "netPnl": 471.40, "tradeCount": 2},
    ]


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


@pytest.mark.asyncio
async def test_share_source_freezes_pnl_stats_for_latest_three_calendar_months(monkeypatch) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 1, 12, 0, tzinfo=tz)

    class FakeOrders:
        params = None

        async def get_pnl_calendar_overview(self, params):
            self.params = params
            return {
                "stats": {"netPnl": 321.0, "totalTrades": 12},
                "days": [
                    {"date": "2026-08-31", "netPnl": 321.0, "tradeCount": 12}
                ],
            }

    fake_orders = FakeOrders()

    async def fake_cloud(*args, **kwargs):
        return SimpleNamespace(json=lambda: {"share": None})

    async def fake_equity(*args, **kwargs):
        return {
            "data_cutoff": "2026-09-01T12:00:00Z",
            "items": [
                {
                    "trading_date_ny": "2026-08-31",
                    "opening_equity": 100000,
                    "latest_equity": 100321,
                    "adjusted_equity_change": 321,
                }
            ],
        }

    monkeypatch.setattr(pnl_shares, "datetime", FixedDateTime)
    monkeypatch.setattr(pnl_shares, "require_runtime_entitlement", lambda *args, **kwargs: None)
    monkeypatch.setattr(pnl_shares, "_cloud", fake_cloud)
    monkeypatch.setattr(pnl_shares, "_account_equity", fake_equity)
    monkeypatch.setattr(pnl_shares, "_get_orders_client", lambda request: fake_orders)

    result = await share_source(
        SimpleNamespace(),
        broker_account_id="broker-account",
        user=SimpleNamespace(),
    )

    assert fake_orders.params == {
        "start": "2026-07-01",
        "end": "2026-09-01",
        "month_anchor": "2026-09-01",
    }
    assert result["period"] == {"start": "2026-07-01", "end": "2026-09-01"}
    assert result["periodOverview"]["stats"]["netPnl"] == 321.0
    assert result["months"] == [
        {
            "month": "2026-08",
            "overview": {
                "days": [
                    {"date": "2026-08-31", "netPnl": 321.0, "tradeCount": 12}
                ]
            },
        }
    ]
