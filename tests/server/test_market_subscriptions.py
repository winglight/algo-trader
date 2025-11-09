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
    MarketDataSubscriptionStopRequest,
)
from src.server.market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionDetails,
    SubscriptionKey,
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
    stop_responses: list[dict[str, Any]] = []
    owner_streams: dict[str, set[str]] = defaultdict(set)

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
            owner = payload.get("owner_id")
            source = payload.get("source")
            assert owner, "owner_id must be provided"
            assert source, "source must be provided"
            ticker_enabled = bool(payload.get("enable_ticker"))
            bar_enabled = bool(payload.get("enable_bars"))
            stream_payload: dict[str, Any] = {}
            subscriber_entries: list[dict[str, Any]] = []
            ticker_entries: list[dict[str, Any]] = []
            bar_entries: list[dict[str, Any]] = []

            def _build_subscriber(stream: str) -> dict[str, Any]:
                return {
                    "stream": stream,
                    "owner_id": payload.get("owner_id", "unknown"),
                    "source": "websocket",
                    "reference_count": 1,
                    "metadata": {"source": "websocket"},
                }

            if ticker_enabled:
                if "ticker" not in owner_streams[owner]:
                    owner_streams[owner].add("ticker")
                ticker_entry = _build_subscriber("market.ticker")
                ticker_entries.append(ticker_entry)
                subscriber_entries.append(dict(ticker_entry))
                stream_payload["ticker"] = {
                    "enabled": True,
                    "subscribers": [dict(ticker_entry)],
                }
            if bar_enabled:
                if "bars" not in owner_streams[owner]:
                    owner_streams[owner].add("bars")
                bar_entry = _build_subscriber("market.bar")
                bar_entries.append(bar_entry)
                subscriber_entries.append(dict(bar_entry))
                stream_payload["bars"] = {
                    "enabled": True,
                    "subscribers": [dict(bar_entry)],
                }
            if not subscriber_entries:
                subscriber_entries.append(_build_subscriber("market.ticker"))
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="ES",
                    symbol="ES",
                    status="created" if calls["start"] == 1 else "attached",
                    streams=stream_payload,
                    subscribers=subscriber_entries,
                    ticker_subscribers=ticker_entries or None,
                    bar_subscribers=bar_entries or None,
                    enable_ticker=ticker_enabled,
                    enable_bars=bar_enabled,
                ),
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "ES"
            stop_payloads.append(body)
            owner = body.get("owner_id")
            source = body.get("source")
            assert owner, "owner_id is required for stop"
            assert source, "source is required for stop"
            owned_streams = owner_streams.get(owner)
            if owned_streams:
                for stream_key in ("dom", "ticker", "bars"):
                    if body.get(f"enable_{stream_key}") is False and stream_key in owned_streams:
                        owned_streams.discard(stream_key)
                if not owned_streams:
                    owner_streams.pop(owner, None)
            aggregated = {
                stream: any(
                    stream in streams for streams in owner_streams.values()
                )
                for stream in ("dom", "ticker", "bars")
            }

            def _stream_subscribers(stream_key: str) -> list[dict[str, str]]:
                return [
                    {"owner_id": owner_id, "source": owner_id}
                    for owner_id, streams in owner_streams.items()
                    if stream_key in streams
                ]

            aggregated_subscribers = [
                {"owner_id": owner_id, "source": owner_id}
                for owner_id in owner_streams.keys()
            ]
            response_payload = {
                "subscription_id": "ES",
                "symbol": "ES",
                "enable_dom": aggregated["dom"],
                "enable_ticker": aggregated["ticker"],
                "enable_bars": aggregated["bars"],
                "subscribers": aggregated_subscribers,
                "dom_subscribers": _stream_subscribers("dom"),
                "ticker_subscribers": _stream_subscribers("ticker"),
                "bar_subscribers": _stream_subscribers("bars"),
                "status": "updated" if any(aggregated.values()) else "stopped",
            }
            stop_responses.append(response_payload)
            return httpx.Response(
                202,
                json=response_payload,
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
    assert first.topics == {"market.ticker-ES"}
    assert first.topic_map == {"market.ticker-ES": "market.ticker"}
    assert first.record.subscribers
    first_subscriber = first.record.subscribers[0]
    if isinstance(first_subscriber, Mapping):
        assert first_subscriber["source"] == "websocket"
    else:
        assert first_subscriber.source == "websocket"
    assert first.record.ticker_subscribers
    first_ticker_subscriber = first.record.ticker_subscribers[0]
    if isinstance(first_ticker_subscriber, Mapping):
        assert first_ticker_subscriber["owner_id"] == "ws:client-a"
    else:
        assert first_ticker_subscriber.owner_id == "ws:client-a"
    assert first.record.symbol_state is not None
    assert first.record.symbol_state.symbol == "ES"
    ack_first = _build_subscription_ack(first)
    assert ack_first["topics"] == ["market.ticker-ES"]
    assert ack_first["subscribers"][0]["source"] == "websocket"
    assert ack_first["streams"]["ticker"]["enabled"] is True
    ticker_stream = ack_first["topic_streams"]["market.ticker-ES"]
    assert ticker_stream["stream_type"] == "ticker"
    assert ticker_stream["enabled"] is True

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
    assert second.record.bar_subscribers
    first_bar_subscriber = second.record.bar_subscribers[0]
    if isinstance(first_bar_subscriber, Mapping):
        assert first_bar_subscriber["owner_id"] == "ws:client-b"
    else:
        assert first_bar_subscriber.owner_id == "ws:client-b"
    assert second.record.symbol_state is not None
    assert second.record.symbol_state.symbol == "ES"
    ack_second = _build_subscription_ack(second)
    assert ack_second["topics"] == ["market.bar-ES"]
    assert ack_second["subscribers"][0]["owner_id"] == "ws:client-b"
    assert ack_second["streams"]["bars"]["enabled"] is True
    assert ack_second["topic_streams"]["market.bar-ES"]["stream_type"] == "bars"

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
    assert start_payloads[0]["enable_ticker"] is True
    assert start_payloads[0]["enable_bars"] is False
    assert start_payloads[0]["owner_id"] == "ws:client-a"
    assert "dom_throttle_seconds" not in start_payloads[0]
    assert "ticker_throttle_seconds" not in start_payloads[0]
    assert "bar_throttle_seconds" not in start_payloads[0]
    assert "sec_type" not in start_payloads[0]
    assert start_payloads[0]["metadata"]["timeframe"] == "1m"
    assert start_payloads[1]["subscription_id"] == "ES"
    assert start_payloads[1]["enable_bars"] is True
    assert start_payloads[1]["owner_id"] == "ws:client-b"
    assert "dom_throttle_seconds" not in start_payloads[1]
    assert "ticker_throttle_seconds" not in start_payloads[1]
    assert "bar_throttle_seconds" not in start_payloads[1]
    assert "sec_type" not in start_payloads[1]
    assert start_payloads[1]["metadata"]["timeframe"] == "1m"
    assert stop_payloads[0]["owner_id"] == "ws:client-a"
    assert stop_payloads[0]["subscription_id"] == "ES"
    assert stop_payloads[0]["enable_dom"] is False
    assert stop_payloads[0]["enable_ticker"] is False
    assert stop_payloads[0]["enable_bars"] is False
    assert stop_payloads[0]["source"] == "ws:client-a"
    assert stop_payloads[1]["owner_id"] == "ws:client-b"
    assert stop_payloads[1]["subscription_id"] == "ES"
    assert stop_payloads[1]["enable_dom"] is False
    assert stop_payloads[1]["enable_ticker"] is False
    assert stop_payloads[1]["enable_bars"] is False
    assert stop_payloads[1]["source"] == "ws:client-b"
    assert stop_responses[0]["enable_ticker"] is True
    assert stop_responses[0]["enable_bars"] is True
    assert stop_responses[1]["enable_ticker"] is False
    assert stop_responses[1]["enable_bars"] is False

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_subscription_reference_count_and_cancellation() -> None:
    calls: dict[str, int] = defaultdict(int)
    stop_requests: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription":
            return httpx.Response(200, json=[])
        if path == "/market/subscription/start":
            calls["start"] += 1
            payload = json.loads(request.content.decode())
            enable_ticker = bool(payload.get("enable_ticker"))
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="ES",
                    symbol="ES",
                    status="created" if calls["start"] == 1 else "attached",
                    streams={
                        "ticker": {
                            "enabled": enable_ticker,
                            "subscribers": [
                                {
                                    "stream": "market.ticker",
                                    "owner_id": payload.get("owner_id", "unknown"),
                                    "source": "websocket",
                                    "reference_count": 1,
                                }
                            ],
                        }
                    },
                    subscribers=[
                        {
                            "stream": "market.ticker",
                            "owner_id": payload.get("owner_id", "unknown"),
                            "source": "websocket",
                            "reference_count": 1,
                        }
                    ],
                    enable_ticker=enable_ticker,
                ),
            )
        if path == "/market/subscription/stop":
            calls["stop"] += 1
            body = json.loads(request.content.decode())
            stop_requests.append(body)
            return httpx.Response(
                202,
                json={
                    "subscription_id": body.get("subscription_id", "ES"),
                    "symbol": body.get("symbol", "ES"),
                    "enable_dom": False,
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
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

    key = SubscriptionKey(symbol="ES", timeframe="1m")
    record = coordinator._records[key]
    assert record.ref_count == 1

    second = await coordinator.subscribe(
        "client-b",
        symbol="ES",
        timeframe="1m",
        topics=["market.ticker-ES"],
    )
    assert second is not None
    assert record.ref_count == 2
    assert set(record.owners) == {"ws:client-a", "ws:client-b"}

    await coordinator.unsubscribe("client-a", ["market.ticker-ES"])
    assert record.ref_count == 1
    assert calls["stop"] == 1
    assert stop_requests
    assert stop_requests[0]["owner_id"] == "ws:client-a"
    assert stop_requests[0]["source"] == "ws:client-a"
    assert "ws:client-a" not in record.owners

    await coordinator.unsubscribe("client-b", ["market.ticker-ES"])
    assert calls["stop"] == 2
    assert key not in coordinator._records
    assert len(stop_requests) == 2
    stop_payload = stop_requests[-1]
    assert stop_payload["owner_id"] == "ws:client-b"
    assert stop_payload["enable_dom"] is False
    assert stop_payload["enable_ticker"] is False
    assert stop_payload["enable_bars"] is False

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
                    streams={
                        "ticker": {
                            "enabled": True,
                            "subscribers": [
                                {
                                    "stream": "market.ticker",
                                    "owner_id": payload.get("owner_id", "unknown"),
                                    "source": "websocket",
                                }
                            ],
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
            assert payload["owner_id"].startswith("ws:"), "owner_id should be namespaced"
            assert payload["source"] == payload["owner_id"]
            return httpx.Response(
                202,
                json={
                    "subscription_id": payload["subscription_id"],
                    "symbol": payload.get("symbol"),
                    "enable_dom": False,
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
                },
            )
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
async def test_coordinator_fetches_streams_when_missing() -> None:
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
                    streams={},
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
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "MNQ"
            assert body["source"] == body["owner_id"]
            return httpx.Response(
                202,
                json={
                    "subscription_id": "MNQ",
                    "symbol": body.get("symbol", "MNQ"),
                    "enable_dom": False,
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
                },
            )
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
    assert set(details.streams) == {"dom", "ticker", "bars"}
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
    streams_summary = ack_details.get("streams", {})
    assert streams_summary.get("dom", {}).get("enabled") is True
    assert streams_summary.get("ticker", {}).get("enabled") is True
    assert streams_summary.get("bars", {}).get("enabled") is True
    assert {
        "market.bar-MNQ",
        "market.dom-MNQ",
        "market.ticker-MNQ",
    } <= set(ack_details["topic_streams"].keys())

    await coordinator.release_client("client-x")
    assert calls["stop"] == 1
    assert calls["dom"] == 0
    assert calls["ticker"] == 0
    assert calls["bars"] == 0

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
            assert "dom_throttle_seconds" not in payload
            assert "ticker_throttle_seconds" not in payload
            assert "bar_throttle_seconds" not in payload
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
                    streams={},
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
            return httpx.Response(
                202,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "enable_dom": False,
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
                },
            )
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
async def test_ensure_templates_loaded_infers_enablement_from_subscribers() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/market/subscription":
            return httpx.Response(
                200,
                json=[
                    {
                        "subscription_id": "ES",
                        "symbol": "ES",
                        "enable": {"dom": False, "ticker": False, "bars": False},
                        "dom_subscribers": [
                            {
                                "stream": "market.dom",
                                "owner_id": "alpha",
                                "source": "fixture",
                                "reference_count": 1,
                            }
                        ],
                        "ticker_subscribers": [
                            {
                                "stream": "market.ticker",
                                "owner_id": "beta",
                                "source": "fixture",
                                "reference_count": 1,
                            }
                        ],
                        "bar_subscribers": [],
                    }
                ],
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)
    coordinator = MarketSubscriptionCoordinator(client)

    await coordinator.ensure_templates_loaded()

    template = coordinator._templates.get("ES")
    assert template is not None
    assert template.enable_dom is True
    assert template.enable_ticker is True
    assert template.enable_bars is False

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
                    streams={
                        "ticker": {
                            "enabled": True,
                            "subscribers": [
                                {
                                    "stream": "market.ticker",
                                    "owner_id": "fixture",
                                    "metadata": {
                                        "subscription_id": "AAPL",
                                        "symbol": "MNQ",
                                        "sec_type": "FUT",
                                        "last": 123.45,
                                    },
                                }
                            ],
                        },
                        "bars": {
                            "enabled": True,
                            "subscribers": [
                                {
                                    "stream": "market.bar",
                                    "owner_id": "fixture",
                                    "metadata": {
                                        "subscription_id": "AAPL",
                                        "symbol": "MNQ",
                                        "sec_type": "FUT",
                                        "open": 120.0,
                                        "high": 125.0,
                                        "low": 119.5,
                                        "close": 124.5,
                                        "volume": 1000.0,
                                    },
                                }
                            ],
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

    streams = response.streams or {}

    ticker_entry = streams.get("ticker")
    assert isinstance(ticker_entry, Mapping)
    ticker_subscribers = ticker_entry.get("subscribers") or []
    assert ticker_subscribers
    ticker_metadata = ticker_subscribers[0].get("metadata") or {}
    assert ticker_metadata["symbol"] == "AAPL"
    assert ticker_metadata["sec_type"] == "STK"

    bar_entry = streams.get("bars")
    assert isinstance(bar_entry, Mapping)
    bar_subscribers = bar_entry.get("subscribers") or []
    assert bar_subscribers
    bar_metadata = bar_subscribers[0].get("metadata") or {}
    assert bar_metadata["symbol"] == "AAPL"
    assert bar_metadata["sec_type"] == "STK"
    assert "historical_bars" not in bar_entry
    assert response.symbol_state is not None
    assert response.symbol_state.symbol == "AAPL"
    assert response.symbol_state.simplified == "AAPL"
    assert response.stop_allowed is True

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_start_subscription_caches_stream_activity_metadata() -> None:
    subscribers = [
        {
            "stream": "bars",
            "owner_id": "alpha",
            "source": "api",
            "reference_count": 1,
        }
    ]

    start_payload = build_subscription_start_payload(
        subscription_id="AAPL",
        symbol="AAPL",
        subscribers=subscribers,
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/market/subscription/start":
            return httpx.Response(200, json=start_payload)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    await client.start_subscription(
        MarketDataSubscriptionStartRequest(
            symbol="AAPL",
            enable_dom=True,
            enable_ticker=True,
            enable_bars=True,
            source="api",
        )
    )

    # Mutate the original payload to ensure cached values are independent copies.
    subscribers[0]["reference_count"] = 99

    cache_entry = client._subscription_cache["AAPL"]
    assert cache_entry["enable_dom"] is True
    assert cache_entry["enable_ticker"] is True
    assert cache_entry["enable_bars"] is True
    assert cache_entry["subscribers"][0]["reference_count"] == 1
    assert cache_entry["bar_subscribers"][0]["owner_id"] == "alpha"
    assert cache_entry["stop_allowed"] is True
    assert cache_entry["symbol"] == "AAPL"
    assert "streams" not in cache_entry
    assert "features" not in cache_entry
    assert "active_streams" not in cache_entry

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_stop_subscription_updates_cache_with_stream_markers() -> None:
    start_payload = build_subscription_start_payload(
        subscription_id="AAPL",
        symbol="AAPL",
        subscribers=[
            {
                "stream": "bars",
                "owner_id": "alpha",
                "source": "api",
                "reference_count": 1,
            }
        ],
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
    )

    stop_payload = {
        "subscription_id": "AAPL",
        "symbol": "AAPL",
        "enable_dom": False,
        "enable_ticker": True,
        "enable_bars": False,
        "subscribers": [
            {
                "owner_id": "alpha",
                "source": "api",
            }
        ],
        "ticker_subscribers": [
            {
                "owner_id": "alpha",
                "source": "api",
            }
        ],
        "stop_allowed": True,
        "status": "updated",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/market/subscription/start":
            return httpx.Response(200, json=start_payload)
        if request.url.path == "/market/subscription/stop":
            return httpx.Response(200, json=stop_payload)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    await client.start_subscription(
        MarketDataSubscriptionStartRequest(
            symbol="AAPL",
            enable_dom=True,
            enable_ticker=True,
            enable_bars=True,
            source="api",
        )
    )

    await client.stop_subscription(
        MarketDataSubscriptionStopRequest(
            subscription_id="AAPL",
            symbol="AAPL",
            owner_id="alpha",
            source="api",
            enable_dom=False,
            enable_ticker=True,
            enable_bars=False,
        )
    )

    cache_entry = client._subscription_cache["AAPL"]
    assert cache_entry["enable_dom"] is False
    assert cache_entry["enable_ticker"] is True
    assert cache_entry["enable_bars"] is False
    assert cache_entry["subscribers"][0]["owner_id"] == "alpha"
    assert cache_entry["subscribers"][0]["source"] == "api"
    assert cache_entry["ticker_subscribers"][0]["owner_id"] == "alpha"
    assert "streams" not in cache_entry
    assert "features" not in cache_entry
    assert "active_streams" not in cache_entry

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_stop_subscription_removes_cache_without_stream_snapshot() -> None:
    start_payload = build_subscription_start_payload(
        subscription_id="AAPL",
        symbol="AAPL",
        streams={
            "ticker": {
                "enabled": True,
                "subscribers": [
                    {
                        "stream": "market.ticker",
                        "owner_id": "fixture",
                        "source": "websocket",
                        "metadata": {"symbol": "AAPL", "last": 118.0},
                    }
                ],
            }
        },
    )

    stop_payload = {
        "subscription_id": "AAPL",
        "symbol": "AAPL",
        "enable_dom": False,
        "enable_ticker": False,
        "enable_bars": False,
        "subscribers": [],
        "dom_subscribers": [],
        "ticker_subscribers": [],
        "bar_subscribers": [],
        "status": "stopped",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/market/subscription/start":
            return httpx.Response(200, json=start_payload)
        if request.url.path == "/market/subscription/stop":
            return httpx.Response(200, json=stop_payload)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    await client.start_subscription(
        MarketDataSubscriptionStartRequest(
            symbol="AAPL",
            enable_ticker=True,
            source="api",
        )
    )
    assert "AAPL" in client._subscription_cache

    await client.stop_subscription(
        MarketDataSubscriptionStopRequest(
            subscription_id="AAPL",
            symbol="AAPL",
            owner_id="fixture",
            source="api",
            enable_dom=False,
            enable_ticker=False,
        )
    )

    assert "AAPL" not in client._subscription_cache

    await client.aclose()
