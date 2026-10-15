import pytest
import httpx

from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceClient,
    MarketDataSubscriptionConfig,
)
from src.market_data.config import load_market_data_settings
from src.market_data.service import MarketDataService


@pytest.mark.asyncio
async def test_shared_market_data_client_does_not_gate_known_endpoint_on_health_probe() -> None:
    health_attempts = 0
    subscription_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal health_attempts, subscription_attempts
        if request.url.path == "/healthz":
            health_attempts += 1
            return httpx.Response(503, json={"status": "critical"})
        if request.url.path == "/market/subscription":
            subscription_attempts += 1
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": "not found"})

    client = MarketDataServiceClient(
        "http://market-data-service:8102",
        transport=httpx.MockTransport(_handler),
    )

    assert await client.list_subscriptions() == []
    assert health_attempts == 0
    assert subscription_attempts == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_get_scanner_parameters_uses_modern_client_api() -> None:
    class _Client:
        async def request_scanner_parameters(self) -> str:
            return "<xml>ok</xml>"

    service = MarketDataService(load_market_data_settings())
    service._ib_client = _Client()

    result = await service.get_scanner_parameters()

    assert result == "<xml>ok</xml>"


@pytest.mark.asyncio
async def test_run_scanner_uses_modern_client_api_with_normalized_filters() -> None:
    captured: dict[str, object] = {}

    class _Client:
        async def request_scanner_data(
            self,
            subscription,
            *,
            tag_filters=None,
            stream_seconds=None,
        ):
            captured["subscription"] = subscription
            captured["tag_filters"] = tag_filters
            _ = stream_seconds
            return [{"symbol": "AAPL"}]

    service = MarketDataService(load_market_data_settings())
    service._ib_client = _Client()

    result = await service.run_scanner(
        {"instrument": "STK", "locationCode": "STK.US.MAJOR"},
        filter_options=[
            {"tag": "priceAbove", "value": 1},
            {"tag": "", "value": 100},
            {"tag": "volumeAbove", "value": None},
        ],
    )

    assert result == [{"symbol": "AAPL"}]
    assert captured["subscription"] == {"instrument": "STK", "locationCode": "STK.US.MAJOR"}
    assert captured["tag_filters"] == [{"tag": "priceAbove", "value": 1}]


@pytest.mark.asyncio
async def test_market_data_client_get_scanner_parameters_accepts_scalar_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/scanner/parameters"
        assert kwargs.get("expect_mapping") is False
        return "<xml>ok</xml>"

    monkeypatch.setattr(client, "_request", _fake_request)

    result = await client.get_scanner_parameters()

    assert result == "<xml>ok</xml>"


@pytest.mark.asyncio
async def test_market_data_client_run_scanner_accepts_list_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "POST"
        assert path == "/market/scanner/run"
        assert kwargs.get("expect_mapping") is False
        return [{"symbol": "AAPL"}]

    monkeypatch.setattr(client, "_request", _fake_request)

    result = await client.run_scanner({"instrument": "STK"})

    assert result == [{"symbol": "AAPL"}]


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_ticker_uses_symbol_for_plain_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/ticker/latest"
        assert kwargs.get("params") == {"symbol": "MES"}
        return {"symbol": "MES"}

    monkeypatch.setattr(client, "_request", _fake_request)

    result = await client.fetch_latest_ticker("MES")

    assert result.symbol == "MES"
    assert result.subscription_id == "MES"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_ticker_uses_subscription_id_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/ticker/latest"
        assert kwargs.get("params") == {"subscription_id": "M2K"}
        return {"symbol": "M2K", "subscription_id": "M2K"}

    monkeypatch.setattr(client, "_request", _fake_request)

    result = await client.fetch_latest_ticker("M2K", subscription_id="M2K")

    assert result.symbol == "M2K"
    assert result.subscription_id == "M2K"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_ticker_uses_symbol_for_composite_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/ticker/latest"
        assert kwargs.get("params") == {"symbol": "MNQ|FUT|CME"}
        return {"symbol": "MNQ", "subscription_id": "MNQ|FUT|CME"}

    monkeypatch.setattr(client, "_request", _fake_request)

    result = await client.fetch_latest_ticker("MNQ|FUT|CME")

    assert result.symbol == "MNQ"
    assert result.subscription_id == "MNQ|FUT|CME"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_dom_uses_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/dom/latest"
        assert kwargs.get("params") == {
            "symbol": "MNQ",
            "ensure_snapshot": "false",
        }
        return {
            "status": "ok",
            "subscription_id": "MNQ",
            "symbol": "MNQ",
            "depth": 1,
            "bids": [{"price": 1.0, "size": 1.0}],
            "asks": [{"price": 1.5, "size": 1.0}],
        }

    monkeypatch.setattr(client, "_request", _fake_request)
    result = await client.fetch_latest_dom("MNQ", ensure_snapshot=False)
    assert result.subscription_id == "MNQ"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_dom_uses_subscription_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/dom/latest"
        assert kwargs.get("params") == {
            "subscription_id": "M2K|bar_5m",
            "ensure_snapshot": "true",
        }
        return {
            "status": "ok",
            "subscription_id": "M2K|bar_5m",
            "symbol": "M2K",
            "depth": 1,
            "bids": [{"price": 1.0, "size": 1.0}],
            "asks": [{"price": 1.5, "size": 1.0}],
        }

    monkeypatch.setattr(client, "_request", _fake_request)
    result = await client.fetch_latest_dom(
        "M2K|bar_5m",
        subscription_id="M2K|bar_5m",
    )
    assert result.subscription_id == "M2K|bar_5m"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_bar_uses_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/bar/latest"
        assert kwargs.get("params") == {"symbol": "MNQ", "force_refresh": "false"}
        return {
            "status": "ok",
            "subscription_id": "MNQ",
            "symbol": "MNQ",
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        }

    monkeypatch.setattr(client, "_request", _fake_request)
    result = await client.fetch_latest_bar("MNQ")
    assert result.symbol == "MNQ"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_bar_uses_subscription_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/bar/latest"
        assert kwargs.get("params") == {
            "subscription_id": "MNQ|bar_5m",
            "force_refresh": "false",
        }
        return {
            "status": "ok",
            "subscription_id": "MNQ|bar_5m",
            "symbol": "MNQ",
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        }

    monkeypatch.setattr(client, "_request", _fake_request)
    result = await client.fetch_latest_bar(
        "MNQ|bar_5m",
        subscription_id="MNQ|bar_5m",
    )
    assert result.subscription_id == "MNQ|bar_5m"


@pytest.mark.asyncio
async def test_market_data_client_fetch_latest_bar_forwards_timeframe_qualifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MarketDataServiceClient("http://127.0.0.1:8102")

    async def _fake_request(method: str, path: str, **kwargs):  # noqa: ANN202
        assert method == "GET"
        assert path == "/market/bar/latest"
        assert kwargs.get("params") == {
            "symbol": "SPY",
            "timeframe": "bar_5m",
            "sec_type": "STK",
            "exchange": "SMART",
            "currency": "USD",
            "local_symbol": "SPY",
            "force_refresh": "false",
        }
        return {
            "status": "ok",
            "subscription_id": "SPY|bar_5m",
            "symbol": "SPY",
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        }

    monkeypatch.setattr(client, "_request", _fake_request)
    result = await client.fetch_latest_bar(
        "SPY",
        timeframe="bar_5m",
        sec_type="STK",
        exchange="SMART",
        currency="USD",
        local_symbol="SPY",
    )
    assert result.subscription_id == "SPY|bar_5m"


def test_market_data_subscription_config_infers_timeframe_from_bar_subscribers() -> None:
    config = MarketDataSubscriptionConfig.model_validate(
        {
            "symbol": "M2K",
            "enable_bars": True,
            "bar_subscribers": [
                {
                    "owner_id": "strategy-service",
                    "source": "Brr",
                    "timeframe": "bar_1m",
                }
            ],
        }
    )

    assert config.timeframe == "bar_1m"


def test_market_data_client_normalize_base_url_strips_api_suffix() -> None:
    normalized = MarketDataServiceClient._normalize_base_url(
        "http://market-data-service:8102/api"
    )
    assert normalized == "http://market-data-service:8102/"


@pytest.mark.asyncio
async def test_market_data_client_start_subscription_retries_on_read_error() -> None:
    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/market/subscription/start":
            attempts += 1
            if attempts == 1:
                raise httpx.ReadError("stream interrupted", request=request)
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "subscription_id": "MNQ|ticker",
                    "symbol": "MNQ",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = MarketDataServiceClient(
        "http://127.0.0.1:8102",
        transport=httpx.MockTransport(_handler),
        readiness_retry_backoff=0.0,
        readiness_max_wait=1.0,
    )
    result = await client.start_subscription(
        {"symbol": "MNQ", "source": "strategy-service"}
    )
    assert result.symbol == "MNQ"
    assert result.subscription_id == "MNQ|ticker"
    assert attempts == 2
    await client.aclose()
