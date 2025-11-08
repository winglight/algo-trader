import pytest
from fastapi.testclient import TestClient

from src.risk_service.application import create_app
from src.risk_service.resources import RiskServiceResources
from src.server.market_data import (
    MarketDataSubscriptionResponse,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionStopResponse,
)


class _StubRepository:
    async def list_rules(self):  # pragma: no cover - simple awaitable
        return []


@pytest.mark.anyio("asyncio")
async def test_risk_application_bootstraps_market_data(
    monkeypatch, risk_settings_factory
) -> None:
    start_payloads: list[dict[str, object]] = []
    stop_payloads: list[dict[str, object]] = []
    subscription_ids: list[str] = []
    created_clients: list["_DummyClient"] = []

    class _DummyClient:
        def __init__(
            self,
            base_url: str,
            *,
            timeout: float = 5.0,
            transport=None,
            base_url_resolver=None,
        ) -> None:
            self.base_url = base_url
            self.timeout = timeout
            self.transport = transport
            self.closed = False
            created_clients.append(self)

        async def start_subscription(self, request):
            if hasattr(request, "to_payload"):
                payload = request.to_payload()
            elif hasattr(request, "model_dump"):
                payload = request.model_dump()
            else:  # pragma: no cover - defensive branch for mapping payloads
                payload = dict(request)
            start_payloads.append(payload)
            metadata = payload.get("metadata") or {}
            subscription_id = (
                f"{payload['symbol']}-{metadata.get('owner_id', '')}-{metadata.get('timeframe') or 'none'}"
            )
            subscription_ids.append(subscription_id)
            return MarketDataSubscriptionResponse(
                subscription_id=subscription_id,
                status="created",
                historical_bars=[],
                latest_dom=None,
                latest_ticker=None,
                latest_bar=None,
            )

        async def stop_subscription(self, subscription, *, owner_id=None):
            if isinstance(subscription, MarketDataSubscriptionStopRequest):
                payload = subscription.to_payload()
            else:
                payload = {"subscription_id": subscription}
                if owner_id is not None:
                    payload["owner_id"] = owner_id
            stop_payloads.append(payload)
            return MarketDataSubscriptionStopResponse(
                subscription_id=str(payload.get("subscription_id", "")) or None,
                stop_dom=payload.get("stop_dom"),
                stop_ticker=payload.get("stop_ticker"),
                stop_bars=payload.get("stop_bars"),
                stop=payload.get("stop"),
            )

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        "src.common.market_data.bootstrap.MarketDataServiceClient",
        _DummyClient,
    )

    settings = risk_settings_factory(market_data_rest_instruments=(("ES", "1s"),))
    resources = RiskServiceResources(repository=_StubRepository())
    app = create_app(settings=settings, resources=resources)

    with TestClient(app):
        helper = app.state.market_data_bootstrapper
        assert helper is resources.market_data_helper

    assert start_payloads, "subscription should be created during startup"
    payload = start_payloads[0]
    assert payload["symbol"] == "ES"
    assert payload["enable_dom"] is False
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is False
    ticker_feature = payload["features"]["ticker"]
    assert ticker_feature["throttle_seconds"] == pytest.approx(
        settings.market_data_ticker_throttle_seconds
    )
    assert payload["metadata"]["owner_id"] == "risk-service"
    assert payload["metadata"]["timeframe"] == "1s"
    assert payload["metadata"]["origin"] == "risk-settings"
    assert payload["metadata"]["symbol"] == "ES"

    assert [payload["subscription_id"] for payload in stop_payloads] == subscription_ids
    assert all(payload.get("stop") is True for payload in stop_payloads)
    assert created_clients and created_clients[0].closed is True
