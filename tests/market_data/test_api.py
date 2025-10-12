"""Integration tests for the Market Data API FastAPI application."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncio
import pytest
from fastapi.testclient import TestClient

from src.market_data import (
    HistoricalBar,
    HistoricalDataProvider,
    LocalDataIndexer,
    MarketDataApiResources,
    MarketDataApiSettings,
    create_app,
)

pytest.importorskip("pyarrow")
pytest.importorskip("fastapi")


def _generate_bars(start: datetime, count: int) -> list[HistoricalBar]:
    bars: list[HistoricalBar] = []
    for index in range(count):
        timestamp = start + timedelta(seconds=index)
        base = 100 + index
        bars.append(
            HistoricalBar(
                timestamp=timestamp,
                open=base,
                high=base + 0.5,
                low=base - 0.5,
                close=base + 0.25,
                volume=10 + index,
            )
        )
    return bars


def _create_application(tmp_path) -> tuple[TestClient, HistoricalDataProvider]:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    resources = MarketDataApiResources(
        provider=provider,
        indexer=indexer,
    )
    settings = MarketDataApiSettings(debug=True)
    app = create_app(settings=settings, resources=resources)
    client = TestClient(app)
    return client, provider


def test_fetch_historical_range(tmp_path) -> None:
    client, provider = _create_application(tmp_path)

    start = datetime(2024, 1, 1, tzinfo=UTC)
    bars = _generate_bars(start, 5)
    asyncio.run(provider.cache_bars("ES", bars))

    with client:
        response = client.get(
            "/market/historical",
            params={
                "symbol": "ES",
                "start": (start + timedelta(seconds=1)).isoformat(),
                "end": (start + timedelta(seconds=3)).isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "ES"
        assert payload["count"] == 3
        timestamps = [item["timestamp"] for item in payload["items"]]
        assert timestamps[0] == (start + timedelta(seconds=1)).isoformat()
        assert payload["items"][0]["open"] == pytest.approx(bars[1].open)


def test_fetch_kline_aggregation(tmp_path) -> None:
    client, provider = _create_application(tmp_path)

    start = datetime(2024, 2, 1, tzinfo=UTC)
    bars = _generate_bars(start, 6)
    asyncio.run(provider.cache_bars("NQ", bars))

    with client:
        response = client.get(
            "/market/kline",
            params={
                "symbol": "NQ",
                "interval_seconds": 2,
                "duration_seconds": 6,
                "end": (start + timedelta(seconds=5)).isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "NQ"
        assert payload["interval_seconds"] == 2
        assert payload["count"] == 3
        first = payload["items"][0]
        assert first["timestamp"] == start.isoformat()
        assert first["high"] == pytest.approx(max(bar.high for bar in bars[:2]))


def test_get_availability(tmp_path) -> None:
    client, provider = _create_application(tmp_path)

    start = datetime(2024, 3, 1, tzinfo=UTC)
    bars = _generate_bars(start, 3)
    asyncio.run(provider.cache_bars("CL", bars))

    with client:
        response = client.get(
            "/market/availability",
            params={"symbol": "CL"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "CL"
        assert payload["file_count"] == 1
        assert payload["start"].startswith("2024-03-01T00:00:00")
        assert payload["status"] == "ready"

        missing = client.get(
            "/market/availability",
            params={"symbol": "UNKNOWN"},
        )
        assert missing.status_code == 200
        missing_payload = missing.json()
        assert missing_payload["status"] == "missing"
        assert missing_payload["file_count"] == 0
        assert missing_payload["suggested_start"]
        assert missing_payload["suggested_end"]

