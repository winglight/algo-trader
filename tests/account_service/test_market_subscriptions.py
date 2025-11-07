"""Tests for account service market data subscription accessors."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.account.config import AccountServiceSettings
from src.account.routes import account as account_routes
from src.account.service import AccountDataService, _MarketDataSubscriptionRecord


def _create_service() -> AccountDataService:
    settings = AccountServiceSettings(publish_on_startup=False)
    service = AccountDataService(settings, ib_client_factory=lambda: None)
    snapshot = _MarketDataSubscriptionRecord(
        symbol="ES",
        subscription_id="sub-es",
        owner_id="account-service",
        streams=("ticker",),
        metadata={"symbol": "ES", "sec_type": "FUT", "source": "account-service"},
        requested_at=datetime.now(timezone.utc),
    )
    service._market_data_subscriptions = {"ES": snapshot}
    service._market_data_owner_id = "account-service"
    return service


def test_get_market_data_subscriptions_snapshot() -> None:
    service = _create_service()
    payload = service.get_market_data_subscriptions()
    assert payload["count"] == 1
    assert payload["owner_id"] == "account-service"
    assert isinstance(payload["updated_at"], str)
    items = payload["items"]
    assert isinstance(items, list)
    assert items[0]["subscription_id"] == "sub-es"
    assert items[0]["streams"] == ["ticker"]
    assert items[0]["metadata"]["sec_type"] == "FUT"
    assert items[0]["source"] == "account-service"


def test_market_subscriptions_route_returns_payload() -> None:
    service = _create_service()
    app = FastAPI()
    app.state.account_service = service
    app.include_router(account_routes.router)
    with TestClient(app) as client:
        response = client.get("/market/subscriptions")
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1
        assert data["items"][0]["owner_id"] == "account-service"
        assert data["items"][0]["streams"] == ["ticker"]
        assert data["items"][0]["metadata"]["symbol"] == "ES"
