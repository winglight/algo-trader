import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes import subscription as route_module
from src.market_data.service import MarketDataService, RealTimeDataUnavailableError
from ati_shared_sdk.common.market_data import api as sdk_module
from src.server import market_data as gateway_module


BAR = {
    "subscription_id": "SOXS|bar_1d",
    "symbol": "SOXS",
    "timestamp": "2026-10-15T04:00:00+00:00",
    "open": 46.0,
    "high": 47.0,
    "low": 45.0,
    "close": 46.54,
    "volume": 100,
}


def market_app(service):
    app = FastAPI()
    app.state.market_data_service = service
    app.include_router(route_module.router)
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("client_module", [gateway_module, sdk_module])
async def test_daily_chart_reuses_cached_bar_without_calling_broker(client_module):
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="SOXS", sec_type="STK", bar_timeframe="bar_1d", enable_bars=True
    )
    service._subscriptions[config.subscription_id] = SimpleNamespace(config=config)
    service._latest_bar[config.subscription_id] = dict(BAR)
    service._fetch_bar_snapshot = AsyncMock(
        side_effect=AssertionError("cache hit must not contact broker")
    )
    client = client_module.MarketDataServiceClient(
        "http://market", transport=httpx.ASGITransport(app=market_app(service))
    )
    try:
        result = await asyncio.wait_for(
            client.fetch_latest_bar("SOXS", timeframe="bar_1d"), 1
        )
        assert result.close == 46.54
        assert result.timestamp.isoformat() == BAR["timestamp"]
        service._fetch_bar_snapshot.assert_not_awaited()
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [False, True])
@pytest.mark.parametrize("client_module", [gateway_module, sdk_module])
async def test_gateway_forwards_both_refresh_values_to_legacy_service(
    force_refresh, client_module
):
    app = FastAPI()
    seen = []

    @app.get("/market/bar/latest")
    async def legacy_endpoint(force_refresh: bool = True):
        seen.append(force_refresh)
        return BAR

    client = client_module.MarketDataServiceClient(
        "http://market", transport=httpx.ASGITransport(app=app)
    )
    try:
        await client.fetch_latest_bar(
            "SOXS", timeframe="bar_1d", force_refresh=force_refresh
        )
        assert seen == [force_refresh]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_market_route_without_refresh_parameter_uses_cache():
    service = SimpleNamespace(get_latest_bar_by_symbol=AsyncMock(return_value=BAR))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=market_app(service)), base_url="http://market"
    ) as client:
        response = await client.get("/market/bar/latest?symbol=SOXS&timeframe=bar_1d")
    assert response.status_code == 200
    assert (
        service.get_latest_bar_by_symbol.await_args.kwargs["ensure_snapshot"] is False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("subscription_id", [None, "SOXS|bar_1d"])
async def test_slow_provider_or_subscription_fallback_is_cancelled_within_route_budget(
    monkeypatch, subscription_id
):
    monkeypatch.setattr(route_module, "_LATEST_BAR_READ_TIMEOUT_SECONDS", 0.02)
    cancelled = asyncio.Event()

    async def slow_snapshot(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    service = SimpleNamespace(
        get_latest_bar_by_symbol=slow_snapshot,
        get_latest_bar=AsyncMock(
            side_effect=RealTimeDataUnavailableError(
                "not registered", reason="subscription_missing"
            )
        ),
    )
    params = {"symbol": "SOXS", "timeframe": "bar_1d", "force_refresh": "true"}
    if subscription_id:
        params["subscription_id"] = subscription_id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=market_app(service)), base_url="http://market"
    ) as client:
        response = await asyncio.wait_for(
            client.get("/market/bar/latest", params=params), 1
        )
    assert response.status_code == 503
    assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_module", [gateway_module, sdk_module])
async def test_gateway_total_budget_cancels_nonresponsive_legacy_service(
    monkeypatch, client_module
):
    monkeypatch.setattr(client_module, "_LATEST_BAR_REQUEST_TIMEOUT_SECONDS", 0.02)
    app = FastAPI()
    cancelled = asyncio.Event()
    calls = []

    @app.get("/market/bar/latest")
    async def legacy_endpoint():
        calls.append(1)
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client_options = {"retry_attempts": 5} if client_module is gateway_module else {}
    client = client_module.MarketDataServiceClient(
        "http://market", transport=httpx.ASGITransport(app=app), **client_options
    )
    try:
        with pytest.raises(
            client_module.MarketDataServiceUnavailable,
            match="Latest bar request timed out",
        ):
            await asyncio.wait_for(
                client.fetch_latest_bar("SOXS", timeframe="bar_1d"), 1
            )
        assert cancelled.is_set()
        assert calls == [1]
    finally:
        await client.aclose()



@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("by_symbol", [True, False])
async def test_cold_latest_bar_cache_does_not_start_broker_history(active, by_symbol):
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="UUUU", sec_type="STK", bar_timeframe="bar_1d", enable_bars=True
    )
    if active:
        service._subscriptions[config.subscription_id] = SimpleNamespace(config=config)
    else:
        await service._store_passive_config(config)
    service._fetch_bar_snapshot = AsyncMock(side_effect=AssertionError("cache read must not query broker"))
    if by_symbol:
        result = await service.get_latest_bar_by_symbol("UUUU", timeframe="bar_1d", ensure_snapshot=False)
    else:
        result = await service.get_latest_bar(config.subscription_id, force_refresh=False)
    assert result is None
    service._fetch_bar_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_cold_route_returns_honest_404_then_recovers_when_stream_populates_cache():
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="UUUU", sec_type="STK", bar_timeframe="bar_1d", enable_bars=True)
    service._subscriptions[config.subscription_id] = SimpleNamespace(config=config)
    service._fetch_bar_snapshot = AsyncMock(side_effect=AssertionError("no implicit broker request"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=market_app(service)), base_url="http://market") as client:
        response = await client.get("/market/bar/latest?symbol=UUUU&timeframe=bar_1d")
        assert response.status_code == 404
        assert response.json() == {"detail": "No bar data available for symbol"}
        service._latest_bar[config.subscription_id] = {**BAR, "symbol": "UUUU"}
        recovered = await client.get("/market/bar/latest?symbol=UUUU&timeframe=bar_1d")
        assert recovered.status_code == 200
        assert recovered.json()["close"] == BAR["close"]
    service._fetch_bar_snapshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("by_symbol", [True, False])
async def test_explicit_refresh_still_requests_broker_on_cold_or_warm_cache(by_symbol):
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="UUUU", sec_type="STK", bar_timeframe="bar_1d", enable_bars=True)
    service._subscriptions[config.subscription_id] = SimpleNamespace(config=config)
    service._latest_bar[config.subscription_id] = {**BAR, "close": 1.0}
    fresh = {**BAR, "symbol": "UUUU", "close": 2.0}
    service._fetch_bar_snapshot = AsyncMock(return_value=fresh)
    result = await (service.get_latest_bar_by_symbol("UUUU", timeframe="bar_1d", ensure_snapshot=True)
                    if by_symbol else service.get_latest_bar(config.subscription_id, force_refresh=True))
    assert result == fresh
    service._fetch_bar_snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_subscription_keeps_explicit_missing_identity_error():
    service = MarketDataService(MarketDataServiceSettings())
    with pytest.raises(RealTimeDataUnavailableError) as error:
        await service.get_latest_bar("missing", force_refresh=False)
    assert error.value.reason == "subscription_missing"
