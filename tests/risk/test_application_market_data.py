import pytest

import pytest

from src.risk_service.application import create_app
from src.risk_service.config import RiskServiceSettings
from src.risk_service.resources import RiskServiceResources
from src.server.market_data import (
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopResponse,
)


class _StubMarketDataClient:
    instances: list["_StubMarketDataClient"] = []

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.start_calls: list[dict[str, object]] = []
        self.stop_calls: list[dict[str, object]] = []
        self.closed = False
        _StubMarketDataClient.instances.append(self)

    async def start_subscription(self, payload):
        if hasattr(payload, "to_payload"):
            body = payload.to_payload()
        else:
            body = dict(payload)
        self.start_calls.append(body)
        return MarketDataSubscriptionResponse(
            subscription_id=f"{body['symbol']}-sub",
            historical_bars=[],
            latest_bar=None,
            latest_dom=None,
            latest_ticker=None,
        )

    async def stop_subscription(self, payload):
        if hasattr(payload, "to_payload"):
            body = payload.to_payload()
        elif isinstance(payload, str):
            body = {"subscription_id": payload}
        else:
            body = dict(payload)
        self.stop_calls.append(body)
        return MarketDataSubscriptionStopResponse(
            subscription_id=body["subscription_id"]
        )

    async def aclose(self) -> None:
        self.closed = True


class _StubRiskRepository:
    async def list_rules(self):
        return []


@pytest.mark.anyio
async def test_risk_application_bootstraps_market_data(
    monkeypatch: pytest.MonkeyPatch,
    dummy_publisher,
) -> None:
    _StubMarketDataClient.instances.clear()
    monkeypatch.setattr(
        "src.risk_service.application.MarketDataServiceClient",
        _StubMarketDataClient,
    )

    settings = RiskServiceSettings(
        market_data_rest_base_url="http://market-service",
        market_data_instruments=(("ES", "1s"),),
    )
    resources = RiskServiceResources(
        repository=_StubRiskRepository(),
        publisher=dummy_publisher,
    )

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        pass

    assert _StubMarketDataClient.instances, "client was not created"
    client = _StubMarketDataClient.instances[-1]
    assert client.closed is True
    assert len(client.start_calls) == 1
    payload = client.start_calls[0]
    assert payload["symbol"] == "ES"
    assert payload["enable_dom"] is False
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is False
    assert payload["ticker_throttle_seconds"] == pytest.approx(0.25)
    assert "dom_throttle_seconds" not in payload
    assert "bar_throttle_seconds" not in payload
    assert payload["metadata"] == {"owner": "risk-service", "timeframe": "1s"}

    assert len(client.stop_calls) == 1
    stop_payload = client.stop_calls[0]
    assert stop_payload["subscription_id"] == "ES-sub"
