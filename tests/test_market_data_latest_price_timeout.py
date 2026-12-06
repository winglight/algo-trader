from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.market_data import service as service_module
from src.market_data import chart_session
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes.subscription import _get_service, router
from src.market_data.service import MarketDataService, RealTimeDataUnavailableError
from src.server.market_data import MarketDataServiceClient
from src.server.routes import market as gateway_routes


def _snapshot_args():
    return dict(config=None, is_active=False, symbol="SOXS", sec_type=None,
                exchange=None, currency=None, local_symbol=None)


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(service_module, "_LATEST_PRICE_SNAPSHOT_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(service_module, "_LATEST_PRICE_HISTORY_TIMEOUT_SECONDS", 0.02)
    return MarketDataService(MarketDataServiceSettings())


async def _blocked(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_times_out", [False, True])
async def test_weekend_mnq_without_price_reports_closed(service, monkeypatch, history_times_out):
    class WeekendClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, 10, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(service_module, "datetime", WeekendClock)
    monkeypatch.setattr(chart_session, "datetime", WeekendClock)
    history = AsyncMock(
        side_effect=_blocked if history_times_out else None,
        return_value={"price": None, "reason": "ib_no_data"},
    )
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", history)
    broker = AsyncMock()
    monkeypatch.setattr(service, "_ensure_ib_client", broker)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    gateway = FastAPI()
    gateway.include_router(gateway_routes.router)
    gateway.state.auth_optional = True
    upstream = MarketDataServiceClient("http://market-data", transport=httpx.ASGITransport(app=app))
    gateway.state.market_data_client = upstream
    monkeypatch.setattr(gateway_routes, "require_service_license", lambda *args, **kwargs: None)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://test") as client:
            latest = await client.get("/market/price/latest", params={"symbol": "MNQ"})
            summary = await client.get("/market/ticker/latest", params={"symbol": "MNQ", "include_session": "true"})
    finally:
        await upstream.aclose()

    assert latest.status_code == summary.status_code == 200
    assert latest.json() == {
        "price": None, "reason": "market_closed", "price_source": None,
        "timestamp": None, "observed_at": None,
    }
    assert summary.json()["sec_type"] == "FUT"
    assert summary.json()["market_session"] == {
        "is_open": False,
        "transitions": [{"at": "2026-12-06T18:00:00-05:00", "is_open": True}],
    }
    broker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_disconnected", [False, True])
async def test_open_mnq_without_price_after_history_timeout_still_reports_503(service, monkeypatch, broker_disconnected):
    class OpenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 15, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(service_module, "datetime", OpenClock)
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", AsyncMock(side_effect=_blocked))
    if broker_disconnected:
        monkeypatch.setattr(service, "_resolve_contract", AsyncMock(return_value=object()))
        monkeypatch.setattr(service, "_ensure_ib_client", AsyncMock(return_value=None))
    else:
        monkeypatch.setattr(service, "_fetch_ticker_snapshot", AsyncMock(return_value={"last": None}))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest", params={"symbol": "MNQ"})

    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == (
        "ib_unavailable" if broker_disconnected else "broker_no_data"
    )


@pytest.mark.asyncio
async def test_latest_price_uses_ticker_when_history_is_blocked(service, monkeypatch):
    history = AsyncMock(side_effect=_blocked)
    ticker = AsyncMock(return_value={
        "symbol": "SOXS", "subscription_id": "SOXS", "last": 3.25,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", history)
    monkeypatch.setattr(service, "_fetch_ticker_snapshot", ticker)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/market/price/latest?symbol=SOXS")
    assert response.status_code == 200
    assert response.json()["price"] == 3.25
    assert response.json()["price_source"] == "last"
    assert response.json()["timestamp"] == ticker.return_value["timestamp"]
    ticker.assert_awaited_once()


@pytest.mark.asyncio
async def test_latest_price_deadline_cancels_blocked_broker_requests(service, monkeypatch):
    cancelled = []

    async def blocked(name):
        try:
            await _blocked()
        finally:
            cancelled.append(name)

    async def history(**kwargs):
        await blocked("history")
    async def ticker(**kwargs):
        await blocked("ticker")
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", history)
    monkeypatch.setattr(service, "_fetch_ticker_snapshot", ticker)
    with pytest.raises(RealTimeDataUnavailableError) as exc:
        await asyncio.wait_for(service._fetch_latest_price_snapshot(**_snapshot_args()), timeout=0.5)
    assert exc.value.reason == "broker_request_timeout"
    assert cancelled == ["history", "ticker"]
    # A timed-out caller releases the per-symbol lock for the next read.
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", AsyncMock(return_value={"price": 3.5}))
    assert (await service._fetch_latest_price_snapshot(**_snapshot_args()))["price"] == 3.5


@pytest.mark.asyncio
async def test_concurrent_latest_price_reads_share_new_cache(service, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    async def fetch(**kwargs):
        entered.set()
        await release.wait()
        now = datetime.now(timezone.utc).isoformat()
        payload = {"price": 3.25, "price_source": "bar_close_5s", "timestamp": now, "observed_at": now}
        service._latest_price["SOXS"] = payload
        return payload
    history = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", history)
    first = asyncio.create_task(service._fetch_latest_price_snapshot(**_snapshot_args()))
    await entered.wait()
    second = asyncio.create_task(service._fetch_latest_price_snapshot(**_snapshot_args()))
    release.set()
    a, b = await asyncio.gather(first, second)
    assert a == b
    history.assert_awaited_once()


@pytest.mark.asyncio
async def test_snapshot_does_not_reuse_replayed_stale_bar(service, monkeypatch):
    now = datetime.now(timezone.utc)
    service._latest_price["SOXS"] = {
        "price": 2.0, "price_source": "bar_close_5s",
        "timestamp": (now - timedelta(minutes=30)).isoformat(), "observed_at": now.isoformat(),
    }
    history = AsyncMock(return_value={"price": 3.25})
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", history)
    assert (await service._fetch_latest_price_snapshot(**_snapshot_args()))["price"] == 3.25
    history.assert_awaited_once()


@pytest.mark.asyncio
async def test_wait_for_live_payload_reads_latest_price_cache(service):
    service._latest_price["SOXS"] = {"price": 3.25}
    assert await service._wait_for_live_payload(
        subscription_id="SOXS", payload_kind="latest_price", timeout_seconds=0,
    ) == {"price": 3.25}


@pytest.mark.asyncio
async def test_live_payload_wait_blocks_on_source_event_instead_of_rechecking_cache(service):
    class Counted(dict):
        reads = 0
        def get(self, key, default=None):
            self.reads += 1
            return super().get(key, default)
    cache = Counted()
    service._latest_price = cache
    task = asyncio.create_task(service._wait_for_live_payload(
        subscription_id='SOXS', payload_kind='latest_price', timeout_seconds=.5))
    await asyncio.sleep(.15)
    assert cache.reads == 1
    cache['SOXS'] = {'price':3.26}
    await service._mark_stream_push('SOXS','latest_price',delivery_kind='READ')
    assert await task == {'price':3.26}
    assert cache.reads == 2


@pytest.mark.asyncio
async def test_latest_price_reports_503_within_deadline_when_both_sources_block(service, monkeypatch):
    monkeypatch.setattr(service, "_fetch_latest_price_bar_snapshot", AsyncMock(side_effect=_blocked))
    monkeypatch.setattr(service, "_fetch_ticker_snapshot", AsyncMock(side_effect=_blocked))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await asyncio.wait_for(client.get("/market/price/latest?symbol=SOXS"), timeout=0.5)
    assert response.status_code == 503
    assert "broker_request_timeout" in response.text


@pytest.mark.asyncio
async def test_saturated_history_gate_falls_back_and_releases_request_claim(service, monkeypatch):
    client = SimpleNamespace(get_historical_data=AsyncMock())
    service._historical_gate = service_module._HistoricalRequestGate(1)
    monkeypatch.setattr(service, "_prepare_adapter_qualified_contract", AsyncMock())
    monkeypatch.setattr(service, "_resolve_contract", AsyncMock(return_value=object()))
    monkeypatch.setattr(service, "_ensure_ib_client", AsyncMock(return_value=client))
    monkeypatch.setattr(service, "_fetch_ticker_snapshot", AsyncMock(return_value={
        "symbol": "SOXS", "last": 3.25, "timestamp": datetime.now(timezone.utc).isoformat(),
    }))
    async with service._historical_gate.acquire():
        price = await service._fetch_latest_price_snapshot(**_snapshot_args())
        assert price["price"] == 3.25
        assert service._historical_gate._active == 1
        assert all(claim.active_count == 0 for claim in service._live_request_claims.values())
    client.get_historical_data.assert_not_awaited()
    assert service._historical_gate._active == 0
