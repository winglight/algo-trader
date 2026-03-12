from types import SimpleNamespace

import pytest

from src.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    _SubscriptionKey,
)
from src.common.market_data.api import MarketDataServiceResponseError


class _Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def fetch_latest_dom(self, subscription_id: str, *, ensure_snapshot: bool = True):
        self.calls.append((subscription_id, ensure_snapshot))
        return SimpleNamespace(model_dump=lambda: {"subscription_id": subscription_id})


@pytest.mark.asyncio
async def test_refresh_dom_snapshot_prefers_cached_lookup() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    client = _Client()
    bootstrapper._client = client  # type: ignore[assignment]
    key = _SubscriptionKey(owner_id="strategy-service", symbol="MES", timeframe=None)
    bootstrapper._subscriptions[key] = SimpleNamespace(subscription_id="MES")

    payload = await bootstrapper.refresh_dom_snapshot("strategy-service", "MES", None)

    assert payload == {"subscription_id": "MES", "symbol": "MES"}
    assert client.calls == [("MES", False)]


class _MissingDomClient:
    async def fetch_latest_dom(
        self, subscription_id: str, *, ensure_snapshot: bool = True
    ):
        raise MarketDataServiceResponseError(404, "No DOM data available for symbol")


@pytest.mark.asyncio
async def test_refresh_dom_snapshot_returns_none_when_dom_absent() -> None:
    bootstrapper = MarketDataSubscriptionBootstrapper(base_url="http://localhost:8000")
    bootstrapper._client = _MissingDomClient()  # type: ignore[assignment]
    key = _SubscriptionKey(owner_id="strategy-service", symbol="MES", timeframe=None)
    bootstrapper._subscriptions[key] = SimpleNamespace(subscription_id="MES")

    payload = await bootstrapper.refresh_dom_snapshot("strategy-service", "MES", None)

    assert payload is None
