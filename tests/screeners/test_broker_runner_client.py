from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.market_data.api import MarketDataRangeResponse
from src.screeners.broker_runner_client import ScreenersBrokerRunnerClient


@pytest.mark.asyncio
async def test_screener_history_uses_shared_market_data_cache_path() -> None:
    broker = AsyncMock()
    market_data = AsyncMock()
    market_data.fetch_historical.return_value = MarketDataRangeResponse.model_validate(
        {
            "symbol": "AAPL",
            "timeframe": "bar_5m",
            "count": 1,
            "items": [
                {
                    "timestamp": "2026-08-26T10:00:00+00:00",
                    "open": 10,
                    "high": 11,
                    "low": 9,
                    "close": 10.5,
                    "volume": 100,
                }
            ],
        }
    )
    client = ScreenersBrokerRunnerClient(
        broker,
        market_data_client=market_data,
    )
    end = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)

    bars = await client.historical_bars(
        {"symbol": "AAPL"},
        end_datetime=end,
        duration="35 D",
        bar_size="5 mins",
    )

    assert len(bars) == 1
    assert bars[0].close == 10.5
    call = market_data.fetch_historical.await_args.kwargs
    assert call["symbol"] == "AAPL"
    assert call["timeframe"] == "bar_5m"
    assert (call["end"] - call["start"]).days == 35
    broker.get_historical_data.assert_not_awaited()
