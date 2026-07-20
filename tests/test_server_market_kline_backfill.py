from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.market_data import (
    MarketDataBarPayload,
    MarketDataKlineResponse,
    MarketDataServiceUnavailable,
)
from src.server.routes.market import get_kline_market_data


class _Client:
    def __init__(self, response: MarketDataKlineResponse) -> None:
        self.fetch_kline = AsyncMock(return_value=response)


@pytest.mark.asyncio
async def test_get_kline_market_data_does_not_enqueue_backfills(monkeypatch) -> None:
    monkeypatch.setattr(
        "src.server.routes.market.require_service_license", lambda *_args, **_kwargs: None
    )
    end = datetime(2026, 3, 9, 6, 50, tzinfo=timezone.utc)
    response = MarketDataKlineResponse(
        symbol="MNQ",
        timeframe="bar_1m",
        interval_seconds=60,
        duration_seconds=int(timedelta(minutes=30).total_seconds()),
        count=3,
        items=[
            MarketDataBarPayload(
                symbol="MNQ",
                timestamp=datetime(2026, 3, 9, 6, 20, tzinfo=timezone.utc),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
            ),
            MarketDataBarPayload(
                symbol="MNQ",
                timestamp=datetime(2026, 3, 9, 6, 21, tzinfo=timezone.utc),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
            ),
            MarketDataBarPayload(
                symbol="MNQ",
                timestamp=datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
            ),
        ],
        end=end,
    )
    client = _Client(response)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_client=client,
            )
        )
    )

    payload = await get_kline_market_data(
        request,
        symbol="MNQ",
        interval_seconds=60,
        duration_seconds=int(timedelta(minutes=30).total_seconds()),
        timeframe="bar_1m",
        end=end,
        user=SimpleNamespace(),
    )

    assert payload == response


@pytest.mark.asyncio
async def test_get_kline_market_data_returns_empty_payload_when_service_unavailable(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "src.server.routes.market.require_service_license", lambda *_args, **_kwargs: None
    )
    end = datetime(2026, 3, 30, 13, 50, tzinfo=timezone.utc)
    client = SimpleNamespace(
        fetch_kline=AsyncMock(
            side_effect=MarketDataServiceUnavailable("Market data service request failed")
        )
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_client=client,
            )
        )
    )

    payload = await get_kline_market_data(
        request,
        symbol="GNLN",
        interval_seconds=60,
        duration_seconds=int(timedelta(hours=1).total_seconds()),
        timeframe="bar_1m",
        end=end,
        user=SimpleNamespace(),
    )

    assert payload.symbol == "GNLN"
    assert payload.timeframe == "bar_1m"
    assert payload.interval_seconds == 60
    assert payload.duration_seconds == int(timedelta(hours=1).total_seconds())
    assert payload.count == 0
    assert payload.items == []
    assert payload.end == end
