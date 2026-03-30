from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.market_data import (
    BackfillManager,
    MarketDataBarPayload,
    MarketDataKlineResponse,
    MarketDataServiceUnavailable,
)
from src.server.routes.market import get_kline_market_data


class _Client:
    def __init__(self, response: MarketDataKlineResponse) -> None:
        self.fetch_kline = AsyncMock(return_value=response)


@pytest.mark.asyncio
async def test_get_kline_market_data_enqueues_gap_and_trailing_backfills() -> None:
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
    manager = BackfillManager()
    manager.find_job = AsyncMock(return_value=None)  # type: ignore[method-assign]
    manager.enqueue_backfill = AsyncMock()  # type: ignore[method-assign]
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_client=client,
                backfill_manager=manager,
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
    enqueue_calls = manager.enqueue_backfill.await_args_list
    assert len(enqueue_calls) == 2
    assert enqueue_calls[0].args[0:4] == (
        "MNQ",
        "bar_1m",
        datetime(2026, 3, 9, 6, 22, tzinfo=timezone.utc),
        datetime(2026, 3, 9, 6, 30, tzinfo=timezone.utc),
    )
    assert enqueue_calls[1].args[0:4] == (
        "MNQ",
        "bar_1m",
        datetime(2026, 3, 9, 6, 31, tzinfo=timezone.utc),
        end,
    )


@pytest.mark.asyncio
async def test_get_kline_market_data_returns_empty_payload_when_service_unavailable() -> None:
    end = datetime(2026, 3, 30, 13, 50, tzinfo=timezone.utc)
    client = SimpleNamespace(
        fetch_kline=AsyncMock(
            side_effect=MarketDataServiceUnavailable("Market data service request failed")
        )
    )
    manager = BackfillManager()
    manager.find_job = AsyncMock(return_value=None)  # type: ignore[method-assign]
    manager.enqueue_backfill = AsyncMock()  # type: ignore[method-assign]
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                market_data_client=client,
                backfill_manager=manager,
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
    manager.enqueue_backfill.assert_not_awaited()
