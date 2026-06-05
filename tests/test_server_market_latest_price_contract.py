from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.server.market_data import (
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionResponse,
)
from src.server.market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionRecord,
)
from src.server.routes.websocket import _build_subscription_ack


class _FakeMarketDataClient:
    def __init__(self) -> None:
        self.last_request = None

    async def list_subscriptions(self) -> list[MarketDataSubscriptionConfig]:
        return []

    async def start_subscription(self, request):  # type: ignore[no-untyped-def]
        self.last_request = request
        return MarketDataSubscriptionResponse.model_validate(
            {
                "status": "started",
                "subscription_id": "sub-mnq",
                "symbol": "MNQ",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_latest_price": True,
                "enable_bars": False,
                "latest_price_subscribers": [
                    {
                        "owner_id": request.owner_id,
                        "source": request.source,
                        "stream": "latest_price",
                    }
                ],
            }
        )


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
