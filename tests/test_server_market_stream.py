from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.server.market_stream import MarketSubscriptionStreamManager, _StreamHandle


class _FakeHub:
    async def broadcast(self, _event, _payload):
        return None


class _FakeCoordinator:
    pass


class _FakeKlineBar:
    def __init__(self, timestamp: datetime, close: float) -> None:
        self.timestamp = timestamp
        self.close = close

    def model_dump(self):
        return {
            "timestamp": self.timestamp,
            "open": self.close - 1,
            "high": self.close + 1,
            "low": self.close - 2,
            "close": self.close,
            "volume": 100.0,
        }


class _FakeMarketDataClient:
    def __init__(self) -> None:
        self.kline_requests = []

    async def fetch_kline(self, **kwargs):
        self.kline_requests.append(kwargs)
        return SimpleNamespace(
            items=[
                _FakeKlineBar(datetime(2026, 7, 1, 10, 20, tzinfo=timezone.utc), 30387.75),
                _FakeKlineBar(datetime(2026, 7, 1, 10, 25, tzinfo=timezone.utc), 30395.25),
                _FakeKlineBar(datetime(2026, 7, 1, 10, 30, tzinfo=timezone.utc), 30386.25),
            ]
        )


@pytest.mark.asyncio
async def test_market_stream_repairs_bar_gap_with_kline_snapshot() -> None:
    client = _FakeMarketDataClient()
    manager = MarketSubscriptionStreamManager(
        _FakeHub(),
        _FakeCoordinator(),  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
    )
    handle = _StreamHandle(
        subscription_id="MNQ|bar_5m",
        symbol="MNQ",
        timeframe="bar_5m",
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=False,
        enable_bars=True,
        last_bar={"timestamp": datetime(2026, 7, 1, 10, 20, tzinfo=timezone.utc)},
    )
    payload = {
        "timestamp": datetime(2026, 7, 1, 10, 30, tzinfo=timezone.utc),
        "open": 30394.75,
        "high": 30397.25,
        "low": 30385.5,
        "close": 30386.25,
        "volume": 977.0,
        "subscription_id": "MNQ|bar_5m",
    }

    repaired = await manager._repair_bar_gap_payload(
        handle,
        payload,
        symbol="MNQ",
        timeframe="bar_5m",
    )

    assert repaired["is_snapshot"] is True
    assert [item["timestamp"] for item in repaired["bars"]] == [
        datetime(2026, 7, 1, 10, 25, tzinfo=timezone.utc),
        datetime(2026, 7, 1, 10, 30, tzinfo=timezone.utc),
    ]
    assert client.kline_requests[0]["interval_seconds"] == 300
    assert client.kline_requests[0]["timeframe"] == "bar_5m"
