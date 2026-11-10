"""Unsupported contracts must preserve the adapter rejection at the read boundary."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from ati_shared_sdk.common.broker import BrokerCapabilityError
from src.market_data.routes.subscription import _get_service, router
from src.market_data.service import RealTimeDataUnavailableError


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["symbol", "subscription", "missing_subscription"])
async def test_latest_price_returns_capability_conflict_without_price_or_retry(mode):
    rejection = BrokerCapabilityError(
        "Alpaca Paper adapter does not support asset_class",
        code="alpaca_asset_class_not_supported",
    )
    by_symbol = AsyncMock(side_effect=rejection)
    by_subscription = AsyncMock(side_effect=(
        RealTimeDataUnavailableError("Subscription missing", reason="subscription_missing")
        if mode == "missing_subscription" else rejection
    ))
    service = SimpleNamespace(get_latest_price=by_subscription,
                              get_latest_price_by_symbol=by_symbol)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    query = "symbol=MNQ" if mode == "symbol" else "subscription_id=MNQ"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest?" + query)
    assert response.status_code == 409
    assert response.json() == {"detail": {
        "message": str(rejection), "code": "alpaca_asset_class_not_supported",
    }}
    assert by_symbol.await_count == (0 if mode == "subscription" else 1)
    assert by_subscription.await_count == (0 if mode == "symbol" else 1)


@pytest.mark.asyncio
async def test_supported_latest_price_keeps_source_time_and_price():
    service = SimpleNamespace(get_latest_price_by_symbol=AsyncMock(return_value={
        "price": 123.5, "price_source": "last", "timestamp": "2026-11-10T00:00:00Z",
    }))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest?symbol=TSLA")
    assert response.status_code == 200
    assert response.json() == service.get_latest_price_by_symbol.return_value
