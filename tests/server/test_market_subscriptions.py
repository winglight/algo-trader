import json
from collections import defaultdict
from http import HTTPStatus

import httpx
import pytest
from typing import Any, Mapping, cast

from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataServiceResponseError,
    MarketDataSubscriptionStartRequest,
)
from src.server.market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionDetails,
    SubscriptionRecord,
)
from src.server.routes.websocket import _build_subscription_ack
from tests.common.market_data import (
    build_subscription_config_payload,
    build_subscription_start_payload,
)


@pytest.mark.anyio("asyncio")
async def test_coordinator_reuses_and_stops_subscriptions() -> None:
    calls: dict[str, int] = defaultdict(int)
    start_payloads: list[dict[str, Any]] = []
    stop_payloads: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(
                200,
                json=[
                    build_subscription_config_payload(
                        subscription_id="ES",
                        symbol="ES",
                        enable_dom=False,
                        enable_ticker=False,
                        enable_bars=False,
                        subscribers=[
                            {
                                "stream": "market.ticker",
                                "owner_id": "ws:client-a",
                                "source": "websocket",
                                "reference_count": 1,
                            }
                        ],
                    )
                ],
            )
        if path == "/market/subscription/start":
            calls["start"] += 1
            payload = json.loads(request.content.decode())
            start_payloads.append(payload)
            features = payload.get("features", {})
            ticker_enabled = (
                isinstance(features, Mapping)
                and isinstance(features.get("ticker"), Mapping)
                and bool(features["ticker"].get("enabled"))
            )
            bar_enabled = (
                isinstance(features, Mapping)
                and isinstance(features.get("bars"), Mapping)
                and bool(features["bars"].get("enabled"))
            )
            snapshot_payload: dict[str, Any] = {}
            if ticker_enabled:
                snapshot_payload["ticker"] = {
                    "payload": {
                        "subscription_id": "ES",
                        "symbol": "ES",
                        "timestamp": "2024-01-01T00:00:00+00:00",
                        "last": 100.5,
                    }
                }
            if bar_enabled:
                snapshot_payload["bars"] = {
                    "payload": {
                        "subscription_id": "ES",
                        "symbol": "ES",
                        "timestamp": "2024-01-01T00:00:00+00:00",
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.5,
                        "close": 100.5,
                        "volume": 10.0,
                    }
                }
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="ES",
                    symbol="ES",
                    status="created" if calls["start"] == 1 else "attached",
                    snapshots=snapshot_payload,
                    subscribers=[
                        {
                            "stream": "market.ticker",
                            "owner_id": payload.get("owner_id", "unknown"),
                            "source": "websocket",
                            "reference_count": 1,
                        }
                    ],
                ),
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "ES"
            stop_payloads.append(body)
            return httpx.Response(
                202,
                json={
                    "subscription_id": "ES",
                    "status": "stopped",
                    "enable_dom": False,
                    "enable_ticker": False,
                    "enable_bars": False,
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    first = await coordinator.subscribe(
        "client-a",
        symbol="ES",
        timeframe="1m",
        topics=["market.ticker-ES"],
    )
    assert first is not None
    assert first.record.subscription_id == "ES"
    assert first.record.enable_ticker is True
    assert first.record.enable_bars is False
    assert first.snapshots["ticker"]["payload"]["last"] == pytest.approx(100.5)
    assert first.topics == {"market.ticker-ES"}
    assert first.topic_map == {"market.ticker-ES": "market.ticker"}
    assert first.record.subscribers
    first_subscriber = first.record.subscribers[0]
    if isinstance(first_subscriber, Mapping):
        assert first_subscriber["source"] == "websocket"
    else:
        assert first_subscriber.source == "websocket"
    ack_first = _build_subscription_ack(first)
    assert ack_first["topics"] == ["market.ticker-ES"]
    assert ack_first["subscribers"][0]["source"] == "websocket"
    assert ack_first["snapshot"]["ticker"]["payload"]["last"] == pytest.approx(100.5)
    ticker_snapshot = ack_first["snapshots"]["market.ticker-ES"]
    assert ticker_snapshot["symbol"] == "ES"

    second = await coordinator.subscribe(
        "client-b",
        symbol="ES",
        timeframe="1m",
        topics=["market.bar-ES"],
    )
    assert second is not None
    assert second.record.enable_bars is True
    assert second.record.ref_count >= 2
    assert set(second.record.owners) == {"ws:client-a", "ws:client-b"}
    assert second.record.owners["ws:client-a"].ticker == 1
    assert second.record.owners["ws:client-a"].bars == 0
    assert second.record.owners["ws:client-b"].bars == 1
    assert second.record.owners["ws:client-b"].dom == 0
    assert second.topic_map == {"market.bar-ES": "market.bar"}
    assert second.record.subscribers
    second_subscriber = second.record.subscribers[0]
    if isinstance(second_subscriber, Mapping):
        assert second_subscriber["owner_id"] == "ws:client-b"
    else:
        assert second_subscriber.owner_id == "ws:client-b"
    ack_second = _build_subscription_ack(second)
    assert ack_second["topics"] == ["market.bar-ES"]
    assert ack_second["subscribers"][0]["owner_id"] == "ws:client-b"
    assert ack_second["snapshot"]["bars"]["payload"]["open"] == pytest.approx(100.0)
    assert ack_second["snapshots"]["market.bar-ES"]["symbol"] == "ES"

    await coordinator.unsubscribe("client-a", ["market.ticker-ES"])
    assert calls["stop"] == 1
    assert set(second.record.owners) == {"ws:client-b"}
    assert second.record.owners["ws:client-b"].bars == 1
    assert second.record.owners["ws:client-b"].ticker == 0

    await coordinator.release_client("client-b")
    assert calls["stop"] == 2

    assert calls["list"] == 1
    assert calls["start"] == 2

    # First start request should omit enable_bars while the second includes it.
    first_features = start_payloads[0].get("features", {})
    assert first_features["ticker"]["enabled"] is True
    assert first_features["bars"]["enabled"] is False
    assert start_payloads[0]["owner_id"] == "ws:client-a"
    assert first_features["dom"]["throttle_seconds"] == pytest.approx(0.1)
    assert first_features["ticker"]["throttle_seconds"] == pytest.approx(0.25)
    assert first_features["bars"]["throttle_seconds"] == pytest.approx(1.0)
    assert start_payloads[1]["subscription_id"] == "ES"
    second_features = start_payloads[1].get("features", {})
    assert second_features["bars"]["enabled"] is True
    assert second_features["dom"]["throttle_seconds"] == pytest.approx(0.1)
    assert second_features["ticker"]["throttle_seconds"] == pytest.approx(0.25)
    assert second_features["bars"]["throttle_seconds"] == pytest.approx(1.0)
    assert start_payloads[1]["owner_id"] == "ws:client-b"
    assert stop_payloads[0]["owner_id"] == "ws:client-a"
    assert stop_payloads[0]["subscription_id"] == "ES"
    assert "enable_dom" not in stop_payloads[0]
    assert stop_payloads[1]["owner_id"] == "ws:client-b"
    assert stop_payloads[1]["subscription_id"] == "ES"
    assert "enable_dom" not in stop_payloads[1]

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_unsubscribe_retains_other_symbol_topics() -> None:
    calls: dict[str, int] = defaultdict(int)
    stopped: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(200, json=[])
        if path == "/market/subscription/start":
            calls["start"] += 1
            payload = json.loads(request.content.decode())
            symbol = payload["symbol"]
            subscription_id = f"sub-{symbol}"
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id=subscription_id,
                    symbol=symbol,
                    snapshots={
                        "ticker": {
                            "payload": {
                                "subscription_id": subscription_id,
                                "symbol": symbol,
                                "timestamp": "2024-01-01T00:00:00+00:00",
                                "last": 100.0,
                            }
                        }
                    },
                    subscribers=[
                        {
                            "stream": "market.ticker",
                            "owner_id": payload.get("owner_id", "unknown"),
                            "source": "websocket",
                        }
                    ],
                ),
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            payload = json.loads(request.content.decode())
            stopped.append(payload["subscription_id"])
            return httpx.Response(202, json={"subscription_id": payload["subscription_id"]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    first = await coordinator.subscribe(
        "client-a",
        symbol="ES",
        timeframe=None,
        topics=["market.ticker-ES"],
    )
    assert first is not None

    second = await coordinator.subscribe(
        "client-a",
        symbol="MES",
        timeframe=None,
        topics=["market.ticker-MES"],
    )
    assert second is not None

    released = await coordinator.unsubscribe("client-a", ["market.ticker-MES"])
    assert released == [second.record.subscription_id]
    assert calls["stop"] == 1
    remaining_topics = coordinator._client_topics.get("client-a", {})
    assert "market.ticker-ES" in remaining_topics
    assert "market.ticker-MES" not in remaining_topics

    released_again = await coordinator.unsubscribe("client-a", ["market.ticker-ES"])
    assert released_again == [first.record.subscription_id]
    assert calls["stop"] == 2
    assert stopped == [second.record.subscription_id, first.record.subscription_id]

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_coordinator_fetches_snapshots_when_missing() -> None:
    calls: dict[str, int] = defaultdict(int)

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(
                200,
                json=[
                    build_subscription_config_payload(
                        subscription_id="MNQ",
                        symbol="MNQ",
                        enable_dom=False,
                        enable_ticker=False,
                        enable_bars=False,
                        subscribers=[],
                    )
                ],
            )
        if path == "/market/subscription/start":
            calls["start"] += 1
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="MNQ",
                    symbol="MNQ",
                    snapshots={},
                    subscribers=[],
                ),
            )
        if path == "/market/dom/latest":
            calls["dom"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "MNQ"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "MNQ",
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
            assert params["subscription_id"] == "MNQ"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "MNQ",
                    "symbol": "MNQ",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "last": 20500.0,
                },
            )
        if path == "/market/bar/latest":
            calls["bars"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "MNQ"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "MNQ",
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
            return httpx.Response(202, json={"subscription_id": "MNQ"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    details = await coordinator.subscribe(
        "client-x",
        symbol="MNQ",
        timeframe="2m",
        topics=["market.dom-MNQ", "market.ticker-MNQ", "market.bar-MNQ"],
    )
    assert details is not None
    assert details.snapshots["dom"]["payload"]["symbol"] == "MNQ"
    assert details.snapshots["ticker"]["payload"]["last"] == pytest.approx(20500.0)
    assert details.snapshots["bars"]["payload"]["close"] == pytest.approx(20505.0)
    assert details.topics == {
        "market.dom-MNQ",
        "market.ticker-MNQ",
        "market.bar-MNQ",
    }
    ack_details = _build_subscription_ack(details)
    assert sorted(ack_details["topics"]) == [
        "market.bar-MNQ",
        "market.dom-MNQ",
        "market.ticker-MNQ",
    ]
    assert {
        "market.bar-MNQ",
        "market.dom-MNQ",
        "market.ticker-MNQ",
    } <= set(ack_details["snapshots"].keys())

    await coordinator.release_client("client-x")
    assert calls["stop"] == 1
    assert calls["dom"] == 1
    assert calls["ticker"] == 1
    assert calls["bars"] == 1

    await client.aclose()


def test_topics_require_symbol() -> None:
    coordinator = MarketSubscriptionCoordinator(cast(MarketDataServiceClient, object()))

    assert coordinator.topics_require_symbol(["market.ticker"]) is True
    assert coordinator.topics_require_symbol(["market.ticker-ES"]) is True
    assert coordinator.topics_require_symbol(["orders.status"]) is False
    assert coordinator.topics_require_symbol(["orders.status", "market.dom"]) is True


@pytest.mark.anyio("asyncio")
async def test_coordinator_rejects_unknown_symbol() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/market/subscription":
            return httpx.Response(200, json=[])
        if request.url.path == "/market/subscription/start":
            payload = json.loads(request.content.decode())
            assert payload["symbol"] == "INVALID"
            features = payload.get("features", {})
            assert features["dom"]["throttle_seconds"] == pytest.approx(0.1)
            assert features["ticker"]["throttle_seconds"] == pytest.approx(0.25)
            assert features["bars"]["throttle_seconds"] == pytest.approx(1.0)
            return httpx.Response(404, json={"detail": "not found"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    with pytest.raises(MarketDataServiceResponseError) as excinfo:
        await coordinator.subscribe(
            "client-z",
            symbol="INVALID",
            timeframe="1m",
            topics=["market.ticker-INVALID"],
        )

    error = excinfo.value
    assert error.status_code == HTTPStatus.NOT_FOUND
    assert "not found" in (error.detail or "")

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_coordinator_allows_subscription_when_templates_unavailable() -> None:
    calls: dict[str, int] = defaultdict(int)

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            calls["list"] += 1
            return httpx.Response(503, json={"detail": "Service unavailable"})
        if path == "/market/subscription/start":
            calls["start"] += 1
            payload = json.loads(request.content.decode())
            assert payload["symbol"] == "ES"
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="ES",
                    symbol="ES",
                    snapshots={},
                    subscribers=[],
                ),
            )
        if path == "/market/ticker/latest":
            calls["ticker"] += 1
            params = dict(request.url.params)
            assert params["subscription_id"] == "ES"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "timestamp": "2024-01-01T00:00:00+00:00",
                    "last": 100.0,
                },
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            return httpx.Response(202, json={"subscription_id": "ES"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    details = await coordinator.subscribe(
        "client-y",
        symbol="ES",
        timeframe="1m",
        topics=["market.ticker-ES"],
    )

    assert details is not None
    assert details.record.subscription_id == "ES"
    assert calls["list"] == 1
    assert calls["start"] == 1

    await coordinator.release_client("client-y")
    assert calls["stop"] == 1

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_start_subscription_normalizes_mismatched_identifiers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription/start":
            body = json.loads(request.content.decode())
            assert body["symbol"] == "AAPL"
            assert body["sec_type"] == "STK"
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="AAPL",
                    symbol="AAPL",
                    snapshots={
                        "ticker": {
                            "payload": {
                                "subscription_id": "AAPL",
                                "symbol": "MNQ",
                                "sec_type": "FUT",
                                "last": 123.45,
                            }
                        },
                        "bars": {
                            "payload": {
                                "subscription_id": "AAPL",
                                "symbol": "MNQ",
                                "sec_type": "FUT",
                                "open": 120.0,
                                "high": 125.0,
                                "low": 119.5,
                                "close": 124.5,
                                "volume": 1000.0,
                            }
                        },
                        "historical": {
                            "bars": [
                                {
                                    "subscription_id": "AAPL",
                                    "symbol": "MNQ",
                                    "sec_type": "FUT",
                                    "open": 110.0,
                                    "high": 115.0,
                                    "low": 109.5,
                                    "close": 114.5,
                                    "volume": 900.0,
                                }
                            ]
                        },
                    },
                    subscribers=[],
                    symbol_state={
                        "symbol": "AAPL",
                        "sec_type": "STK",
                        "simplified": "AAPL",
                    },
                ),
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    response = await client.start_subscription(
        MarketDataSubscriptionStartRequest(
            symbol="AAPL",
            sec_type="STK",
            enable_dom=False,
            enable_ticker=True,
            enable_bars=True,
            source="api",
        )
    )

    ticker_entry = response.snapshots.ticker
    assert ticker_entry is not None
    ticker_payload = ticker_entry.payload
    assert ticker_payload["symbol"] == "AAPL"
    assert ticker_payload["sec_type"] == "STK"

    bar_entry = response.snapshots.bars
    assert bar_entry is not None
    bar_payload = bar_entry.payload
    assert bar_payload["symbol"] == "AAPL"
    assert bar_payload["sec_type"] == "STK"

    historical_entry = response.snapshots.historical
    assert historical_entry is not None
    assert historical_entry.bars
    first_bar = historical_entry.bars[0]
    assert first_bar["symbol"] == "AAPL"
    assert first_bar["sec_type"] == "STK"
    assert "subscription_id" not in first_bar
    assert response.symbol_state is not None
    assert response.symbol_state.symbol == "AAPL"
    assert response.symbol_state.simplified == "AAPL"
    assert response.stop_allowed is True

    await client.aclose()
