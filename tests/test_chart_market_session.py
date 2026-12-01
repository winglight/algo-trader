from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.market_data import chart_session
from src.market_data.daily_sessions import native_daily_session
from src.market_data.routes import include_routes
from src.server.market_data import MarketDataServiceClient
from src.server.routes import market as gateway_routes


def test_stock_daily_history_uses_shared_overnight_rule_from_first_trade_date():
    extended = native_daily_session("QQQ", "1d", sec_type="STK", exchange="SMART", currency="USD", use_rth=False)
    regular = native_daily_session("QQQ", "1d", sec_type="STK", exchange="SMART", currency="USD", use_rth=True)
    legacy_label = datetime.fromisoformat("2026-12-04T05:00:00Z")
    night_label = datetime.fromisoformat("2026-12-07T05:00:00Z")
    assert extended(legacy_label) == (datetime.fromisoformat("2026-12-04T09:00:00Z"), datetime.fromisoformat("2026-12-05T01:00:00Z"))
    assert extended(night_label) == (datetime.fromisoformat("2026-12-07T02:00:00Z"), datetime.fromisoformat("2026-12-08T01:00:00Z"))
    assert regular(night_label) == (datetime.fromisoformat("2026-12-07T14:30:00Z"), datetime.fromisoformat("2026-12-07T21:00:00Z"))


@pytest.mark.parametrize("native, expected_at, expected_open", [
    (True, "2026-11-27T18:15:00+00:00", False),
    (False, "2026-11-27T22:00:00+00:00", False),
])
def test_chart_ticker_returns_session_and_open_price(
    monkeypatch, native, expected_at, expected_open,
):
    now = datetime(2026, 11, 27, 17, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(chart_session, "datetime", Clock)
    reader = AsyncMock(return_value=[{
        "symbol": "MNQ",
        "sessionOpen": "2026-11-26T23:00:00+00:00",
        "sessionClose": "2026-11-27T18:15:00+00:00",
    }])
    quote = {
        "symbol": "MNQ", "subscription_id": "MNQ", "exchange": "CME", "sec_type": "FUT",
        "contract_id": 42, "open": 26599.25, "last": 26433.25,
    }
    service = SimpleNamespace(
        get_latest_ticker_by_symbol=AsyncMock(return_value=quote),
        _ensure_ib_client=AsyncMock(return_value=SimpleNamespace(request_session_calendar=reader) if native else None),
    )
    upstream = FastAPI()
    include_routes(upstream)
    upstream.state.market_data_service = service
    gateway = FastAPI()
    gateway.include_router(gateway_routes.router)
    gateway.state.auth_optional = True
    gateway.state.market_data_client = MarketDataServiceClient(
        "http://market-data", transport=httpx.ASGITransport(app=upstream), retry_attempts=0,
    )
    monkeypatch.setattr(gateway_routes, "require_service_license", lambda *args, **kwargs: None)

    with TestClient(gateway) as client:
        ordinary = client.get("/market/ticker/latest?symbol=MNQ")
        assert ordinary.status_code == 200
        assert "market_session" not in ordinary.json()
        service._ensure_ib_client.assert_not_awaited()
        response = client.get("/market/ticker/latest?symbol=MNQ&include_session=true")

    assert response.status_code == 200
    assert response.json()["open"] == 26599.25
    market = response.json()["market_session"]
    assert market["is_open"] is True
    assert market["transitions"][0] == {"at": expected_at, "is_open": expected_open}
    if native:
        assert reader.await_args.kwargs["session"] == "ETH"
