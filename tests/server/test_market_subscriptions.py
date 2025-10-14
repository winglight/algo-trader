import json
from collections import defaultdict

import httpx
import pytest
from typing import cast

from src.server.market_data import MarketDataServiceClient
from src.server.market_subscriptions import MarketSubscriptionCoordinator


@pytest.mark.anyio()
async def test_coordinator_reuses_and_stops_subscriptions() -> None:
    calls: dict[str, int] = defaultdict(int)
    start_payloads: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "subscription_id": "sub-es",
                        "symbol": "ES",
                        "sec_type": "FUT",
                        "exchange": "GLOBEX",
                        "currency": "USD",
                    }
                ],
            )
        if path == "/market/subscription/start":
            calls["start"] += 1
            payload = json.loads(request.content.decode())
            start_payloads.append(payload)
            response: dict[str, object] = {
                "subscription_id": "sub-es",
                "historical_bars": [],
                "latest_dom": None,
                "latest_ticker": None,
                "latest_bar": None,
            }
            if payload.get("enable_ticker"):
                response["latest_ticker"] = {
                    "subscription_id": "sub-es",
                    "symbol": "ES",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "last": 100.5,
                }
            if payload.get("enable_bars"):
                response["latest_bar"] = {
                    "subscription_id": "sub-es",
                    "symbol": "ES",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.5,
                    "close": 100.5,
                    "volume": 10.0,
                }
            return httpx.Response(200, json=response)
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "sub-es"
            return httpx.Response(202, json={"subscription_id": "sub-es"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    first = await coordinator.subscribe(
        "client-a",
        symbol="ES",
        timeframe="1m",
        topics=["market.ticker"],
    )
    assert first is not None
    assert first.record.subscription_id == "sub-es"
    assert first.record.enable_ticker is True
    assert first.record.enable_bars is False
    assert first.snapshots["ticker"]["last"] == pytest.approx(100.5)

    second = await coordinator.subscribe(
        "client-b",
        symbol="ES",
        timeframe="1m",
        topics=["market.bar"],
    )
    assert second is not None
    assert second.record.enable_bars is True
    assert second.record.ref_count >= 2

    await coordinator.unsubscribe("client-a", ["market.ticker"])
    assert calls["stop"] == 0

    await coordinator.release_client("client-b")
    assert calls["stop"] == 1

    assert calls["list"] == 1
    assert calls["start"] == 2

    # First start request should omit enable_bars while the second includes it.
    assert start_payloads[0]["enable_ticker"] is True
    assert start_payloads[0]["enable_bars"] is False
    assert start_payloads[1]["subscription_id"] == "sub-es"
    assert start_payloads[1]["enable_bars"] is True

    await client.aclose()


@pytest.mark.anyio()
async def test_coordinator_fetches_snapshots_when_missing() -> None:
    calls: dict[str, int] = defaultdict(int)

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "subscription_id": "sub-mnq",
                        "symbol": "MNQ",
                        "sec_type": "FUT",
                        "exchange": "GLOBEX",
                        "currency": "USD",
                    }
                ],
            )
        if path == "/market/subscription/start":
            calls["start"] += 1
            return httpx.Response(
                200,
                json={
                    "subscription_id": "sub-mnq",
                    "historical_bars": [],
                    "latest_dom": None,
                    "latest_ticker": None,
                    "latest_bar": None,
                },
            )
        if path == "/market/dom/latest":
            calls["dom"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "sub-mnq"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "sub-mnq",
                    "symbol": "MNQ",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "depth": 1,
                    "bids": [],
                    "asks": [],
                },
            )
        if path == "/market/ticker/latest":
            calls["ticker"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "sub-mnq"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "sub-mnq",
                    "symbol": "MNQ",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "last": 20500.0,
                },
            )
        if path == "/market/bar/latest":
            calls["bars"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "sub-mnq"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "sub-mnq",
                    "symbol": "MNQ",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "open": 20500.0,
                    "high": 20510.0,
                    "low": 20480.0,
                    "close": 20505.0,
                    "volume": 15.0,
                },
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            return httpx.Response(202, json={"subscription_id": "sub-mnq"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    details = await coordinator.subscribe(
        "client-x",
        symbol="MNQ",
        timeframe="2m",
        topics=["market.dom", "market.ticker", "market.bar"],
    )
    assert details is not None
    assert details.snapshots["dom"]["symbol"] == "MNQ"
    assert details.snapshots["ticker"]["last"] == pytest.approx(20500.0)
    assert details.snapshots["bars"]["close"] == pytest.approx(20505.0)

    await coordinator.release_client("client-x")
    assert calls["stop"] == 1
    assert calls["dom"] == 1
    assert calls["ticker"] == 1
    assert calls["bars"] == 1

    await client.aclose()


def test_topics_require_symbol() -> None:
    coordinator = MarketSubscriptionCoordinator(cast(MarketDataServiceClient, object()))

    assert coordinator.topics_require_symbol(["market.ticker"]) is True
    assert coordinator.topics_require_symbol(["orders.status"]) is False
    assert coordinator.topics_require_symbol(["orders.status", "market.dom"]) is True
