"""Selected ETH price subscriptions must run before RTH and retain real clocks."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from ati_shared_sdk.common.broker import RealTimePrice

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes.subscription import _get_service, router
from src.market_data.service import MarketDataService, _SubscriptionHandle


@pytest.mark.asyncio
@pytest.mark.parametrize("use_rth,latest,expected", [
    (False, True, True), (True, True, False), (None, True, False),
    (False, False, False),
])
async def test_price_stream_calendar_retains_selected_eth_policy(monkeypatch, use_rth, latest, expected):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 3, 10, 25, tzinfo=timezone.utc)
    monkeypatch.setattr("src.market_data.service.datetime", Clock)
    service = MarketDataService(MarketDataServiceSettings(default_bar_use_rth=True))
    config = MarketDataSubscription(symbol="QQQ", sec_type="STK", bar_use_rth=use_rth,
        enable_latest_price=latest, enable_ticker=not latest, enable_bars=False, enable_dom=False)
    handle = _SubscriptionHandle(service, config, object())
    calendar = service._live_market_data_paused
    observed = asyncio.Event()
    def probe(**kwargs):
        result = calendar(**kwargs)
        observed.set()
        assert result[0] is (not expected)
        return result
    service._live_market_data_paused = probe
    service._publish_closed_market_price_snapshot = AsyncMock()
    service._ensure_ib_client = AsyncMock(return_value=None)
    task = asyncio.create_task(handle._run_price_stream())
    try:
        await asyncio.wait_for(observed.wait(), 1)
        await asyncio.sleep(0)
        assert service._ensure_ib_client.await_count == int(expected)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_eth_ticker_snapshot_reaches_native_broker_before_rth(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 3, 10, 25, tzinfo=timezone.utc)
    monkeypatch.setattr("src.market_data.service.datetime", Clock)
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(symbol="QQQ", sec_type="STK", bar_use_rth=False,
        enable_latest_price=True, enable_ticker=False, enable_bars=False, enable_dom=False)
    service._resolve_contract = AsyncMock(side_effect=RuntimeError("native broker boundary reached"))
    service._subscriptions[config.subscription_id] = _SubscriptionHandle(service, config, None)
    with pytest.raises(RuntimeError, match="native broker boundary reached"):
        await service.get_latest_ticker_by_symbol("QQQ")
    service._resolve_contract.assert_awaited_once()
    snapshot = service._resolve_contract.await_args.args[0]
    assert snapshot.bar_use_rth is False and snapshot.ticker_snapshot is True
    assert config.ticker_snapshot is False


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,history_times_out", [("QQQ", True), ("SPY", False)])
async def test_symbol_price_without_subscription_uses_premarket_quote(
    monkeypatch, symbol, history_times_out,
):
    now = datetime(2026, 12, 4, 10, 25, tzinfo=timezone.utc)
    quote_at = now.replace(minute=24, second=59)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    async def history(contract, **kwargs):
        assert kwargs["use_rth"] is False
        if history_times_out:
            await asyncio.Event().wait()
        return []

    async def quote(contract, *, snapshot):
        assert snapshot is True
        yield RealTimePrice(symbol, 100.0, 102.0, 101.0, None, 98.0, quote_at)

    monkeypatch.setattr("src.market_data.service.datetime", Clock)
    monkeypatch.setattr("src.market_data.service._LATEST_PRICE_HISTORY_TIMEOUT_SECONDS", 0.02)
    service = MarketDataService(MarketDataServiceSettings(default_bar_use_rth=True))
    broker = SimpleNamespace(
        get_historical_data=AsyncMock(side_effect=history),
        stream_real_time_price=AsyncMock(side_effect=quote),
    )
    service._prepare_adapter_qualified_contract = AsyncMock()
    service._resolve_contract = AsyncMock(return_value=object())
    service._ensure_ib_client = AsyncMock(return_value=broker)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest", params={"symbol": symbol})

    assert response.status_code == 200
    assert response.json()["price"] == 101.0
    assert response.json()["timestamp"] == quote_at.isoformat()
    broker.get_historical_data.assert_awaited_once()
    broker.stream_real_time_price.assert_awaited_once()
