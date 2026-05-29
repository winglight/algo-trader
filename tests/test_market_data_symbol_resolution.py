from __future__ import annotations

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import (
    MarketDataService,
    _PassiveSubscriptionRecord,
    _SubscriptionHandle,
)


@pytest.mark.asyncio
async def test_get_latest_ticker_by_symbol_ignores_bar_only_subscription() -> None:
    service = MarketDataService(MarketDataServiceSettings())

    ticker_config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_ticker=True,
        enable_latest_price=True,
        enable_dom=False,
        enable_bars=False,
    )
    bar_config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        exchange="CME",
        enable_ticker=False,
        enable_dom=False,
        enable_bars=True,
        bar_timeframe="bar_1h",
    )

    service._subscriptions[ticker_config.subscription_id] = _SubscriptionHandle(
        service=service,
        config=ticker_config,
        contract=None,
    )
    service._passive_configs[bar_config.subscription_id] = _PassiveSubscriptionRecord(
        config=bar_config
    )
    service._latest_ticker[ticker_config.subscription_id] = {
        "symbol": "MNQ",
        "subscription_id": ticker_config.subscription_id,
        "last": 123.45,
    }

    latest = await service.get_latest_ticker_by_symbol("MNQ", ensure_snapshot=False)

    assert latest is not None
    assert latest["subscription_id"] == "MNQ"
    assert latest["last"] == 123.45
