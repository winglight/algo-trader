"""Integration tests for the Market Data API FastAPI application."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncio
from typing import Any
import pytest
from fastapi.testclient import TestClient

from src.market_data import (
    HistoricalBar,
    HistoricalDataProvider,
    LocalDataIndexer,
    MarketDataApiResources,
    MarketDataApiSettings,
    MarketDataSubscription,
    create_app,
)
from src.market_data.service import SubscriptionNotFoundError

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


class StubMarketDataService:
    def __init__(self) -> None:
        self.configs: dict[str, MarketDataSubscription] = {}
        self.historical: dict[str, list[dict[str, Any]]] = {}
        self.latest_bar: dict[str, dict[str, Any]] = {}
        self.latest_dom: dict[str, dict[str, Any]] = {}
        self.latest_ticker: dict[str, dict[str, Any]] = {}

    async def startup(self) -> None:  # pragma: no cover - stub
        return None

    async def shutdown(self) -> None:  # pragma: no cover - stub
        return None

    async def upsert_subscription(self, config: MarketDataSubscription) -> str:
        self.configs[config.subscription_id] = config
        snapshot = {
            "timestamp": datetime(2024, 1, 1, tzinfo=UTC).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.5,
            "close": 100.5,
            "volume": 10,
            "wap": 100.2,
            "count": 3,
        }
        self.historical[config.subscription_id] = [snapshot]
        self.latest_bar[config.subscription_id] = snapshot
        self.latest_dom[config.subscription_id] = {"depth": 0}
        self.latest_ticker[config.subscription_id] = {"last": 100.5}
        return config.subscription_id

    async def remove_subscription(self, subscription_id: str) -> None:
        if subscription_id not in self.configs:
            raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
        self.configs.pop(subscription_id, None)
        self.historical.pop(subscription_id, None)
        self.latest_bar.pop(subscription_id, None)
        self.latest_dom.pop(subscription_id, None)
        self.latest_ticker.pop(subscription_id, None)

    async def list_active(self) -> list[MarketDataSubscription]:
        return list(self.configs.values())

    async def get_historical_bars(self, subscription_id: str) -> list[dict[str, Any]] | None:
        return self.historical.get(subscription_id)

    async def get_latest_bar(self, subscription_id: str) -> dict[str, Any] | None:
        return self.latest_bar.get(subscription_id)

    async def get_latest_dom(self, subscription_id: str) -> dict[str, Any] | None:
        return self.latest_dom.get(subscription_id)

    async def get_latest_price(self, subscription_id: str) -> dict[str, Any] | None:
        return self.latest_ticker.get(subscription_id)


def _create_application(tmp_path, service=None) -> tuple[TestClient, HistoricalDataProvider]:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    resources = MarketDataApiResources(
        provider=provider,
        indexer=indexer,
        market_data_service=service,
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


def test_subscription_routes_use_stub_service(tmp_path) -> None:
    stub_service = StubMarketDataService()
    client, _ = _create_application(tmp_path, service=stub_service)

    with client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": True,
            },
        )
        assert response.status_code == 200
        payload = response.json()
        subscription_id = payload["subscription_id"]
        assert subscription_id in stub_service.configs
        assert payload["historical_bars"][0]["open"] == 100.0

        listing = client.get("/market/subscription")
        assert listing.status_code == 200
        body = listing.json()
        assert len(body) == 1
        assert body[0]["symbol"] == "ES"

        latest_bar = client.get(
            "/market/bar/latest",
            params={"subscription_id": subscription_id},
        )
        assert latest_bar.status_code == 200
        assert latest_bar.json()["close"] == 100.5

        stop = client.post(
            "/market/subscription/stop",
            json={"subscription_id": subscription_id},
        )
        assert stop.status_code == 202
        assert stop.json()["subscription_id"] == subscription_id

        missing = client.get(
            "/market/bar/latest",
            params={"subscription_id": subscription_id},
        )
        assert missing.status_code == 404

