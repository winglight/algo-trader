import httpx
import pytest

from src.orders.models import OrderSide
from src.strategy.orders_client import (
    AsyncOrdersClient,
    OrderSubmissionRequest,
    OrdersClientUnavailable,
)


@pytest.mark.anyio
async def test_orders_client_retries_after_timeout_refreshes_base_url() -> None:
    requests: list[httpx.URL] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if request.url.host == "orders-timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, json={"order": {"id": "order-123", "status": "submitted"}})

    transport = httpx.MockTransport(handler)

    resolutions = {"count": 0}
    urls = ["http://orders-timeout", "http://orders-success"]

    async def resolver() -> str:
        index = min(resolutions["count"], len(urls) - 1)
        resolutions["count"] += 1
        return urls[index]

    client = AsyncOrdersClient(
        "http://orders-initial",
        timeout=0.1,
        transport=transport,
        base_url_resolver=resolver,
        max_retries=1,
        retry_backoff=0.0,
    )

    submission = OrderSubmissionRequest(symbol="MES", side=OrderSide.SELL, quantity=1.0)
    record = await client.submit_order(submission)

    assert record["id"] == "order-123"
    assert [url.host for url in requests] == ["orders-timeout", "orders-success"]

    await client.aclose()


@pytest.mark.anyio
async def test_orders_client_raises_after_retries_exhausted() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - mock raises
        raise httpx.ReadTimeout("timeout", request=request)

    transport = httpx.MockTransport(handler)

    client = AsyncOrdersClient(
        "http://orders",
        timeout=0.1,
        transport=transport,
        max_retries=0,
        retry_backoff=0.0,
    )

    submission = OrderSubmissionRequest(symbol="ES", side=OrderSide.BUY, quantity=1.0)

    with pytest.raises(OrdersClientUnavailable):
        await client.submit_order(submission)

    await client.aclose()
