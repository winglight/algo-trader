from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ati_shared_sdk.common.broker.dto import BrokerHistoricalNewsItem, BrokerNewsProvider
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerError
from src.market_data.routes import market as market_service
from src.server.market_data import MarketDataServiceClient
from src.server.routes import market as market_gateway


@pytest.fixture
def news_gateway(monkeypatch):
    async def qualify(contract):
        return {"conId": 42, "localSymbol": "QQQ"} if contract.symbol == "QQQ" else {}

    broker = SimpleNamespace(
        request_news_providers=AsyncMock(return_value=[BrokerNewsProvider("DJ-N", "Dow Jones")]),
        qualify_contract=AsyncMock(side_effect=qualify),
        request_historical_news=AsyncMock(return_value=[]),
    )
    upstream = FastAPI()
    upstream.include_router(market_service.router)
    upstream.state.market_data_service = SimpleNamespace(
        _ensure_ib_client=AsyncMock(return_value=broker),
        _contract_factory=SimpleNamespace(build=lambda params: SimpleNamespace(contract=params)),
    )
    gateway = FastAPI()
    gateway.include_router(market_gateway.router)
    gateway.state.market_data_client = MarketDataServiceClient(
        "http://market-data", transport=httpx.ASGITransport(app=upstream), retry_attempts=0,
    )
    monkeypatch.setattr(market_gateway, "require_service_license", lambda *args, **kwargs: None)
    return gateway, broker


def test_news_gateway_requires_authentication_and_returns_recent_headlines(news_gateway):
    gateway, broker = news_gateway
    now = datetime.now(UTC)
    recent = BrokerHistoricalNewsItem("recent", "DJ-N", now - timedelta(hours=1), "{tag} Recent title")
    broker.request_historical_news.return_value = [
        BrokerHistoricalNewsItem("older", "DJ-N", now - timedelta(hours=2), "Older title"),
        recent,
        recent,
        BrokerHistoricalNewsItem("stale", "DJ-N", now - timedelta(hours=25), "Stale title"),
    ]
    with TestClient(gateway) as client:
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 401
        broker.request_news_providers.assert_not_awaited()
        gateway.state.auth_optional = True
        response = client.get("/market/news/historical?symbol=mnq")
    assert response.status_code == 200
    payload = response.json()
    assert payload["symbol"] == "MNQ"
    assert [item["title"] for item in payload["items"]] == ["Recent title", "Older title"]
    assert payload["items"][0]["contract_symbol"] == "QQQ"
    request = broker.request_historical_news.await_args.args[0]
    assert request.contract_id == 42
    assert request.provider_codes == ("DJ-N",)
    assert request.end_at - request.start_at == timedelta(hours=24)


def test_news_gateway_distinguishes_empty_unsupported_and_unavailable(news_gateway):
    gateway, broker = news_gateway
    gateway.state.auth_optional = True
    with TestClient(gateway) as client:
        response = client.get("/market/news/historical?symbol=MNQ")
        assert response.status_code == 200
        assert response.json()["items"] == []
        broker.request_historical_news.side_effect = BrokerError("feed unreachable")
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 503
        broker.request_news_providers.side_effect = BrokerCapabilityError("unsupported")
        assert client.get("/market/news/historical?symbol=MNQ").status_code == 501
