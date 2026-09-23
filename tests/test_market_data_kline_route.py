from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data.routes import market as market_routes
from src.market_data.routes.market import get_kline


class _QueryService:
    async def fetch_range(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, object]]:
        assert symbol == "AAPL"
        assert timeframe == "bar_1m"
        return [
            {
                "symbol": symbol,
                "timestamp": "2026-03-09T06:23:00+00:00",
                "open": 24300.0,
                "high": 24301.0,
                "low": 24299.0,
                "close": 24300.5,
                "volume": 10.0,
            },
            {
                "symbol": symbol,
                "timestamp": "2026-03-09T06:24:00+00:00",
                "open": 24300.5,
                "high": 24302.0,
                "low": 24300.0,
                "close": 24301.5,
                "volume": 12.0,
            },
            {
                "symbol": symbol,
                "timestamp": "2026-03-09T06:25:00+00:00",
                "open": 24301.5,
                "high": 24303.0,
                "low": 24301.0,
                "close": 24302.0,
                "volume": 11.0,
            },
        ]


class _Subscription:
    subscription_id = "AAPL|bar_1m"

    @staticmethod
    def resolved_bar_timeframe(_settings: object) -> str:
        return "bar_1m"


class _MarketService:
    settings = object()

    async def resolve_active_subscription(
        self, symbol: str, *, timeframe: str | None = None
    ) -> _Subscription:
        assert symbol == "AAPL"
        assert timeframe == "bar_1m"
        return _Subscription()

    async def get_historical_bars(self, subscription_id: str) -> list[dict[str, object]]:
        assert subscription_id == "AAPL|bar_1m"
        return [
            {
                "symbol": "AAPL",
                "timestamp": "2026-03-09T06:26:00+00:00",
                "open": 24302.0,
                "high": 24304.0,
                "low": 24301.5,
                "close": 24303.5,
                "volume": 13.0,
            },
            {
                "symbol": "AAPL",
                "timestamp": "2026-03-09T06:27:00+00:00",
                "open": 24303.5,
                "high": 24305.0,
                "low": 24303.0,
                "close": 24304.5,
                "volume": 14.0,
            },
        ]

    async def get_latest_bar(
        self, subscription_id: str, *, force_refresh: bool = False
    ) -> dict[str, object]:
        assert subscription_id == "AAPL|bar_1m"
        assert force_refresh is False
        return {
            "symbol": "AAPL",
            "timestamp": "2026-03-09T06:28:00+00:00",
            "open": 24304.5,
            "high": 24306.0,
            "low": 24304.0,
            "close": 24305.5,
            "volume": 15.0,
        }


@pytest.mark.asyncio
async def test_get_kline_uses_only_unified_history_cache(monkeypatch) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_service=_MarketService(),
                resources=SimpleNamespace(provider=None),
            )
        )
    )
    monkeypatch.setattr(market_routes, "_schedule_historical_backfill_tasks", AsyncMock())
    end = datetime(2026, 3, 9, 6, 28, tzinfo=timezone.utc)

    payload = await get_kline(
        request,
        symbol="AAPL",
        timeframe="bar_1m",
        interval_seconds=60,
        duration_seconds=int(timedelta(minutes=5).total_seconds()),
        end=end,
        timezone=None,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    timestamps = [item["timestamp"] for item in payload["items"]]
    assert timestamps[-1] == "2026-03-09T06:25:00+00:00"
    assert len(timestamps) == 3
    assert payload["end"] == end.isoformat()


@pytest.mark.asyncio
async def test_get_kline_index_future_uses_cache_without_broker_io(monkeypatch) -> None:
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_service=None,
                resources=SimpleNamespace(provider=None),
            )
        )
    )
    end = datetime(2026, 6, 15, 1, 5, tzinfo=timezone.utc)
    ib_items = [
        {
            "symbol": "MNQ",
            "timestamp": "2026-06-15T01:04:00+00:00",
            "open": 30520.0,
            "high": 30530.0,
            "low": 30518.0,
            "close": 30525.0,
            "volume": 20.0,
        }
    ]
    monkeypatch.setattr(market_routes, "_schedule_historical_backfill_tasks", AsyncMock())
    fetch_ib_bars = AsyncMock(
        return_value=market_routes._IBHistoricalFetchResult(items=ib_items)
    )
    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            return ib_items

    payload = await get_kline(
        request,
        symbol="MNQ",
        timeframe="bar_1m",
        interval_seconds=60,
        duration_seconds=int(timedelta(minutes=5).total_seconds()),
        end=end,
        timezone=None,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == 1
    assert payload["items"][0]["close"] == 30525.0
    fetch_ib_bars.assert_not_awaited()
