import httpx
import pytest

from src.server.discovery import (
    ServiceEndpointResolver,
    ServiceInstance,
    build_service_url,
    normalize_service_url,
)
from src.strategy.orders_client import AsyncOrdersClient, OrderSubmissionRequest
from src.orders.models import OrderSide
from src.server.market_data import MarketDataServiceClient


def test_build_service_url_prefers_metadata_path() -> None:
    instance = ServiceInstance(
        name="orders",
        url="http://registry:9000",
        metadata={"rest_base_url": "/api/orders", "endpoint": "http://override"},
    )

    url = build_service_url(instance)
    assert url == "http://override"

    instance.metadata["rest_base_url"] = "/api/orders"
    instance.metadata.pop("endpoint")

    url = build_service_url(instance)
    assert url == "http://registry:9000/api/orders"


def test_normalize_service_url_adds_default_scheme() -> None:
    assert normalize_service_url("market-data:8102") == "http://market-data:8102"


def test_normalize_service_url_strips_slash_and_whitespace() -> None:
    assert (
        normalize_service_url("  https://example.com/service/  ")
        == "https://example.com/service"
    )


@pytest.mark.anyio("asyncio")
async def test_orders_client_refreshes_when_discovery_updates() -> None:
    requests: list[httpx.URL] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        return httpx.Response(200, json={"order": {}})

    transport = httpx.MockTransport(handler)

    class _DummyDiscovery:
        def __init__(self, url: str) -> None:
            self.url = url

        async def get_service(self, name: str) -> ServiceInstance:
            return ServiceInstance(name=name, url=self.url)

    discovery = _DummyDiscovery("http://orders-initial:8101")
    resolver = ServiceEndpointResolver(
        discovery,
        "orders",
        default_url="http://fallback:8101",
        refresh_interval=0.0,
    )
    client = AsyncOrdersClient(
        "http://fallback:8101",
        timeout=0.1,
        transport=transport,
        base_url_resolver=resolver.resolve,
    )

    submission = OrderSubmissionRequest(symbol="AAPL", side=OrderSide.BUY, quantity=1)
    await client.submit_order(submission)
    assert requests[0].host == "orders-initial"

    discovery.url = "http://orders-updated:8101"
    await client.submit_order(submission)
    assert requests[1].host == "orders-updated"

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_market_data_client_refreshes_when_discovery_updates() -> None:
    requests: list[httpx.URL] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if request.url.path == "/market/subscription":
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "subscription_id": "sub-1",
                "symbol": "ES",
                "sec_type": "FUT",
            },
        )

    transport = httpx.MockTransport(handler)

    class _DummyDiscovery:
        def __init__(self, url: str) -> None:
            self.url = url

        async def get_service(self, name: str) -> ServiceInstance:
            return ServiceInstance(name=name, url=self.url)

    discovery = _DummyDiscovery("http://market-initial:8102")
    resolver = ServiceEndpointResolver(
        discovery,
        "market-data",
        default_url="http://fallback:8102",
        refresh_interval=0.0,
    )
    client = MarketDataServiceClient(
        "http://fallback:8102",
        transport=transport,
        base_url_resolver=resolver.resolve,
    )

    await client.list_subscriptions()
    assert requests[0].host == "market-initial"
    assert client.base_url == "http://market-initial:8102"

    discovery.url = "http://market-updated:8102"
    await client.list_subscriptions()
    assert requests[1].host == "market-updated"
    assert client.base_url == "http://market-updated:8102"

    await client.aclose()
