"""Selected ETH price subscriptions must run before RTH and retain real clocks."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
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
