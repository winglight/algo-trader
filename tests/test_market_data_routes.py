from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.query import MarketDataQueryError, MarketDataQueryService
from src.market_data.routes import market as market_routes
from src.market_data.routes import subscription as subscription_routes
from src.market_data.routes.market import get_availability, get_historical
from src.market_data.routes.subscription import router as subscription_router
from src.market_data.routes.system import router as system_router
from src.market_data.service import (
    ActiveSubscriptionSnapshot,
    ContractQualificationServiceUnavailableError,
    MarketDataServiceError,
    MarketDataService,
    RealTimeDataUnavailableError,
    SubscriptionUpsertResult,
)
from src.server.market_data import MarketDataAvailability
from ati_shared_sdk.common.broker import BrokerCapabilityError


@pytest.mark.asyncio
async def test_timed_out_history_range_waits_for_another_explicit_request(monkeypatch):
    key = ('SPY','bar_5m')
    start = datetime(2026,10,16,14,0,tzinfo=timezone.utc)
    end = start+timedelta(minutes=5)
    fetch = AsyncMock(return_value=market_routes._IBHistoricalFetchResult(items=[],timed_out=True))
    monkeypatch.setattr(market_routes,'_fetch_ib_bars',fetch)
    monkeypatch.setattr(market_routes,'_is_non_trading_backfill_range',lambda **kwargs:False)
    request = SimpleNamespace()
    for expected in (1,2):
        await market_routes._schedule_historical_backfill_tasks(request,symbol='SPY',timeframe='bar_5m',ranges=[(start,end)])
        await market_routes._IB_HISTORICAL_BACKFILL_TASKS[key]
        await asyncio.sleep(.03)
        assert fetch.await_count == expected
        assert key not in market_routes._IB_HISTORICAL_BACKFILL_TASKS


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, "ib", "cache"])
async def test_history_returns_before_backfill_then_caches_and_pushes(monkeypatch, source) -> None:
    now = datetime(2026, 9, 23, 14, 0, tzinfo=timezone.utc)
    cached = []
    release = asyncio.Event()
    started = asyncio.Event()
    fetched = [{"timestamp": now.isoformat(), "open": 100, "high": 101, "low": 99, "close": 100, "volume": 2}]

    async def fetch(*args, **kwargs):
        started.set()
        await release.wait()
        return market_routes._IBHistoricalFetchResult(items=fetched)

    async def store(**kwargs):
        cached.extend(kwargs["bars"])

    manager = SimpleNamespace(read_bars=AsyncMock(side_effect=lambda **kwargs: list(cached)), store_bars=AsyncMock(side_effect=store))
    publisher = SimpleNamespace(publish=AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        history_cache_manager=manager,
        resources=SimpleNamespace(redis_pubsub=publisher, market_data_service_settings=MarketDataServiceSettings()),
    )))
    monkeypatch.setattr(market_routes, "_fetch_ib_bars", fetch)
    monkeypatch.setattr(market_routes, "_broker_adapter_is_simulated", AsyncMock(return_value=False))
    monkeypatch.setattr(market_routes, "_is_non_trading_backfill_range", lambda **kwargs: False)
    kwargs = dict(symbol="MNQ", timeframe="bar_5m", start=now - timedelta(hours=1), end=now,
                  source=source, schedule_backfill=True, timezone=None, stream=False,
                  service=SimpleNamespace(), default_timeframe="bar_1m")
    response = await asyncio.wait_for(get_historical(request, **kwargs), timeout=0.2)
    assert response["items"] == []
    task = market_routes._IB_HISTORICAL_BACKFILL_TASKS[("MNQ", "bar_5m")]
    try:
        await asyncio.wait_for(started.wait(), timeout=0.2)
        # Repeated requests do not enqueue another copy of the active range.
        await get_historical(request, **kwargs)
        assert not market_routes._IB_HISTORICAL_BACKFILL_PENDING.get(("MNQ", "bar_5m"))
        publisher.publish.assert_not_awaited()
        release.set()
        await asyncio.wait_for(task, timeout=1)
        assert len(cached) == 1
        publisher.publish.assert_awaited_once()
        channel, event = publisher.publish.await_args.args
        assert channel.endswith("market_data.backfill.history")
        assert event["bars"][0]["close"] == 100
        assert event["timeframe"] == "bar_5m"
        response = await get_historical(request, **{**kwargs, "schedule_backfill": False})
        assert response["count"] == 1
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe", ["bar_4h", "bar_1w"])
async def test_history_can_wait_for_cold_cache_backfill(monkeypatch, timeframe):
    from src.server.market_data import MarketDataServiceClient
    from src.server.routes import market as market_gateway

    end = datetime(2026, 11, 20, 23, tzinfo=timezone.utc)
    start = end - timedelta(days=14)
    bar_end = start + (timedelta(hours=4) if timeframe == "bar_4h" else timedelta(weeks=1))
    cached = []
    fetch = AsyncMock(return_value=market_routes._IBHistoricalFetchResult(items=[
        {"timestamp": start.isoformat(), "open": 100, "high": 101, "low": 99, "close": 100,
         "is_closed": True, "end": bar_end.isoformat()}
    ]))

    async def store(**kwargs):
        cached.extend(kwargs["bars"])

    manager = SimpleNamespace(
        read_bars=AsyncMock(side_effect=lambda **kwargs: list(cached)),
        store_bars=AsyncMock(side_effect=store),
    )
    upstream = FastAPI()
    upstream.include_router(market_routes.router)
    upstream.state.history_cache_manager = manager
    upstream.state.market_data_query = SimpleNamespace()
    monkeypatch.setattr(market_routes, "_fetch_ib_bars", fetch)
    monkeypatch.setattr(market_routes, "_broker_adapter_is_simulated", AsyncMock(return_value=False))
    monkeypatch.setattr(market_routes, "_is_non_trading_backfill_range", lambda **kwargs: False)
    monkeypatch.setattr(market_gateway, "require_service_license", lambda *args, **kwargs: None)
    gateway = FastAPI()
    gateway.include_router(market_gateway.router)
    gateway.state.auth_optional = True
    native_client = MarketDataServiceClient(
        "http://market-data", transport=httpx.ASGITransport(app=upstream), retry_attempts=0,
    )
    gateway.state.market_data_client = native_client
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://api") as client:
            response = await client.get("/market/historical", params={
                "symbol": "MNQ", "timeframe": timeframe, "start": start.isoformat(), "end": end.isoformat(),
                "wait_for_backfill": "true",
            })
    finally:
        await native_client.aclose()

    assert response.status_code == 200
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs == dict(symbol="MNQ", timeframe=timeframe, start=start, end=end, timezone=None)
    assert manager.read_bars.await_count == 2
    bar, = response.json()["items"]
    assert bar["close"] == 100 and bar["is_closed"] is True
    assert datetime.fromisoformat(bar["end"]) == bar_end


@pytest.mark.asyncio
async def test_gateway_preserves_verified_broker_bar_clocks_and_coverage(monkeypatch):
    from src.server.market_data import MarketDataServiceClient
    from src.server.routes import market as market_gateway

    end = datetime(2026, 11, 24, 9, 55, tzinfo=timezone.utc)
    start = end - timedelta(hours=2)
    fetch = AsyncMock(return_value=[dict(timestamp=start.isoformat(), open=100, high=101, low=99, close=100)])
    monkeypatch.setattr(market_routes, '_get_market_service', lambda _: SimpleNamespace(fetch_direct_bars=fetch))
    monkeypatch.setattr(market_routes, '_VERIFIED_HISTORY_RESULTS', {})
    monkeypatch.setattr(market_gateway, 'require_service_license', lambda *args, **kwargs: None)
    upstream, gateway = FastAPI(), FastAPI()
    upstream.include_router(market_routes.router)
    gateway.include_router(market_gateway.router)
    gateway.state.auth_optional = True
    native = MarketDataServiceClient('http://market-data', transport=httpx.ASGITransport(app=upstream), retry_attempts=0)
    gateway.state.market_data_client = native
    params = dict(symbol='MNQ', timeframe='5m', start=start.isoformat(), end=end.isoformat())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url='http://api') as client:
            result = await client.get('/market/historical/verified', params=params)
            oversized = await client.get('/market/historical/verified', params=dict(
                params, start=(start - timedelta(minutes=5)).isoformat()))
    finally:
        await native.aclose()

    assert result.status_code == 200 and oversized.status_code == 422
    fetch.assert_awaited_once_with('MNQ', timeframe='bar_5m', start=start, end=end, use_rth=False, require_complete=True)
    payload = result.json()
    assert payload['sourceCoverage']['complete'] is True and payload['sourceCoverage']['symbol'] == 'MNQ'
    bar, = payload['items']
    assert bar['is_closed'] is True and datetime.fromisoformat(bar['end']) == start + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_get_availability_maps_redis_cache_status_to_public_contract() -> None:
    class _HistoryCacheManager:
        async def status(self) -> list[dict[str, object]]:
            return [
                {
                    "symbol": "MNQ",
                    "timeframe": "bar_5m",
                    "bar_count": 181,
                    "first_bar_at": "2026-07-19T22:00:00+00:00",
                    "last_bar_at": "2026-07-20T13:00:00+00:00",
                }
            ]

    payload = await get_availability(
        SimpleNamespace(),
        symbol="mnq",
        timeframe="bar_5m",
        refresh=True,
        service=MarketDataQueryService(_HistoryCacheManager()),
        default_timeframe="bar_1m",
    )

    assert payload == {
        "symbol": "MNQ",
        "data_type": "bar_5m",
        "file_count": 1,
        "total_size": 0,
        "start": "2026-07-19T22:00:00+00:00",
        "end": "2026-07-20T13:00:00+00:00",
        "status": "ready",
        "suggested_start": None,
        "suggested_end": None,
        "pending_backfill": False,
        "backfill_job_id": None,
    }
    validated = MarketDataAvailability.model_validate(payload)
    assert validated.file_count == 1
    assert validated.start == datetime.fromisoformat("2026-07-19T22:00:00+00:00")


@pytest.mark.asyncio
async def test_get_availability_returns_missing_contract_when_cache_target_is_absent() -> None:
    class _HistoryCacheManager:
        async def status(self) -> list[dict[str, object]]:
            return []

    payload = await get_availability(
        SimpleNamespace(),
        symbol="MNQ",
        timeframe="bar_5m",
        refresh=False,
        service=MarketDataQueryService(_HistoryCacheManager()),
        default_timeframe="bar_1m",
    )

    assert payload["symbol"] == "MNQ"
    assert payload["data_type"] == "bar_5m"
    assert payload["file_count"] == 0
    assert payload["status"] == "missing"
    assert datetime.fromisoformat(str(payload["suggested_end"])) > datetime.fromisoformat(
        str(payload["suggested_start"])
    )


class _FakeSubscriptionService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.list_calls: list[dict[str, object]] = []
        self.stop_calls: list[dict[str, object]] = []
        self.historical_calls: list[str] = []
        self._snapshot = ActiveSubscriptionSnapshot(
            config=MarketDataSubscription(
                symbol="MNQ",
                sec_type="FUT",
                enable_ticker=True,
                enable_bars=True,
                bar_timeframe="bar_1m",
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
                "replace_subscription_id": replace_subscription_id,
                "force_restart": force_restart,
                "enable_ticker": config.enable_ticker,
                "enable_latest_price": config.enable_latest_price,
                "enable_bars": config.enable_bars,
                "bar_timeframe": config.bar_timeframe,
            }
        )
        return SubscriptionUpsertResult(subscription_id="MNQ", created_new_stream=False)

    async def list_active(self, **kwargs) -> list[ActiveSubscriptionSnapshot]:
        self.list_calls.append(dict(kwargs))
        return [self._snapshot]

    async def get_historical_bars(self, subscription_id: str) -> list[dict[str, object]]:
        self.historical_calls.append(subscription_id)
        assert subscription_id == "MNQ|bar_1m"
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

    async def get_latest_ticker(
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

    async def remove_subscription(
        self,
        subscription_id: str,
        *,
        owner_id: str | None = None,
        timeframe: str | None = None,
        streams: tuple[str, ...] | None = None,
        source: str | None = None,
    ) -> None:
        self.stop_calls.append(
            {
                "subscription_id": subscription_id,
                "owner_id": owner_id,
                "timeframe": timeframe,
                "streams": streams,
                "source": source,
            }
        )


class _FakeIbClient:
    def __init__(self, connected: bool) -> None:
        self._connected = connected

    def connection_state_snapshot(self) -> dict[str, object]:
        return {"connected": self._connected}


class _FakeHealthService:
    def __init__(
        self,
        *,
        connected: bool,
        stale_stream_count: int = 0,
        snapshot_overrides: dict[str, object] | None = None,
    ) -> None:
        self._ib_client = _FakeIbClient(connected)
        self._stale_stream_count = stale_stream_count
        self._snapshot_overrides = snapshot_overrides or {}

    async def health_snapshot(self) -> dict[str, object]:
        payload = {
            "ib_connected": self._ib_client.connection_state_snapshot()["connected"],
            "ib_connection_required": True,
            "active_subscription_count": 1,
            "stale_stream_count": self._stale_stream_count,
            "stale_streams": (
                []
                if self._stale_stream_count <= 0
                else [
                    {
                        "subscription_id": "MNQ",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeout_seconds": 30.0,
                        "staleness_seconds": 61.0,
                    }
                ]
            ),
        }
        payload.update(self._snapshot_overrides)
        return payload


def _build_subscription_app(service: _FakeSubscriptionService) -> FastAPI:
    app = FastAPI()
    app.include_router(subscription_router)
    app.state.market_data_service = service
    return app


def _build_system_app(
    *,
    connected: bool,
    stale_stream_count: int = 0,
    snapshot_overrides: dict[str, object] | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(system_router)
    app.state.market_data_service = _FakeHealthService(
        connected=connected,
        stale_stream_count=stale_stream_count,
        snapshot_overrides=snapshot_overrides,
    )
    app.state.market_data_query = object()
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
                "bar_timeframe": "bar_1m",
            },
        )

    assert response.status_code == 200
    assert len(service.calls) == 2
    assert all(call["force_restart"] is False for call in service.calls)
    assert service.historical_calls == []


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
                "bar_timeframe": "bar_1m",
                "force_restart": True,
            },
        )

    assert response.status_code == 200
    assert len(service.calls) == 1
    assert service.calls[0]["force_restart"] is True


def test_subscription_start_invalidates_filtered_snapshot_cache() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)
    subscription_routes._subscription_list_cache[("stale",)] = (  # noqa: SLF001
        float("inf"),
        [],
    )

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "strategy-service",
                "source": "runtime",
                "enable_bars": True,
                "bar_timeframe": "bar_1h",
            },
        )

    assert response.status_code == 200
    assert subscription_routes._subscription_list_cache == {}  # noqa: SLF001


def test_subscription_start_does_not_replace_bar_stream_for_latest_price_request() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "subscription_id": "MNQ|bar_5m",
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "account-service",
                "source": "account-service",
                "enable_latest_price": True,
                "enable_bars": False,
            },
        )

    assert response.status_code == 200
    assert len(service.calls) == 1
    assert service.calls[0]["subscription_id"] == "MNQ"
    assert service.calls[0]["enable_latest_price"] is True
    assert service.calls[0]["enable_bars"] is False
    assert service.calls[0]["replace_subscription_id"] is None


def test_subscription_start_rejects_bar_stream_without_timeframe() -> None:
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
                "enable_bars": True,
            },
        )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "bar_timeframe is required" in response.text


def test_subscription_start_rejects_legacy_bar_stream_without_timeframe() -> None:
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
                "streams": ["bars"],
            },
        )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "bar_timeframe is required" in response.text
    assert service.calls == []


def test_subscription_start_maps_contract_qualification_service_unavailable_to_503() -> None:
    class _Service(_FakeSubscriptionService):
        async def upsert_subscription(
            self,
            config: MarketDataSubscription,
            *,
            replace_subscription_id: str | None = None,
            owner_id: str | None = None,
            force_restart: bool = False,
        ) -> SubscriptionUpsertResult:
            _ = (config, replace_subscription_id, owner_id, force_restart)
            raise ContractQualificationServiceUnavailableError(
                "Unable to qualify contract for MNQ|bar_5m; broker runner unavailable"
            )

    service = _Service()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "frontend",
                "source": "frontend",
                "enable_bars": True,
                "bar_timeframe": "bar_5m",
            },
        )

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "broker runner unavailable" in response.text


def test_subscription_start_maps_adapter_capability_rejection_to_409() -> None:
    class _Service(_FakeSubscriptionService):
        async def upsert_subscription(self, config, **kwargs):
            _ = (config, kwargs)
            raise BrokerCapabilityError(
                "Alpaca Paper adapter does not support asset_class",
                code="alpaca_asset_class_not_supported",
            )

    app = _build_subscription_app(_Service())
    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "MNQ",
                "sec_type": "FUT",
                "owner_id": "risk-service",
                "source": "risk-service",
                "enable_bars": True,
                "bar_timeframe": "bar_5m",
            },
        )

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()["detail"]["code"] == "alpaca_asset_class_not_supported"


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


def test_subscription_list_extracts_bar_timeframe_from_attachment_metadata() -> None:
    service = _FakeSubscriptionService()
    service._snapshot = ActiveSubscriptionSnapshot(
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            enable_bars=True,
            bar_timeframe="bar_1m",
        ),
        streams={
            "bars": {
                "subscribers": [
                    {
                        "owner_id": "strategy-service::bars::OrbBreakout",
                        "source": "OrbBreakout",
                        "attachments": [
                            {
                                "owner_id": "strategy-service::bars::OrbBreakout",
                                "source": "OrbBreakout",
                                "metadata": {"bar_timeframe": "bar_1m"},
                                "subscribed_at": "2026-02-26T07:59:00+00:00",
                                "pushed_at": "2026-02-26T07:59:57+00:00",
                            }
                        ],
                    }
                ]
            }
        },
    )
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription")

    assert response.status_code == 200
    payload = response.json()
    assert payload[0]["bar_subscribers"][0]["timeframe"] == "bar_1m"


def test_subscription_list_can_omit_historical_bars_for_lightweight_snapshots() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription?include_historical=false")

    assert response.status_code == 200
    payload = response.json()
    assert payload[0]["historical_bars"] is None
    assert service.historical_calls == []


def test_subscription_list_filters_and_caches_lightweight_snapshots() -> None:
    class _FilteredSubscriptionService(_FakeSubscriptionService):
        def __init__(self) -> None:
            super().__init__()
            self._snapshots = [
                ActiveSubscriptionSnapshot(
                    config=MarketDataSubscription(
                        symbol="MNQ",
                        sec_type="FUT",
                        enable_bars=True,
                        bar_timeframe="bar_5m",
                    ),
                    streams={
                        "bars": {
                            "subscribers": [
                                {
                                    "owner_id": "spec-deployment:8",
                                    "source": "strategy_spec_runtime",
                                    "timeframe": "5m",
                                    "subscribed_at": "2026-06-08T14:00:00+00:00",
                                    "pushed_at": "2026-06-08T14:05:00+00:00",
                                },
                                {
                                    "owner_id": "frontend",
                                    "source": "frontend",
                                    "timeframe": "5m",
                                },
                            ],
                            "diagnostics": {"active": True},
                        }
                    },
                ),
                ActiveSubscriptionSnapshot(
                    config=MarketDataSubscription(
                        symbol="MES",
                        sec_type="FUT",
                        enable_bars=True,
                        bar_timeframe="bar_5m",
                    ),
                    streams={"bars": {"subscribers": []}},
                ),
            ]

        async def list_active(self, **kwargs) -> list[ActiveSubscriptionSnapshot]:
            self.list_calls.append(dict(kwargs))
            requested_ids = set(kwargs.get("subscription_ids") or [])
            return [
                snapshot
                for snapshot in self._snapshots
                if not requested_ids or snapshot.config.subscription_id in requested_ids
            ]

    service = _FilteredSubscriptionService()
    app = _build_subscription_app(service)

    url = (
        "/market/subscription?include_historical=false"
        "&subscription_id=MNQ%7Cbar_5m"
        "&stream=bars"
        "&owner_id=spec-deployment%3A8"
        "&fields=subscribers,diagnostics"
        "&cache_ttl_seconds=60"
    )
    with TestClient(app) as client:
        first = client.get(url)
        second = client.get(url)

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(service.list_calls) == 1
    assert service.list_calls[0]["subscription_ids"] == ["MNQ|bar_5m"]
    payload = first.json()
    assert [item["subscription_id"] for item in payload] == ["MNQ|bar_5m"]
    assert payload[0]["bar_subscribers"] == [
        {
            "owner_id": "spec-deployment:8",
            "source": "strategy_spec_runtime",
            "name": None,
            "timeframe": "5m",
            "subscribed_at": "2026-06-08T14:00:00+00:00",
            "pushed_at": "2026-06-08T14:05:00+00:00",
        }
    ]
    assert payload[0]["stream_diagnostics"]["bars"]["active"] is True
    assert second.json() == payload


def test_subscription_stop_passes_bar_timeframe_to_service() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/stop",
            json={
                "subscription_id": "MNQ|bar_1h",
                "symbol": "MNQ",
                "owner_id": "strategy-service",
                "source": "Trend Coded Signal",
                "bar_timeframe": "bar_1h",
                "enable_bars": False,
            },
        )

    assert response.status_code == 202
    assert service.stop_calls == [
        {
            "subscription_id": "MNQ|bar_1h",
            "owner_id": "strategy-service::bars::Trend Coded Signal",
            "timeframe": "bar_1h",
            "streams": ("bars",),
            "source": "Trend Coded Signal",
        }
    ]


def test_subscription_stop_composes_latest_price_owner_token() -> None:
    service = _FakeSubscriptionService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.post(
            "/market/subscription/stop",
            json={
                "subscription_id": "MNQ",
                "symbol": "MNQ",
                "owner_id": "ws:client-1",
                "source": "frontend",
                "enable_latest_price": False,
            },
        )

    assert response.status_code == 202
    assert service.stop_calls == [
        {
            "subscription_id": "MNQ",
            "owner_id": "ws:client-1::latest_price::frontend",
            "timeframe": None,
            "streams": ("latest_price",),
            "source": "frontend",
        }
    ]


def test_subscription_list_exposes_latest_price_stream_state() -> None:
    service = _FakeSubscriptionService()
    service._snapshot = ActiveSubscriptionSnapshot(
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            enable_latest_price=True,
        ),
        streams={
            "latest_price": {
                "subscribers": [
                    {
                        "owner_id": "risk-service::latest_price::risk-service",
                        "source": "risk-service",
                        "subscribed_at": "2026-05-25T14:59:00+00:00",
                        "pushed_at": "2026-05-25T14:59:05+00:00",
                    }
                ]
            }
        },
    )
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription")

    assert response.status_code == 200
    payload = response.json()
    assert payload[0]["enable_latest_price"] is True
    assert payload[0]["latest_price_subscribers"][0]["owner_id"] == "risk-service"
    assert payload[0]["latest_price_subscribers"][0]["source"] == "risk-service"


def test_subscription_list_exposes_adapter_qualified_contract_identity() -> None:
    service = _FakeSubscriptionService()
    service._snapshot = ActiveSubscriptionSnapshot(
        config=MarketDataSubscription(
            symbol="BTC/USDT",
            sec_type="CRYPTO_SPOT",
            exchange="OKX",
            currency="USDT",
            local_symbol="BTC-USDT",
            enable_bars=True,
            bar_timeframe="bar_55m",
            metadata={
                "adapterId": "ccxt_crypto",
                "assetClass": "CRYPTO_SPOT",
                "marketDataTargetId": "okx-demo-market-data-v1",
                "contractIdentity": {"instrumentId": "crypto-spot:BTC-USDT:OKX"},
            },
        ),
        streams={"bars": {"subscribers": []}},
    )
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription")

    assert response.status_code == 200
    payload = response.json()[0]
    assert payload["sec_type"] == "CRYPTO_SPOT"
    assert payload["exchange"] == "OKX"
    assert payload["local_symbol"] == "BTC-USDT"
    assert payload["symbol_metadata"] == {
        "symbol": "BTC/USDT",
        "secType": "CRYPTO_SPOT",
        "exchange": "OKX",
        "currency": "USDT",
        "localSymbol": "BTC-USDT",
        "instrumentId": "crypto-spot:BTC-USDT:OKX",
        "adapterId": "ccxt_crypto",
        "assetClass": "CRYPTO_SPOT",
        "marketDataTargetId": "okx-demo-market-data-v1",
    }


def test_subscription_list_exposes_stream_diagnostics() -> None:
    service = _FakeSubscriptionService()
    service._snapshot = ActiveSubscriptionSnapshot(
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            enable_latest_price=True,
        ),
        streams={
            "latest_price": {
                "subscribers": [],
                "diagnostics": {
                    "active": True,
                    "running_for_seconds": 42.5,
                    "last_pushed_at": "2026-05-25T14:59:05+00:00",
                    "last_restarted_at": "2026-05-25T14:58:30+00:00",
                    "restart_count": 2,
                    "pending_restart_attempts": 0,
                },
            }
        },
    )
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription")

    assert response.status_code == 200
    payload = response.json()
    diagnostics = payload[0]["stream_diagnostics"]["latest_price"]
    assert diagnostics["active"] is True
    assert diagnostics["restart_count"] == 2
    assert diagnostics["last_restarted_at"] == "2026-05-25T14:58:30+00:00"


def test_subscription_list_uses_latest_attachment_push_timestamp() -> None:
    service = _FakeSubscriptionService()
    service._snapshot = ActiveSubscriptionSnapshot(
        config=MarketDataSubscription(
            symbol="MNQ",
            sec_type="FUT",
            enable_latest_price=True,
        ),
        streams={
            "latest_price": {
                "subscribers": [
                    {
                        "owner_id": "risk-service::latest_price::risk-service",
                        "source": "risk-service",
                        "attachments": [
                            {
                                "owner_id": "risk-service::latest_price::risk-service",
                                "source": "risk-service",
                                "subscribed_at": "2026-05-25T14:40:00+00:00",
                                "pushed_at": "2026-05-25T14:41:00+00:00",
                            },
                            {
                                "owner_id": "risk-service::latest_price::risk-service",
                                "source": "risk-service",
                                "subscribed_at": "2026-05-25T14:59:00+00:00",
                                "pushed_at": "2026-05-25T14:58:59+00:00",
                            },
                        ],
                    }
                ]
            }
        },
    )
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/subscription")

    assert response.status_code == 200
    payload = response.json()
    subscriber = payload[0]["latest_price_subscribers"][0]
    assert subscriber["subscribed_at"] == "2026-05-25T14:59:00+00:00"
    assert subscriber["pushed_at"] == "2026-05-25T14:58:59+00:00"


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


def test_latest_price_route_uses_latest_price_lookup_instead_of_ticker_lookup() -> None:
    class _LatestPriceService(_FakeSubscriptionService):
        async def get_latest_ticker_by_symbol(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("latest price route should not fall back to ticker lookup")

        async def get_latest_price_by_symbol(self, symbol: str, *args, **kwargs):  # type: ignore[no-untyped-def]
            assert kwargs.get("ensure_snapshot") is True
            assert kwargs.get("snapshot") is True
            assert kwargs.get("force_refresh") is False
            return {
                "status": "ok",
                "subscription_id": symbol,
                "symbol": symbol,
                "price": 29812.0,
                "price_source": "bar_close_5s",
                "timestamp": "2026-09-04T10:05:00+00:00",
                "observed_at": "2026-09-04T10:05:01+00:00",
                "last": 29812.0,
                "metadata": {"subscriptions": [{"subscription_id": symbol}]},
                "subscriptions": [{"subscription_id": symbol}],
            }

    service = _LatestPriceService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/price/latest?symbol=MNQ")

    assert response.status_code == 200
    payload = response.json()
    assert payload["price"] == 29812.0
    assert payload["price_source"] == "bar_close_5s"
    assert payload["timestamp"] == "2026-09-04T10:05:00+00:00"
    assert payload["observed_at"] == "2026-09-04T10:05:01+00:00"


def test_latest_price_route_checks_subscription_cache_before_snapshot() -> None:
    class _LatestPriceService(_FakeSubscriptionService):
        def __init__(self) -> None:
            super().__init__()
            self.price_calls: list[dict[str, object]] = []

        async def get_latest_price(
            self,
            subscription_id: str,
            *,
            force_refresh: bool = False,
            snapshot: bool | None = None,
        ) -> dict[str, object]:
            self.price_calls.append(
                {
                    "subscription_id": subscription_id,
                    "force_refresh": force_refresh,
                    "snapshot": snapshot,
                }
            )
            return {
                "status": "ok",
                "subscription_id": subscription_id,
                "symbol": "MNQ",
                "price": 29812.0,
            }

        async def get_subscribed_latest_price(self, subscription_id):
            assert subscription_id == "MNQ"
            return dict(status="ok", subscription_id=subscription_id, symbol="MNQ",
                        contract_id=42, local_symbol="MNQZ6", price=29812.25)

    service = _LatestPriceService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/price/latest?subscription_id=MNQ")
        exact = client.get("/market/price/latest?subscription_id=MNQ&snapshot=false&include_identity=true")

    assert response.status_code == 200
    assert response.json() == {"price": 29812.0}
    assert exact.json() == {"price": 29812.25, "symbol": "MNQ", "subscription_id": "MNQ",
                            "contract_id": 42, "local_symbol": "MNQZ6", "status": "ok"}
    assert service.price_calls == [
        {"subscription_id": "MNQ", "force_refresh": False, "snapshot": True},
    ]


def test_latest_price_symbol_route_forwards_force_refresh() -> None:
    class _LatestPriceService(_FakeSubscriptionService):
        async def get_latest_price_by_symbol(self, symbol: str, *args, **kwargs):  # type: ignore[no-untyped-def]
            assert symbol == "MNQ"
            assert kwargs.get("force_refresh") is True
            return {"price": 29814.0}

    app = _build_subscription_app(_LatestPriceService())

    with TestClient(app) as client:
        response = client.get(
            "/market/price/latest?symbol=MNQ&force_refresh=true"
        )

    assert response.status_code == 200
    assert response.json() == {"price": 29814.0}


@pytest.mark.asyncio
async def test_subscribed_latest_price_uses_the_native_publication_and_requires_an_active_stream():
    service = MarketDataService(MarketDataServiceSettings())
    service._subscriptions["MNQ"] = SimpleNamespace(config=SimpleNamespace(enable_latest_price=True))
    service._latest_price["MNQ"] = {"price": 110, "delivery_kind": "READ"}
    assert await service.get_subscribed_latest_price("MNQ") is None
    published = {"price": 112, "timestamp": "2026-12-15T17:00:00Z", "delivery_kind": "PUSH"}
    service._native_latest_price["MNQ"] = published
    assert await service.get_subscribed_latest_price("MNQ") == published
    service._subscriptions["MNQ"].config.enable_latest_price = False
    assert await service.get_subscribed_latest_price("MNQ") is None


@pytest.mark.asyncio
async def test_latest_price_symbol_lookup_returns_cached_subscription_price() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        enable_latest_price=True,
    )
    service._latest_price[config.subscription_id] = {
        "status": "ok",
        "subscription_id": config.subscription_id,
        "symbol": "MNQ",
        "price": 29812.0,
    }

    async def _resolve_subscription(*args, **kwargs):  # type: ignore[no-untyped-def]
        return config, True

    async def _fetch_latest_price_snapshot(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("cached latest price should avoid broker snapshot")

    service._resolve_subscription = _resolve_subscription  # type: ignore[method-assign]
    service._fetch_latest_price_snapshot = _fetch_latest_price_snapshot  # type: ignore[method-assign]

    latest = await service.get_latest_price_by_symbol("MNQ", ensure_snapshot=True)

    assert latest is not None
    assert latest["price"] == 29812.0


@pytest.mark.asyncio
async def test_latest_price_symbol_force_refresh_bypasses_cached_subscription_price() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        enable_latest_price=True,
    )
    calls: list[bool] = []

    async def _resolve_subscription(*args, **kwargs):  # type: ignore[no-untyped-def]
        return config, True

    async def _get_latest_price(  # type: ignore[no-untyped-def]
        subscription_id: str,
        *,
        force_refresh: bool = False,
        snapshot: bool | None = None,
    ):
        calls.append(force_refresh)
        return {"price": 29814.0}

    service._resolve_subscription = _resolve_subscription  # type: ignore[method-assign]
    service.get_latest_price = _get_latest_price  # type: ignore[method-assign]

    latest = await service.get_latest_price_by_symbol(
        "MNQ", ensure_snapshot=True, force_refresh=True
    )

    assert latest == {"price": 29814.0}
    assert calls == [True]


@pytest.mark.asyncio
async def test_force_refresh_rejects_recently_replayed_stale_bar_price() -> None:
    service = MarketDataService(MarketDataServiceSettings())
    config = MarketDataSubscription(
        symbol="MNQ",
        sec_type="FUT",
        enable_latest_price=True,
    )
    replayed_at = datetime.now(timezone.utc)
    service._latest_price[config.subscription_id] = {
        "subscription_id": config.subscription_id,
        "symbol": "MNQ",
        "price": 29632.0,
        "price_source": "bar_close_5s",
        "timestamp": (replayed_at - timedelta(minutes=51)).isoformat(),
        "observed_at": replayed_at.isoformat(),
    }

    async def _get_subscription_config(*args, **kwargs):  # type: ignore[no-untyped-def]
        return config, True

    async def _fetch_latest_price_snapshot(*args, **kwargs):  # type: ignore[no-untyped-def]
        return {"price": 29662.5, "price_source": "bar_close_5s"}

    service._get_subscription_config = _get_subscription_config  # type: ignore[method-assign]
    service._fetch_latest_price_snapshot = _fetch_latest_price_snapshot  # type: ignore[method-assign]

    latest = await service.get_latest_price(
        config.subscription_id,
        force_refresh=True,
    )

    assert latest == {"price": 29662.5, "price_source": "bar_close_5s"}


@pytest.mark.asyncio
async def test_latest_price_symbol_lookup_reports_broker_unavailable_during_contract_resolution() -> (
    None
):
    service = MarketDataService(MarketDataServiceSettings())

    async def _resolve_contract(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise MarketDataServiceError("Failed to start broker runner supervisor")

    service._resolve_contract = _resolve_contract  # type: ignore[method-assign]

    with pytest.raises(RealTimeDataUnavailableError) as exc_info:
        await service.get_latest_price_by_symbol("MNQ", ensure_snapshot=True)

    assert exc_info.value.reason == "broker_unavailable"


def test_latest_price_route_returns_503_when_realtime_snapshot_unavailable() -> None:
    class _LatestPriceService(_FakeSubscriptionService):
        async def get_latest_price_by_symbol(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise RealTimeDataUnavailableError(
                "IB client unavailable for latest price snapshot MNQ",
                reason="ib_unavailable",
            )

    service = _LatestPriceService()
    app = _build_subscription_app(service)

    with TestClient(app) as client:
        response = client.get("/market/price/latest?symbol=MNQ")

    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "message": "IB client unavailable for latest price snapshot MNQ",
            "reason": "ib_unavailable",
        }
    }


def test_market_healthz_reports_disconnected_ib_as_degraded() -> None:
    app = _build_system_app(connected=False)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["dependencies"]["provider"] is True
    assert payload["dependencies"]["indexer"] is True
    assert payload["dependencies"]["ib"] is False
    assert payload["dependencies"]["streams"] is True
    assert payload["upstream"]["ib_connected"] is False


def test_market_healthz_reports_connected_ib_as_ok() -> None:
    app = _build_system_app(connected=True)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["upstream"]["ib_connected"] is True


def test_market_healthz_reports_stale_streams_as_degraded() -> None:
    app = _build_system_app(connected=True, stale_stream_count=1)

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["dependencies"]["ib"] is True
    assert payload["dependencies"]["streams"] is False
    assert payload["stream_status"] == "degraded"
    assert payload["upstream"]["stale_stream_count"] == 1


def test_market_healthz_returns_503_for_stale_executable_latest_price() -> None:
    app = _build_system_app(
        connected=True,
        stale_stream_count=1,
        snapshot_overrides={
            "stale_streams": [
                {
                    "subscription_id": "MNQ",
                    "symbol": "MNQ",
                    "stream": "latest_price",
                    "timeout_seconds": 5.0,
                    "staleness_seconds": 6.0,
                }
            ]
        },
    )

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 503
    assert response.json()["restart_required"] is True


def test_market_healthz_exposes_recovery_state() -> None:
    app = _build_system_app(
        connected=True,
        snapshot_overrides={
            "recovery": {
                "last_service_restart_requested_at": "2026-05-25T14:57:00+00:00",
                "last_service_restart_reason": "stream_restart_exhausted",
                "service_restart_pending_escalation": True,
                "last_ib_restart_requested_at": "2026-05-25T14:58:00+00:00",
                "last_ib_restart_reason": "ib_market_data_recovery",
            }
        },
    )

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert (
        payload["upstream"]["recovery"]["last_service_restart_reason"] == "stream_restart_exhausted"
    )
    assert payload["upstream"]["recovery"]["service_restart_pending_escalation"] is True


def test_market_healthz_serializes_nested_datetimes() -> None:
    observed_at = datetime(2026, 5, 8, 1, 2, 3, tzinfo=timezone.utc)
    app = _build_system_app(
        connected=True,
        snapshot_overrides={
            "last_ok_at": observed_at,
            "stale_streams": [
                {
                    "subscription_id": "MNQ|bar_5m",
                    "symbol": "MNQ",
                    "stream": "bars",
                    "observed_at": observed_at,
                }
            ],
        },
    )

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.json()
    assert payload["upstream"]["last_ok_at"] == observed_at.isoformat()
    assert payload["upstream"]["stale_streams"][0]["observed_at"] == observed_at.isoformat()


@pytest.mark.asyncio
async def test_get_historical_returns_stale_cache_and_schedules_background_backfill(monkeypatch) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cached_items = [
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=30)).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
        },
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=25)).isoformat(),
            "open": 100.5,
            "high": 101.5,
            "low": 100.0,
            "close": 101.0,
            "volume": 11.0,
        },
    ]
    ib_items = [
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=20)).isoformat(),
            "open": 101.0,
            "high": 101.8,
            "low": 100.8,
            "close": 101.4,
            "volume": 12.0,
        },
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=15)).isoformat(),
            "open": 101.4,
            "high": 102.0,
            "low": 101.2,
            "close": 101.7,
            "volume": 13.0,
        },
    ]

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            assert symbol == "AAPL"
            assert timeframe == "bar_5m"
            return cached_items

    provider = SimpleNamespace(cache_bars=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(resources=SimpleNamespace(provider=provider)))
    )

    schedule_backfill = AsyncMock()
    fetch_ib_bars = AsyncMock(return_value=market_routes._IBHistoricalFetchResult(items=ib_items))
    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="AAPL",
        timeframe="bar_5m",
        start=now - timedelta(minutes=30),
        end=now,
        source=None,
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == len(cached_items)
    assert payload["items"][-1]["timestamp"] == cached_items[-1]["timestamp"]
    fetch_ib_bars.assert_not_awaited()
    provider.cache_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_historical_default_index_future_uses_cache_without_ib_refresh(
    monkeypatch,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cached_items = [
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=1)).isoformat(),
            "open": 30520.0,
            "high": 30530.0,
            "low": 30518.0,
            "close": 30525.0,
            "volume": 20.0,
        }
    ]

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            assert symbol == "MNQ"
            assert timeframe == "bar_1m"
            return cached_items

    provider = SimpleNamespace(cache_bars=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(resources=SimpleNamespace(provider=provider)))
    )
    schedule_backfill = AsyncMock()
    fetch_ib_bars = AsyncMock(return_value=market_routes._IBHistoricalFetchResult(items=[]))
    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="MNQ",
        timeframe="bar_1m",
        start=now - timedelta(minutes=5),
        end=now,
        source=None,
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == 1
    assert payload["items"][0]["close"] == 30525.0
    fetch_ib_bars.assert_not_awaited()
    provider.cache_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_historical_cache_source_schedules_backfill_without_ib_refresh(
    monkeypatch,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cached_items = [
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=5)).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
        }
    ]

    class _HistoryCacheManager:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def read_bars(
            self,
            *,
            symbol: str,
            timeframe: str,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            self.calls.append(
                {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "start": start,
                    "end": end,
                }
            )
            return cached_items

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            raise AssertionError("source=cache must read market history cache")

    provider = SimpleNamespace(cache_bars=AsyncMock())
    history_cache_manager = _HistoryCacheManager()
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resources=SimpleNamespace(provider=provider),
                history_cache_manager=history_cache_manager,
            )
        )
    )
    schedule_backfill = AsyncMock()
    fetch_ib_bars = AsyncMock(return_value=market_routes._IBHistoricalFetchResult(items=[]))

    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="AAPL",
        timeframe="bar_5m",
        start=now - timedelta(minutes=30),
        end=now,
        source="cache",
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == len(cached_items)
    assert history_cache_manager.calls == [
        {
            "symbol": "AAPL",
            "timeframe": "bar_5m",
            "start": now - timedelta(minutes=30),
            "end": now,
        }
    ]
    fetch_ib_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()
    provider.cache_bars.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_historical_schedules_backfill_when_latest_window_missing_from_cache(
    monkeypatch,
) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ib_items = [
        {
            "symbol": "AAPL",
            "timestamp": (now - timedelta(minutes=10)).isoformat(),
            "open": 200.0,
            "high": 201.0,
            "low": 199.5,
            "close": 200.5,
            "volume": 20.0,
        }
    ]

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            raise MarketDataQueryError(
                "missing", status_code=HTTPStatus.NOT_FOUND, reason="cache_miss"
            )

    provider = SimpleNamespace(cache_bars=AsyncMock())
    history_cache_manager = SimpleNamespace(read_bars=AsyncMock(return_value=[]), store_bars=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resources=SimpleNamespace(provider=provider),
                history_cache_manager=history_cache_manager,
            )
        )
    )

    schedule_backfill = AsyncMock()

    async def _fake_fetch_ib_bars(
        _request,
        *,
        symbol: str,
        timeframe: str,
        start: datetime | None,
        end: datetime | None,
        timezone: str | None = None,
    ) -> market_routes._IBHistoricalFetchResult:
        assert symbol == "AAPL"
        assert timeframe == "bar_5m"
        assert start == now - timedelta(minutes=15)
        assert end == now
        return market_routes._IBHistoricalFetchResult(items=ib_items)

    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", _fake_fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="AAPL",
        timeframe="bar_5m",
        start=now - timedelta(minutes=15),
        end=now,
        source=None,
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == 0
    provider.cache_bars.assert_not_awaited()
    history_cache_manager.store_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_historical_schedules_backfill_for_non_latest_cache_miss(monkeypatch) -> None:
    start = datetime(2026, 1, 31, 15, 30, 49, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 15, 30, 49, tzinfo=timezone.utc)
    ib_items = [
        {
            "symbol": "TSLA",
            "timestamp": datetime(2026, 2, 2, 21, 0, tzinfo=timezone.utc).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
        },
        {
            "symbol": "TSLA",
            "timestamp": datetime(2026, 5, 1, 21, 0, tzinfo=timezone.utc).isoformat(),
            "open": 199.0,
            "high": 200.0,
            "low": 198.0,
            "close": 199.5,
            "volume": 11.0,
        },
    ]

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            raise MarketDataQueryError(
                "missing",
                status_code=HTTPStatus.NOT_FOUND,
                reason="dataset_missing",
            )

    provider = SimpleNamespace(cache_bars=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(resources=SimpleNamespace(provider=provider))
        )
    )
    schedule_backfill = AsyncMock()

    fetch_ib_bars = AsyncMock(
        return_value=market_routes._IBHistoricalFetchResult(items=ib_items)
    )
    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="TSLA",
        timeframe="1d",
        start=start,
        end=end,
        source=None,
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["timeframe"] == "bar_1d"
    assert payload["count"] == 0
    assert payload["items"] == []
    fetch_ib_bars.assert_not_awaited()
    provider.cache_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_historical_does_not_wait_for_broker_timeout(monkeypatch) -> None:
    now = datetime.now(timezone.utc).replace(microsecond=0)

    class _QueryService:
        async def fetch_range(
            self,
            symbol: str,
            *,
            timeframe: str | None = None,
            start: datetime | None = None,
            end: datetime | None = None,
        ) -> list[dict[str, object]]:
            raise MarketDataQueryError(
                "missing",
                status_code=HTTPStatus.NOT_FOUND,
                reason="dataset_missing",
            )

    provider = SimpleNamespace(cache_bars=AsyncMock())
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(resources=SimpleNamespace(provider=provider))
        )
    )
    schedule_backfill = AsyncMock()

    fetch_ib_bars = AsyncMock(
        return_value=market_routes._IBHistoricalFetchResult(items=[], timed_out=True)
    )
    monkeypatch.setattr("src.market_data.routes.market._fetch_ib_bars", fetch_ib_bars)
    monkeypatch.setattr(
        "src.market_data.routes.market._schedule_historical_backfill_tasks",
        schedule_backfill,
    )

    payload = await get_historical(
        request,
        symbol="AAPL",
        timeframe="bar_5m",
        start=now - timedelta(minutes=15),
        end=now,
        source=None,
        timezone=None,
        stream=False,
        service=_QueryService(),
        default_timeframe="bar_1m",
    )

    assert payload["count"] == 0
    fetch_ib_bars.assert_not_awaited()
    schedule_backfill.assert_awaited_once()
    provider.cache_bars.assert_not_awaited()


@pytest.mark.asyncio
async def test_historical_backfill_scheduler_dedupes_by_symbol_timeframe(monkeypatch) -> None:
    market_routes._IB_HISTORICAL_BACKFILL_TASKS.clear()
    market_routes._IB_HISTORICAL_BACKFILL_PENDING.clear()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _fake_run(_request, *, symbol: str, timeframe: str) -> None:
        assert symbol == "MNQ"
        assert timeframe == "bar_5m"
        started.set()
        await release.wait()

    monkeypatch.setattr(
        "src.market_data.routes.market._run_historical_backfill_task",
        _fake_run,
    )

    request = SimpleNamespace()
    first_start = datetime(2026, 6, 1, 1, 0, tzinfo=timezone.utc)
    first_end = datetime(2026, 6, 1, 2, 0, tzinfo=timezone.utc)
    second_start = datetime(2026, 6, 1, 2, 0, tzinfo=timezone.utc)
    second_end = datetime(2026, 6, 1, 3, 0, tzinfo=timezone.utc)

    await market_routes._schedule_historical_backfill_tasks(
        request,
        symbol="MNQ",
        timeframe="bar_5m",
        ranges=[(first_start, first_end)],
    )
    await started.wait()
    await market_routes._schedule_historical_backfill_tasks(
        request,
        symbol="MNQ",
        timeframe="bar_5m",
        ranges=[(second_start, second_end)],
    )

    key = ("MNQ", "bar_5m")
    assert len(market_routes._IB_HISTORICAL_BACKFILL_TASKS) == 1
    assert market_routes._IB_HISTORICAL_BACKFILL_TASKS[key].done() is False
    assert market_routes._IB_HISTORICAL_BACKFILL_PENDING[key] == [
        (first_start, first_end, None),
        (second_start, second_end, None),
    ]

    release.set()
    await market_routes._IB_HISTORICAL_BACKFILL_TASKS[key]
    market_routes._IB_HISTORICAL_BACKFILL_TASKS.clear()
    market_routes._IB_HISTORICAL_BACKFILL_PENDING.clear()


def test_historical_backoff_is_scoped_per_symbol_and_timeframe() -> None:
    market_routes._IB_HISTORICAL_BACKOFFS.clear()

    delay = market_routes._advance_historical_backoff(
        "MES",
        "bar_1m",
        now_mono=100.0,
    )

    assert delay > 0
    assert market_routes._historical_backoff_next_allowed("MES", "bar_1m") > 100.0
    assert market_routes._historical_backoff_next_allowed("MNQ", "bar_1m") == 0.0
    assert market_routes._historical_backoff_next_allowed("MES", "bar_5m") == 0.0

    market_routes._reset_historical_backoff("MES", "bar_1m")
    assert market_routes._historical_backoff_next_allowed("MES", "bar_1m") == 0.0


@pytest.mark.asyncio
async def test_fetch_ib_bars_coalesces_identical_inflight_requests() -> None:
    market_routes._IB_HISTORICAL_INFLIGHT.clear()
    market_routes._IB_HISTORICAL_RESULT_CACHE.clear()
    market_routes._IB_HISTORICAL_BACKOFFS.clear()
    market_routes._IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS.clear()

    calls = 0

    class _MarketService:
        settings = SimpleNamespace(
            ib_historical_timeout_seconds=30.0,
            ib_connection_timeout=30.0,
        )

        async def fetch_direct_bars(
            self,
            symbol: str,
            *,
            timeframe: str,
            start: datetime | None,
            end: datetime | None,
            timezone: str | None = None,
            use_rth: bool = False,
        ) -> list[dict[str, object]]:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return [
                {
                    "symbol": symbol,
                    "timestamp": (end or datetime.now(timezone.utc)).isoformat(),
                    "close": 1.0,
                }
            ]

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(market_data_service=_MarketService())
        )
    )
    start = datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 8, 1, 0, tzinfo=timezone.utc)

    first, second = await asyncio.gather(
        market_routes._fetch_ib_bars(
            request,
            symbol="MNQ",
            timeframe="bar_1m",
            start=start,
            end=end,
        ),
        market_routes._fetch_ib_bars(
            request,
            symbol="MNQ",
            timeframe="bar_1m",
            start=start,
            end=end,
        ),
    )

    assert calls == 1
    assert first.items == second.items


@pytest.mark.asyncio
async def test_fetch_ib_bars_serializes_same_symbol_timeframe_requests() -> None:
    market_routes._IB_HISTORICAL_INFLIGHT.clear()
    market_routes._IB_HISTORICAL_RESULT_CACHE.clear()
    market_routes._IB_HISTORICAL_BACKOFFS.clear()
    market_routes._IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS.clear()

    active = 0
    max_active = 0
    calls: list[tuple[datetime | None, datetime | None]] = []

    class _MarketService:
        settings = SimpleNamespace(
            ib_historical_timeout_seconds=30.0,
            ib_connection_timeout=30.0,
        )

        async def fetch_direct_bars(
            self,
            symbol: str,
            *,
            timeframe: str,
            start: datetime | None,
            end: datetime | None,
            timezone: str | None = None,
            use_rth: bool = False,
        ) -> list[dict[str, object]]:
            nonlocal active, max_active
            assert symbol == "MNQ"
            assert timeframe == "bar_5m"
            active += 1
            max_active = max(max_active, active)
            calls.append((start, end))
            try:
                await asyncio.sleep(0.05)
                return [
                    {
                        "symbol": symbol,
                        "timestamp": (end or datetime.now(timezone.utc)).isoformat(),
                        "close": 1.0,
                    }
                ]
            finally:
                active -= 1

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(market_data_service=_MarketService())
        )
    )

    await asyncio.gather(
        market_routes._fetch_ib_bars(
            request,
            symbol="MNQ",
            timeframe="bar_5m",
            start=datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc),
            end=datetime(2026, 5, 8, 1, 0, tzinfo=timezone.utc),
        ),
        market_routes._fetch_ib_bars(
            request,
            symbol="MNQ",
            timeframe="bar_5m",
            start=datetime(2026, 5, 7, 0, 0, tzinfo=timezone.utc),
            end=datetime(2026, 5, 7, 1, 0, tzinfo=timezone.utc),
        ),
    )

    assert len(calls) == 2
    assert max_active == 1


@pytest.mark.asyncio
async def test_fetch_ib_bars_reuses_recent_result_cache() -> None:
    market_routes._IB_HISTORICAL_INFLIGHT.clear()
    market_routes._IB_HISTORICAL_RESULT_CACHE.clear()
    market_routes._IB_HISTORICAL_BACKOFFS.clear()
    market_routes._IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS.clear()

    calls = 0

    class _MarketService:
        settings = SimpleNamespace(
            ib_historical_timeout_seconds=30.0,
            ib_connection_timeout=30.0,
        )

        async def fetch_direct_bars(
            self,
            symbol: str,
            *,
            timeframe: str,
            start: datetime | None,
            end: datetime | None,
            timezone: str | None = None,
            use_rth: bool = False,
        ) -> list[dict[str, object]]:
            nonlocal calls
            calls += 1
            return [
                {
                    "symbol": symbol,
                    "timestamp": (end or datetime.now(timezone.utc)).isoformat(),
                    "close": float(calls),
                }
            ]

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(market_data_service=_MarketService())
        )
    )
    start = datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 8, 1, 0, tzinfo=timezone.utc)

    first = await market_routes._fetch_ib_bars(
        request,
        symbol="MNQ",
        timeframe="bar_1m",
        start=start,
        end=end,
    )
    second = await market_routes._fetch_ib_bars(
        request,
        symbol="MNQ",
        timeframe="bar_1m",
        start=start,
        end=end,
    )

    assert calls == 1
    assert first.items == second.items
