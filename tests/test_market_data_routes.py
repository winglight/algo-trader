from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.market_data.config import MarketDataSubscription
from src.market_data.routes.subscription import router as subscription_router
from src.market_data.routes.system import router as system_router
from src.market_data.service import ActiveSubscriptionSnapshot, SubscriptionUpsertResult


class _FakeSubscriptionService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self._snapshot = ActiveSubscriptionSnapshot(
            config=MarketDataSubscription(
                symbol="MNQ",
                sec_type="FUT",
                enable_ticker=True,
                enable_bars=True,
            ),
            streams={
                "ticker": {"subscribers": []},
                "bars": {"subscribers": []},
            },
        )
        self._contract_factory = SimpleNamespace(
            build=lambda params: SimpleNamespace(
                sec_type=params.sec_type or "FUT",
                exchange=params.exchange or "CME",
            )
        )

    async def upsert_subscription(
        self,
        config: MarketDataSubscription,
        *,
        replace_subscription_id: str | None = None,
        owner_id: str | None = None,
        force_restart: bool = False,
    ) -> SubscriptionUpsertResult:
        self.calls.append(
            {
                "subscription_id": config.subscription_id,
                "symbol": config.symbol,
                "owner_id": owner_id,
                "force_restart": force_restart,
                "enable_ticker": config.enable_ticker,
                "enable_bars": config.enable_bars,
            }
        )
        return SubscriptionUpsertResult(subscription_id="MNQ", created_new_stream=False)

    async def list_active(self) -> list[ActiveSubscriptionSnapshot]:
        return [self._snapshot]

    async def get_historical_bars(self, subscription_id: str) -> list[dict[str, object]]:
        assert subscription_id == "MNQ"
        return []

    async def get_latest_price(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
        snapshot: bool | None = None,
    ) -> dict[str, object]:
        _ = (force_refresh, snapshot)
        symbol = subscription_id.split("|", 1)[0]
        return {
            "status": "ok",
            "subscription_id": subscription_id,
            "symbol": symbol,
            "last": 1.0,
        }


class _FakeIbClient:
    def __init__(self, connected: bool) -> None:
        self._connected = connected

    def connection_state_snapshot(self) -> dict[str, object]:
        return {"connected": self._connected}


def _build_subscription_app(service: _FakeSubscriptionService) -> FastAPI:
    app = FastAPI()
    app.include_router(subscription_router)
    app.state.market_data_service = service
    return app


def _build_system_app(*, connected: bool) -> FastAPI:
    app = FastAPI()
    app.include_router(system_router)
    app.state.market_data_provider = object()
    app.state.market_data_indexer = object()
    app.state.market_data_service = SimpleNamespace(_ib_client=_FakeIbClient(connected))
    return app


def test_subscription_start_is_idempotent_for_existing_streams() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "frontend",
                "source": "frontend",
                "enable_ticker": True,
                "enable_bars": True,
            },
        )

    assert response.status_code == 200
    assert len(service.calls) == 2
    assert all(call["force_restart"] is False for call in service.calls)


def test_subscription_start_honors_force_restart_when_requested() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "strategy-service",
                "source": "5Momentum",
                "enable_ticker": False,
                "enable_bars": True,
                "force_restart": True,
            },
        )

    assert response.status_code == 200
    assert len(service.calls) == 1
    assert service.calls[0]["force_restart"] is True


def test_subscription_start_prefers_exact_subscription_id_over_symbol_match() -> None:
    class _Service(_FakeSubscriptionService):
        def __init__(self) -> None:
            super().__init__()
            self._bar_snapshot = ActiveSubscriptionSnapshot(
                config=MarketDataSubscription(
                    symbol="MNQ",
                    sec_type="FUT",
                    enable_ticker=False,
                    enable_bars=True,
                    bar_timeframe="bar_5m",
                ),
                streams={"bars": {"subscribers": []}},
            )
            self._ticker_snapshot = ActiveSubscriptionSnapshot(
                config=MarketDataSubscription(
                    symbol="MNQ",
                    sec_type="FUT",
                    enable_ticker=True,
                    enable_bars=False,
                ),
                streams={"ticker": {"subscribers": []}},
            )

        async def upsert_subscription(
            self,
            config: MarketDataSubscription,
            *,
            replace_subscription_id: str | None = None,
            owner_id: str | None = None,
            force_restart: bool = False,
        ) -> SubscriptionUpsertResult:
            _ = (config, replace_subscription_id, owner_id, force_restart)
            return SubscriptionUpsertResult(
                subscription_id="MNQ", created_new_stream=True
            )

        async def list_active(self) -> list[ActiveSubscriptionSnapshot]:
            return [self._bar_snapshot, self._ticker_snapshot]

    service = _Service()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "account-service",
                "source": "account-service",
                "enable_ticker": True,
                "enable_bars": False,
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["subscription_id"] == "MNQ"
    assert payload["enable_ticker"] is True
    assert payload["enable_bars"] is False


def test_latest_ticker_route_supports_exact_subscription_lookup() -> None:
    class _LatestService(_FakeSubscriptionService):
        async def get_latest_ticker_by_symbol(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("symbol lookup should not be used")

    service = _LatestService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/ticker/latest?subscription_id=M2K")

    assert response.status_code == 200
    payload = response.json()
    assert payload["subscription_id"] == "M2K"
    assert payload["symbol"] == "M2K"


def test_market_healthz_reports_disconnected_ib_as_degraded() -> None:
    app = _build_system_app(connected=False)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["dependencies"]["provider"] is True
    assert payload["dependencies"]["indexer"] is True
    assert payload["upstream"]["ib_connected"] is False


def test_market_healthz_reports_connected_ib_as_ok() -> None:
    app = _build_system_app(connected=True)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["upstream"]["ib_connected"] is True
