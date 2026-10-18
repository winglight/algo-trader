from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.market_data.api import (
    MarketDataRangeResponse,
    MarketLatestTickerResponse,
)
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
    assert call["schedule_backfill"] is True
    broker.get_historical_data.assert_not_awaited()


@pytest.mark.asyncio
async def test_screener_quote_uses_shared_market_data_cache_path() -> None:
    broker = AsyncMock()
    market_data = AsyncMock()
    market_data.fetch_latest_ticker.return_value = MarketLatestTickerResponse(
        subscription_id="AAPL",
        symbol="AAPL",
        bid=10.0,
        ask=10.2,
        last=10.1,
        volume=1234,
    )
    client = ScreenersBrokerRunnerClient(broker, market_data_client=market_data)

    snapshot = await client.market_snapshot({"symbol": "aapl", "secType": "STK"})

    assert snapshot["last"] == 10.1
    assert snapshot["volume"] == 1234.0
    market_data.fetch_latest_ticker.assert_awaited_once_with("AAPL")
    broker.request_market_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_screener_quote_falls_back_when_shared_cache_has_no_market_values() -> None:
    broker = AsyncMock()
    broker.request_market_snapshot.return_value = {"last": 10.1, "volume": 1234}
    market_data = AsyncMock()
    market_data.fetch_latest_ticker.return_value = MarketLatestTickerResponse(
        subscription_id="AAPL",
        symbol="AAPL",
    )
    client = ScreenersBrokerRunnerClient(broker, market_data_client=market_data)

    snapshot = await client.market_snapshot({"symbol": "AAPL", "secType": "STK"})

    assert snapshot == {"last": 10.1, "volume": 1234}
    broker.request_market_snapshot.assert_awaited_once()


@pytest.mark.asyncio
async def test_screener_quote_rejects_an_empty_shared_and_broker_snapshot() -> None:
    broker = AsyncMock()
    broker.request_market_snapshot.return_value = {}
    market_data = AsyncMock()
    market_data.fetch_latest_ticker.return_value = MarketLatestTickerResponse(
        subscription_id="AAPL",
        symbol="AAPL",
    )
    client = ScreenersBrokerRunnerClient(broker, market_data_client=market_data)

    with pytest.raises(RuntimeError, match="screener_market_snapshot_unavailable"):
        await client.market_snapshot({"symbol": "AAPL", "secType": "STK"})


@pytest.mark.asyncio
async def test_screener_history_waits_for_single_flight_cache_fill(monkeypatch) -> None:
    empty = MarketDataRangeResponse.model_validate(
        {"symbol": "AAPL", "timeframe": "bar_5m", "count": 0, "items": []}
    )
    filled = MarketDataRangeResponse.model_validate(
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
    market_data = AsyncMock()
    market_data.fetch_historical.side_effect = [empty, filled]
    signals = AsyncMock()
    signals.open.return_value = signals
    signals.wait.return_value = [('market.history', 'AAPL:bar_5m')]
    client = ScreenersBrokerRunnerClient(AsyncMock(), market_data_client=market_data, history_signals=signals)

    bars = await client.historical_bars({"symbol": "AAPL"})

    assert len(bars) == 1
    assert market_data.fetch_historical.await_count == 2
    assert market_data.fetch_historical.await_args_list[0].kwargs["schedule_backfill"] is True
    assert market_data.fetch_historical.await_args_list[1].kwargs["schedule_backfill"] is False
    signals.open.assert_awaited_once()
    signals.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_screener_history_falls_back_when_shared_cache_stays_empty(monkeypatch) -> None:
    empty = MarketDataRangeResponse.model_validate(
        {"symbol": "AAPL", "timeframe": "bar_5m", "count": 0, "items": []}
    )
    market_data = AsyncMock()
    market_data.fetch_historical.return_value = empty
    broker = AsyncMock()
    broker.get_historical_data.return_value = [
        type("Bar", (), {"close": 10.5})()
    ]
    sleep = AsyncMock()
    monkeypatch.setattr("src.screeners.broker_runner_client.asyncio.sleep", sleep)
    client = ScreenersBrokerRunnerClient(broker, market_data_client=market_data)

    bars = await client.historical_bars({"symbol": "AAPL"})

    assert bars[0].close == 10.5
    assert market_data.fetch_historical.await_count == 1
    broker.get_historical_data.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_history_ignores_unrelated_events_and_never_samples_on_idle():
    import asyncio
    from types import SimpleNamespace
    empty = MarketDataRangeResponse.model_validate({'symbol':'AAPL','timeframe':'bar_5m','count':0,'items':[]})
    market = AsyncMock()
    market.fetch_historical.return_value = empty
    queue = asyncio.Queue()
    signals = SimpleNamespace(open=AsyncMock(),wait=queue.get)
    signals.open.return_value = signals
    broker = AsyncMock()
    broker.get_historical_data.return_value = []
    client = ScreenersBrokerRunnerClient(broker,market_data_client=market,history_signals=signals,history_wait_seconds=.05)
    task = asyncio.create_task(client.historical_bars({'symbol':'AAPL'}))
    for _ in range(20): await asyncio.sleep(0)
    assert market.fetch_historical.await_count == 1
    queue.put_nowait([('market.history','MSFT:bar_5m')])
    for _ in range(20): await asyncio.sleep(0)
    assert market.fetch_historical.await_count == 1
    with pytest.raises(RuntimeError, match="screener_historical_bars_unavailable"):
        await task
    assert market.fetch_historical.await_count == 1
    broker.get_historical_data.assert_awaited_once()
