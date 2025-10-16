import pytest

from src.strategy.resources import StrategyServiceResources
from src.strategy_service.application import create_app
from src.strategy_service.config import StrategyServiceSettings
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


@pytest.mark.anyio
async def test_strategy_application_bootstraps_market_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _StubMarketDataClient.instances.clear()
    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.setenv("STRATEGY_AUTO_CONFIGURE_DATABASE", "false")
    monkeypatch.setattr(
        "src.strategy_service.application.MarketDataServiceClient",
        _StubMarketDataClient,
    )

    settings = StrategyServiceSettings(
        market_data_rest_base_url="http://market-service",
        market_data_instruments=(("MNQ", "1s"),),
    )
    resources = StrategyServiceResources()

    app = create_app(settings=settings, resources=resources)

    async with app.router.lifespan_context(app):
        pass

    assert _StubMarketDataClient.instances, "client was not created"
    client = _StubMarketDataClient.instances[-1]
    assert client.closed is True
    assert len(client.start_calls) == 1
    payload = client.start_calls[0]
    assert payload["symbol"] == "MNQ"
    assert payload["enable_dom"] is True
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is True
    assert payload["dom_throttle_seconds"] == pytest.approx(0.05)
    assert payload["ticker_throttle_seconds"] == pytest.approx(0.05)
    assert payload["bar_throttle_seconds"] == pytest.approx(1.0)
    assert payload["metadata"] == {"owner": "strategy-service", "timeframe": "1s"}

    assert len(client.stop_calls) == 1
    stop_payload = client.stop_calls[0]
    assert stop_payload["subscription_id"] == "MNQ-sub"

    deps = resources.shared_dependencies
    assert deps["market_data_bootstrapper"] is resources.market_data_bootstrapper
