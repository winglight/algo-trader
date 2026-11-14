"""A missing contract is a typed read failure, including subscription fallback."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.market_data.routes.subscription import _get_service, router
from src.market_data.service import (
    ContractQualificationError, ContractQualificationServiceUnavailableError,
    RealTimeDataUnavailableError,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["symbol", "subscription", "missing_subscription"])
@pytest.mark.parametrize("error_type,status", [
    (ContractQualificationError, 422),
    (ContractQualificationServiceUnavailableError, 503),
])
async def test_latest_price_qualification_failure_is_typed(mode, error_type, status):
    error = error_type("Contract unavailable for XAUUSD")
    by_symbol = AsyncMock(side_effect=error)
    by_subscription = AsyncMock(side_effect=(
        RealTimeDataUnavailableError("Missing subscription", reason="subscription_missing")
        if mode == "missing_subscription" else error
    ))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: SimpleNamespace(
        get_latest_price=by_subscription, get_latest_price_by_symbol=by_symbol)
    query = "symbol=XAUUSD" if mode == "symbol" else "subscription_id=XAUUSD"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest?" + query)
    assert response.status_code == status
    assert response.json() == {"detail": str(error)}
    assert by_symbol.await_count == (0 if mode == "subscription" else 1)
    assert by_subscription.await_count == (0 if mode == "symbol" else 1)


@pytest.mark.asyncio
async def test_missing_broker_price_is_not_a_success_with_only_observation_time():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: SimpleNamespace(
        get_latest_price_by_symbol=AsyncMock(return_value={
            "observed_at": "2026-11-14T00:00:00Z", "stale": True,
        }))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest?symbol=XAUUSD")
    assert response.status_code == 404
    assert response.json() == {"detail": "No latest price data available for symbol"}
