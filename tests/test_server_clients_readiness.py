import asyncio
from datetime import datetime, timezone

import pytest
import httpx

from ati_shared_sdk.common.orders import OrderSide
from src.orders.models import OrderSource
from src.server.account import AccountServiceClient, AccountServiceUnavailable
from src.server.market_data import (
    MarketDataServiceClient as ServerMarketDataServiceClient,
    MarketDataSubscriptionConfig,
    MarketDataServiceUnavailable,
)
from src.server.orders import OrderServiceClient, OrderServiceUnavailable
from src.server.simulation import (
    SimulationServiceClient,
    SimulationServiceResponseError,
    SimulationServiceUnavailable,
)
from src.strategy.orders_client import (
    AsyncOrdersClient,
    OrderSubmissionRequest,
    OrdersClientUnavailable,
)


@pytest.mark.asyncio
async def test_account_client_waits_until_health_ready_before_request() -> None:
    health_attempts = 0
    subscribe_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, subscribe_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            status = "degraded" if health_attempts == 1 else "ok"
            return httpx.Response(200, json={"status": status})
        if request.url.path == "/account/subscribe":
            subscribe_attempts += 1
            return httpx.Response(200, json={"status": "subscribed", "subscriptions": 1})
        return httpx.Response(404, json={"detail": "not found"})

    client = AccountServiceClient(
        "http://account-service:8100",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.subscribe()

    assert result.status == "subscribed"
    assert health_attempts >= 2
    assert subscribe_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_waits_until_health_ready_before_request() -> None:
    health_attempts = 0
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, request_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            status = "degraded" if health_attempts == 1 else "ok"
            return httpx.Response(200, json={"status": status})
        if request.url.path == "/trade_logs":
            request_attempts += 1
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.list_trade_logs()

    assert isinstance(result, dict)
    assert health_attempts >= 2
    assert request_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_pnl_calendar_overview_skips_readiness_probe() -> None:
    health_attempts = 0
    request_attempts = 0
    resolver_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, request_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            return httpx.Response(200, json={"status": "degraded"})
        if request.url.path == "/orders/pnl-calendar/overview":
            request_attempts += 1
            return httpx.Response(200, json={"trades": [], "days": []})
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    async def _resolver() -> str:
        nonlocal resolver_attempts
        resolver_attempts += 1
        return "http://orders-service:8101"

    client.set_base_url_resolver(_resolver)

    result = await client.get_pnl_calendar_overview({"month_anchor": "2026-06-01"})

    assert result == {"trades": [], "days": []}
    assert health_attempts == 0
    assert request_attempts == 1
    assert resolver_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_coalesces_parallel_base_url_resolution() -> None:
    request_attempts = 0
    resolver_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_attempts
        if request.url.path == "/orders/pnl-calendar/overview":
            request_attempts += 1
            return httpx.Response(200, json={"trades": [], "days": []})
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    async def _resolver() -> str:
        nonlocal resolver_attempts
        resolver_attempts += 1
        await asyncio.sleep(0.01)
        return "http://orders-service:8101"

    client.set_base_url_resolver(_resolver)

    await asyncio.gather(
        *[
            client.get_pnl_calendar_overview({"month_anchor": "2026-06-01"})
            for _ in range(7)
        ]
    )

    assert request_attempts == 7
    assert resolver_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_is_ready_returns_true_when_health_ok() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    ready = await client.is_ready()

    assert ready is True
    await client.aclose()


@pytest.mark.asyncio
async def test_account_client_raises_when_health_never_ready() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        return httpx.Response(200, json={"status": "subscribed", "subscriptions": 1})

    client = AccountServiceClient(
        "http://account-service:8100",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=0.2,
    )

    with pytest.raises(AccountServiceUnavailable):
        await client.subscribe()
    await client.aclose()


@pytest.mark.asyncio
async def test_account_client_retries_when_readiness_temporarily_unavailable() -> None:
    wait_attempts = 0

    async def _flaky_wait_until_ready() -> None:
        nonlocal wait_attempts
        wait_attempts += 1
        if wait_attempts == 1:
            raise AccountServiceUnavailable("Account service is not ready")

    async def _fake_send_request(
        *,
        method: str,
        path: str,
        params=None,
        json=None,
        headers=None,
    ) -> httpx.Response:
        request = httpx.Request(method, f"http://account-service:8100{path}")
        return httpx.Response(
            200,
            json={"status": "subscribed", "subscriptions": 1},
            request=request,
        )

    client = AccountServiceClient(
        "http://account-service:8100",
        retry_backoff=0.0,
        retry_max_backoff=0.0,
    )
    client._wait_until_ready = _flaky_wait_until_ready  # type: ignore[method-assign]
    client._send_request = _fake_send_request  # type: ignore[method-assign]

    result = await client.subscribe()

    assert result.status == "subscribed"
    assert wait_attempts == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_raises_when_health_never_ready() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        return httpx.Response(200, json={"items": []})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=0.2,
    )

    with pytest.raises(OrderServiceUnavailable):
        await client.list_trade_logs()
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_retries_get_requests_after_transport_error() -> None:
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/trade_logs":
            request_attempts += 1
            if request_attempts == 1:
                raise httpx.ReadError("connection dropped", request=request)
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        retry_attempts=2,
        retry_backoff=0.0,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.list_trade_logs()

    assert isinstance(result, dict)
    assert request_attempts == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_does_not_retry_submit_after_transport_error() -> None:
    submit_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/orders":
            submit_attempts += 1
            raise httpx.ReadError("connection dropped", request=request)
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        retry_attempts=2,
        retry_backoff=0.0,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    with pytest.raises(OrderServiceUnavailable):
        await client.submit_order(
            {
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 1,
                "order_type": "LMT",
                "limit_price": 24640,
            }
        )

    assert submit_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_orders_client_recovers_submitted_order_after_transport_error() -> None:
    submit_attempts = 0
    lookup_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts, lookup_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/orders" and request.method == "POST":
            submit_attempts += 1
            raise httpx.ReadTimeout("submit response timed out", request=request)
        if request.url.path == "/orders" and request.method == "GET":
            lookup_attempts += 1
            if request.url.params.get("command_id") == "req-submit-1":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": 41,
                                "symbol": "MNQ",
                                "status": "Submitted",
                                "side": "BUY",
                                "quantity": 1,
                                "order_type": "LMT",
                            }
                        ],
                        "total": 1,
                        "page": 1,
                        "page_size": 1,
                        "has_next": False,
                    },
                )
            return httpx.Response(
                200,
                json={"items": [], "total": 0, "page": 1, "page_size": 1, "has_next": False},
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = OrderServiceClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        retry_attempts=2,
        retry_backoff=0.0,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.submit_order(
        {
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "order_type": "LMT",
            "limit_price": 24640,
            "command_id": "req-submit-1",
        }
    )

    assert result.id == 41
    assert result.symbol == "MNQ"
    assert submit_attempts == 1
    assert lookup_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_strategy_async_orders_client_recovers_submitted_order_after_transport_error() -> None:
    submit_attempts = 0
    lookup_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts, lookup_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/orders" and request.method == "POST":
            submit_attempts += 1
            raise httpx.ReadTimeout("submit response timed out", request=request)
        if request.url.path == "/orders" and request.method == "GET":
            lookup_attempts += 1
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 77,
                            "command_id": "risk:M2K:abc123",
                            "symbol": "M2K",
                            "status": "Submitted",
                            "side": "SELL",
                            "quantity": 1,
                            "order_type": "MKT",
                        }
                    ],
                    "total": 1,
                    "page": 1,
                    "page_size": 1,
                    "has_next": False,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = AsyncOrdersClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.submit_order(
        OrderSubmissionRequest(
            symbol="M2K",
            side=OrderSide.SELL,
            quantity=1,
            order_source=OrderSource.RISK,
            sec_type="FUT",
            command_id="risk:M2K:abc123",
        )
    )

    assert result["id"] == 77
    assert submit_attempts == 1
    assert lookup_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_strategy_async_orders_client_raises_when_submit_cannot_be_recovered() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/orders" and request.method == "POST":
            raise httpx.ReadTimeout("submit response timed out", request=request)
        if request.url.path == "/orders" and request.method == "GET":
            return httpx.Response(
                200,
                json={"items": [], "total": 0, "page": 1, "page_size": 1, "has_next": False},
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = AsyncOrdersClient(
        "http://orders-service:8101",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    with pytest.raises(OrdersClientUnavailable):
        await client.submit_order(
            OrderSubmissionRequest(
                symbol="M2K",
                side=OrderSide.SELL,
                quantity=1,
                order_source=OrderSource.RISK,
                sec_type="FUT",
                command_id="risk:M2K:missing",
            )
        )
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_does_not_gate_known_endpoint_on_health_probe() -> None:
    health_attempts = 0
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, request_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            status = "starting" if health_attempts == 1 else "ok"
            return httpx.Response(200, json={"status": status})
        if request.url.path == "/market/subscription":
            request_attempts += 1
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    result = await client.list_subscriptions()

    assert isinstance(result, list)
    assert health_attempts == 0
    assert request_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_is_ready_returns_true_when_health_ok() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    ready = await client.is_ready()

    assert ready is True
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_proceeds_when_health_probe_never_ready() -> None:
    health_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            return httpx.Response(200, json={"status": "critical"})
        return httpx.Response(200, json=[])

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=0.2,
    )

    subscriptions = await client.list_subscriptions()
    assert subscriptions == []
    assert health_attempts == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_retries_get_after_transport_error() -> None:
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/subscription":
            request_attempts += 1
            if request_attempts == 1:
                raise httpx.ReadError("connection dropped", request=request)
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        retry_attempts=2,
        retry_backoff=0.0,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    subscriptions = await client.list_subscriptions()

    assert subscriptions == []
    assert request_attempts == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_does_not_retry_post_after_transport_error() -> None:
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/subscription/resubscribe":
            request_attempts += 1
            raise httpx.ReadError("connection dropped", request=request)
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        retry_attempts=2,
        retry_backoff=0.0,
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    with pytest.raises(MarketDataServiceUnavailable):
        await client.resubscribe_all()

    assert request_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_accepts_degraded_health_status() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    ready = await client.is_ready()

    assert ready is True
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_treats_http_503_degraded_as_not_ready() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(503, json={"status": "degraded"})
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=0.2,
    )

    ready = await client.is_ready()

    assert ready is False
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_fetch_latest_dom_uses_symbol() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/dom/latest":
            assert request.url.params.get("symbol") == "MNQ"
            assert request.url.params.get("ensure_snapshot") == "false"
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "subscription_id": "MNQ",
                    "symbol": "MNQ",
                    "depth": 1,
                    "bids": [{"price": 1.0, "size": 1.0}],
                    "asks": [{"price": 1.5, "size": 1.0}],
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    payload = await client.fetch_latest_dom("MNQ", ensure_snapshot=False)
    assert payload.subscription_id == "MNQ"
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_fetch_latest_bar_forwards_timeframe_qualifiers() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/bar/latest":
            assert request.url.params.get("symbol") == "SPY"
            assert request.url.params.get("timeframe") == "bar_5m"
            assert request.url.params.get("sec_type") == "STK"
            assert request.url.params.get("exchange") == "SMART"
            assert request.url.params.get("currency") == "USD"
            assert request.url.params.get("local_symbol") == "SPY"
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "subscription_id": "SPY|bar_5m",
                    "symbol": "SPY",
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": 1.0,
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    payload = await client.fetch_latest_bar(
        "SPY",
        timeframe="bar_5m",
        sec_type="STK",
        exchange="SMART",
        currency="USD",
        local_symbol="SPY",
    )
    assert payload.subscription_id == "SPY|bar_5m"
    await client.aclose()


@pytest.mark.asyncio
async def test_server_market_data_client_fetch_latest_price_forwards_refresh_and_provenance() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/price/latest":
            assert request.url.params.get("symbol") == "MNQ"
            assert request.url.params.get("snapshot") == "true"
            assert request.url.params.get("force_refresh") == "true"
            return httpx.Response(
                200,
                json={
                    "price": 30624.25,
                    "price_source": "bar_close_5s",
                    "timestamp": "2026-09-04T10:05:00Z",
                    "observed_at": "2026-09-04T10:05:01Z",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = ServerMarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    payload = await client.fetch_latest_price("MNQ", force_refresh=True)
    assert payload.price == 30624.25
    assert payload.price_source == "bar_close_5s"
    assert payload.timestamp == datetime(2026, 9, 4, 10, 5, tzinfo=timezone.utc)
    assert payload.observed_at == datetime(2026, 9, 4, 10, 5, 1, tzinfo=timezone.utc)
    await client.aclose()


def test_server_market_data_client_normalize_base_url_strips_api_suffix() -> None:
    normalized = ServerMarketDataServiceClient._normalize_base_url(
        "http://market-data-service:8102/api"
    )
    assert normalized == "http://market-data-service:8102/"


def test_server_market_data_subscription_config_infers_timeframe_from_bar_subscribers() -> None:
    config = MarketDataSubscriptionConfig.model_validate(
        {
            "symbol": "MNQ",
            "enable_bars": True,
            "bar_subscribers": [
                {
                    "owner_id": "strategy-service",
                    "source": "5Momentum",
                    "timeframe": "bar_1m",
                }
            ],
        }
    )

    assert config.timeframe == "bar_1m"


def test_server_market_data_subscription_config_preserves_latest_price_subscribers() -> None:
    config = MarketDataSubscriptionConfig.model_validate(
        {
            "symbol": "MNQ",
            "enable_latest_price": True,
            "latest_price_subscribers": [
                {
                    "owner_id": "risk-service",
                    "source": "risk-service",
                    "stream": "latest_price",
                }
            ],
        }
    )

    assert config.enable_latest_price is True
    assert len(config.latest_price_subscribers) == 1
    assert config.latest_price_subscribers[0].stream == "latest_price"


@pytest.mark.asyncio
async def test_simulation_client_waits_until_health_ready_before_request() -> None:
    health_attempts = 0
    request_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, request_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            status = "degraded" if health_attempts == 1 else "ok"
            return httpx.Response(200, json={"status": status})
        if request.url.path == "/sim/templates":
            request_attempts += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "template_id": "default",
                        "name": "default",
                        "enabled": True,
                        "config": {},
                    }
                ],
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = SimulationServiceClient(
        "http://simulation-service:8111",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    templates = await client.list_templates()

    assert len(templates) == 1
    assert health_attempts >= 2
    assert request_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_simulation_client_is_ready_returns_true_when_health_ok() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, json={"detail": "not found"})

    client = SimulationServiceClient(
        "http://simulation-service:8111",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    ready = await client.is_ready()

    assert ready is True
    await client.aclose()


@pytest.mark.asyncio
async def test_simulation_client_raises_when_health_never_ready() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "degraded"})
        return httpx.Response(200, json=[])

    client = SimulationServiceClient(
        "http://simulation-service:8111",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=0.2,
    )

    with pytest.raises(SimulationServiceUnavailable):
        await client.list_templates()
    await client.aclose()


@pytest.mark.asyncio
async def test_simulation_client_preserves_stacktrace_payload_from_upstream() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/sim/templates":
            return httpx.Response(
                500,
                json={
                    "detail": "Simulation service returned an error",
                    "stacktrace": "Traceback (most recent call last): ...",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = SimulationServiceClient(
        "http://simulation-service:8111",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )

    with pytest.raises(SimulationServiceResponseError) as exc_info:
        await client.list_templates()

    error = exc_info.value
    assert error.status_code == 500
    assert isinstance(error.detail, dict)
    assert error.detail.get("message") == "Simulation service returned an error"
    assert error.detail.get("stacktrace") == "Traceback (most recent call last): ..."
    await client.aclose()
