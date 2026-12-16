from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.license_state import LocalLicenseManager
from tests.license_redis import make_license_manager
from src.server.market_data import (
    MarketDataServiceClient,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
)
from src.server.market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionRecord,
)
from src.server.routes import market as market_routes
from src.server.routes.websocket import _build_subscription_ack


class _FakeMarketDataClient:
    def __init__(self) -> None:
        self.last_request = None
        self.start_requests = []
        self.stop_requests = []
        self.subscription_templates: list[MarketDataSubscriptionConfig] = []
        self.extra_start_latest_price_subscribers = []

    async def list_subscriptions(self) -> list[MarketDataSubscriptionConfig]:
        return self.subscription_templates

    async def start_subscription(self, request):  # type: ignore[no-untyped-def]
        self.last_request = request
        self.start_requests.append(request)
        subscribers = []
        latest_price_subscribers = []
        bar_subscribers = []
        if request.enable_latest_price:
            latest_price_subscribers.append(
                {
                    "owner_id": request.owner_id,
                    "source": request.source,
                    "stream": "latest_price",
                }
            )
            latest_price_subscribers.extend(self.extra_start_latest_price_subscribers)
            subscribers.extend(latest_price_subscribers)
        if request.enable_bars:
            bar_subscribers.append(
                {
                    "owner_id": request.owner_id,
                    "source": request.source,
                    "stream": "bars",
                    "timeframe": request.bar_timeframe,
                }
            )
            subscribers.extend(bar_subscribers)
        return MarketDataSubscriptionResponse.model_validate(
            {
                "status": "started",
                "subscription_id": "sub-mnq",
                "symbol": "MNQ",
                "enable_dom": request.enable_dom,
                "enable_ticker": request.enable_ticker,
                "enable_latest_price": request.enable_latest_price,
                "enable_bars": request.enable_bars,
                "subscribers": subscribers,
                "latest_price_subscribers": latest_price_subscribers,
                "bar_subscribers": bar_subscribers,
            }
        )

    async def stop_subscription(self, request):  # type: ignore[no-untyped-def]
        self.stop_requests.append(request)
        return MarketDataSubscriptionResponse.model_validate(
            {
                "status": "stopped",
                "subscription_id": request.subscription_id,
                "symbol": request.symbol,
                "enable_dom": False,
                "enable_ticker": False,
                "enable_latest_price": False,
                "enable_bars": False,
                "subscribers": [],
                "latest_price_subscribers": [],
            }
        )


class _FakeLatestPriceClient:
    def __init__(self) -> None:
        self.symbols: list[str] = []

    async def fetch_latest_price(self, symbol: str):  # type: ignore[no-untyped-def]
        self.symbols.append(symbol)
        return {
            "status": "ok",
            "subscription_id": symbol,
            "symbol": symbol,
            "price": 30624.25,
            "last": 30624.25,
            "close": 30624.25,
            "metadata": {"subscriptions": [{"subscription_id": symbol}]},
            "subscriptions": [{"subscription_id": symbol}],
            "timestamp": "2026-06-22T01:13:09Z",
        }


def _license_manager_with_market_data(tmp_path) -> LocalLicenseManager:
    manager = make_license_manager(str(tmp_path))
    state = manager.load_state()
    state["license_state"] = "active"
    state["allowed_services"] = ["market_data"]
    now = datetime.now(timezone.utc)
    state["runtime_lease"] = {
        "expires_at": (now + timedelta(hours=1)).isoformat(),
        "offline_hard_deadline_at": (now + timedelta(days=1)).isoformat(),
    }
    manager.save_state(state)
    return manager


def test_gateway_latest_price_route_exposes_market_data_service_path(tmp_path) -> None:
    app = FastAPI()
    client = _FakeLatestPriceClient()
    app.state.auth_optional = True
    app.state.market_data_client = client
    app.state.license_manager = _license_manager_with_market_data(tmp_path)
    app.include_router(market_routes.router)

    with TestClient(app) as http:
        response = http.get("/market/price/latest?symbol=MNQ")

    assert response.status_code == 200
    payload = response.json()
    assert payload["price"] == 30624.25
    # Read-only responses may grow with optional market-data metadata without
    # breaking existing consumers; the price field remains the contract core.
    assert {"price"}.issubset(payload)
    assert client.symbols == ["MNQ"]


def test_gateway_preserves_exact_latest_price_subscription(tmp_path) -> None:
    class SubscribedPriceClient(MarketDataServiceClient):
        async def _request(self, method, path, *, params):
            assert method == "GET" and path == "/market/price/latest"
            assert params == dict(subscription_id="MNQ", snapshot="false", force_refresh="false", include_identity="true")
            return dict(subscription_id="MNQ", symbol="MNQ", contract_id=42, local_symbol="MNQZ6",
                        price=30624.25, price_source="bar_close_5s", timestamp="2026-06-22T01:13:09Z")

    app = FastAPI()
    app.state.auth_optional = True
    app.state.market_data_client = SubscribedPriceClient("http://market-data")
    app.state.license_manager = _license_manager_with_market_data(tmp_path)
    app.include_router(market_routes.router)

    with TestClient(app) as http:
        response = http.get("/market/price/latest?subscription_id=MNQ")
    assert response.status_code == 200
    body = response.json()
    assert (body["subscription_id"], body["contract_id"], body["local_symbol"]) == ("MNQ", 42, "MNQZ6")
    assert body["price_source"] == "bar_close_5s"


@pytest.mark.asyncio
async def test_websocket_market_subscription_preserves_latest_price_stream() -> None:
    client = _FakeMarketDataClient()
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    details = await coordinator.subscribe(
        "client-1",
        symbol="MNQ",
        timeframe=None,
        topics=["market.price.latest-MNQ"],
    )

    assert details is not None
    assert client.last_request is not None
    assert client.last_request.enable_latest_price is True
    assert client.last_request.enable_ticker is False
    assert details.record.enable_latest_price is True
    assert details.record.latest_price_stream_enabled is True
    assert details.streams["latest_price"]["enabled"] is True

    ack = _build_subscription_ack(details)
    assert ack["enable_latest_price"] is True
    assert ack["topic_streams"]["market.price.latest-MNQ"]["stream_type"] == "latest_price"
    assert ack["streams"]["latest_price"]["enabled"] is True


@pytest.mark.asyncio
async def test_duplicate_websocket_market_subscribe_is_released_once() -> None:
    client = _FakeMarketDataClient()
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    first = await coordinator.subscribe(
        "client-1",
        symbol="MNQ",
        timeframe=None,
        topics=["market.price.latest-MNQ"],
    )
    duplicate = await coordinator.subscribe(
        "client-1",
        symbol="MNQ",
        timeframe=None,
        topics=["market.price.latest-MNQ"],
    )

    assert first is not None
    assert duplicate is not None
    assert len(client.start_requests) == 1
    assert duplicate.record.ref_count == 1
    assert duplicate.record.owners["ws:client-1"].reference_count == 1

    await coordinator.release_client("client-1")

    assert len(client.stop_requests) == 1
    # The shared request model canonicalizes symbol-only stream identifiers.
    assert client.stop_requests[0].subscription_id == "MNQ"
    assert await coordinator.get_subscription_record("sub-mnq") is None


@pytest.mark.asyncio
async def test_websocket_market_subscription_ping_refreshes_downstream_owner_lease() -> None:
    client = _FakeMarketDataClient()
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    details = await coordinator.subscribe(
        "client-1",
        symbol="MNQ",
        timeframe=None,
        topics=["market.price.latest-MNQ"],
    )

    assert details is not None
    assert len(client.start_requests) == 1

    await coordinator.refresh_client_lease("client-1")

    assert len(client.start_requests) == 2
    refresh = client.start_requests[-1]
    assert refresh.subscription_id == "sub-mnq"
    assert refresh.owner_id == "ws:client-1"
    assert refresh.source == "ws:client-1"
    assert refresh.enable_latest_price is True
    assert refresh.enable_ticker is False


@pytest.mark.asyncio
async def test_websocket_bar_subscription_release_includes_timeframe() -> None:
    client = _FakeMarketDataClient()
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    details = await coordinator.subscribe(
        "client-1",
        symbol="MNQ",
        timeframe="5m",
        topics=["market.bar-MNQ"],
    )

    assert details is not None
    assert client.last_request.bar_timeframe == "bar_5m"
    assert details.record.timeframe == "bar_5m"

    await coordinator.release_client("client-1")

    assert len(client.stop_requests) == 1
    request = client.stop_requests[0]
    assert request.subscription_id == "MNQ|bar_5m"
    assert request.owner_id == "ws:client-1"
    assert request.source == "ws:client-1"
    assert request.bar_timeframe == "bar_5m"
    assert request.enable_bars is False


@pytest.mark.asyncio
async def test_preload_releases_stale_websocket_latest_price_subscribers() -> None:
    client = _FakeMarketDataClient()
    client.subscription_templates = [
        MarketDataSubscriptionConfig.model_validate(
            {
                "subscription_id": "MNQ",
                "symbol": "MNQ",
                "enable_latest_price": True,
                "latest_price_subscribers": [
                    {
                        "owner_id": "ws:stale-client",
                        "source": "frontend",
                        "stream": "latest_price",
                    },
                    {
                        "owner_id": "risk-service",
                        "source": "risk-service",
                        "stream": "latest_price",
                    },
                ],
            }
        )
    ]
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    await coordinator.ensure_templates_loaded()

    assert len(client.stop_requests) == 1
    request = client.stop_requests[0]
    assert request.subscription_id == "MNQ"
    assert request.owner_id == "ws:stale-client"
    assert request.source == "frontend"
    assert request.enable_latest_price is False


@pytest.mark.asyncio
async def test_subscribe_releases_orphaned_websocket_latest_price_subscribers() -> None:
    client = _FakeMarketDataClient()
    client.extra_start_latest_price_subscribers = [
        {
            "owner_id": "ws:old-client",
            "source": "ws:old-client",
            "stream": "latest_price",
        }
    ]
    coordinator = MarketSubscriptionCoordinator(
        client, default_contracts={"MNQ": {"sec_type": "FUT"}}
    )

    details = await coordinator.subscribe(
        "new-client",
        symbol="MNQ",
        timeframe=None,
        topics=["market.price.latest-MNQ"],
    )

    assert details is not None
    assert len(client.stop_requests) == 1
    request = client.stop_requests[0]
    assert request.subscription_id == "sub-mnq"
    assert request.owner_id == "ws:old-client"
    assert request.source == "ws:old-client"
    assert request.enable_latest_price is False
    latest_price_owners = {
        item["owner_id"] for item in details.streams["latest_price"]["subscribers"]
    }
    assert latest_price_owners == {"ws:new-client"}


def test_subscription_record_payload_includes_latest_price_stream() -> None:
    record = SubscriptionRecord(
        subscription_id="sub-spy",
        symbol="SPY",
        timeframe=None,
        enable_dom=False,
        enable_ticker=False,
        enable_latest_price=True,
        enable_bars=False,
        sec_type="STK",
        exchange="SMART",
        currency="USD",
        local_symbol="SPY",
        started_at=datetime.now(timezone.utc),
        latest_price_stream_enabled=True,
        latest_price_subscribers=[
            {"owner_id": "risk-service", "source": "risk-service", "stream": "latest_price"}
        ],
    )

    payload = record.to_payload()

    assert payload["enable_latest_price"] is True
    assert payload["streams"]["latest_price"]["enabled"] is True
    assert payload["streams"]["latest_price"]["subscribers"][0]["stream"] == "latest_price"
