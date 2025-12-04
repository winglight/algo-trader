from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, Mapping, Tuple
from urllib.error import URLError
from urllib.request import Request as UrlRequest

import httpx
import pytest
from unittest.mock import AsyncMock

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketState
from pydantic import ValidationError

pytest.importorskip("fastapi")
pytest.importorskip("anyio")

import anyio
 

from server import (
    AppResources,
    AppSettings,
    ServiceDefinition,
    ServiceDocConfig,
    ServiceRegistry,
    ServiceStatus,
    create_app,
)
import server.routes.account as account_routes
import server.routes.data as data_routes
import server.routes.market as market_routes
from server.discovery import ServiceDiscoveryError, ServiceInstance
from server.account import (
    AccountMarketSubscriptionRecord,
    AccountMarketSubscriptionsResponse,
    AccountPosition,
    AccountPositionsResponse,
    AccountServiceClient,
    AccountSubscriptionStatus,
    AccountSummaryResponse,
)
from server.market_data import (
    BackfillManager,
    BackfillJob,
    MarketDataBarPayload,
    MarketDataCatalog,
    MarketDataPriceResponse,
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataSubscriptionConfig,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
    MarketDataSubscriptionSubscriber,
)
from server.orders import OrderRecordPayload, OrderServiceClient
from server.optimizer import OptimizerServiceClient, OptimizerServiceResponseError
from server.documentation import ServiceDocResult, summarise_openapi_spec
from server.pricing import PriceNormalizer
from server.risk import RiskServiceClient
from server.strategy import StrategyServiceClient
from server.services import RestartResult
from server.websocket import MARKET_DATA_BACKFILL_TOPIC_PREFIX, WebSocketHub
from src.server.routes.orders import _normalise_submission_payload
from queue_manager.queue import TaskQueue
from queue_manager.settings import QueueSettings
from src.app_logging.config import LoggingConfig
from src.server.routes.websocket import _json_safe
from src.strategy.scanner.models import ScannerScheduleConfig
from src.strategy.repository import StrategyRecord
from src.strategy.routes import router as strategy_router
from tests.common.market_data import (
    build_subscription_config_payload,
    build_subscription_start_payload,
)


HISTORICAL_START = datetime(2024, 1, 1, tzinfo=timezone.utc)
HISTORICAL_END = datetime(2024, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
KLINE_END = datetime(2024, 1, 1, 0, 1, 0, tzinfo=timezone.utc)


@pytest.fixture()
def app() -> TestClient:
    settings = AppSettings()
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        yield client


class _StubBackfillWorker:
    async def start(self) -> None:  # pragma: no cover - trivial stub
        return

    async def stop(self) -> None:  # pragma: no cover - trivial stub
        return


class _MissingServiceDiscovery:
    async def get_service(self, name: str) -> ServiceInstance | None:
        return None


class _StubMarketDataClient:
    def __init__(self) -> None:
        self._base_url = "http://market-data-service"

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, base_url: str | None) -> None:
        self._base_url = (base_url or "").rstrip("/")

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        source: str | None = None,
        force_ib: bool | None = None,
    ) -> MarketDataRangeResponse:
        start_dt = start or datetime(2024, 1, 1, tzinfo=timezone.utc)
        bars = [
            MarketDataBarPayload(
                timestamp=start_dt + timedelta(minutes=index),
                open=100.0 + index,
                high=101.0 + index,
                low=99.5 + index,
                close=100.5 + index,
                volume=10.0 + index,
            )
            for index in range(3)
        ]
        end_dt = end or bars[-1].timestamp
        return MarketDataRangeResponse(
            symbol=symbol,
            timeframe=timeframe or "bar_1m",
            count=len(bars),
            items=bars,
            start=start_dt,
            end=end_dt,
        )

    async def aclose(self) -> None:  # pragma: no cover - trivial stub
        return


class _StubHistoricalStorage:
    def __init__(self, base_dir: Path) -> None:
        self._base_dir = Path(base_dir)

    async def cache_bars(
        self,
        symbol: str,
        bars: Iterable[dict[str, object]],
        *,
        timeframe: str = "bar_1m",
    ) -> Path:
        sanitized = symbol.replace("/", "_")
        dataset_root = self._base_dir / timeframe
        bar_list = list(bars)
        if not bar_list:
            raise AssertionError("cache_bars received an empty bar collection")

        timestamp = None
        for entry in bar_list:
            candidate = getattr(entry, "timestamp", None)
            if candidate is None and isinstance(entry, Mapping):
                candidate = entry.get("timestamp")
            if candidate is not None:
                timestamp = candidate
                break

        if timestamp is None:
            raise AssertionError("cache_bars could not determine a partition date")

        if isinstance(timestamp, datetime) and timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        if not isinstance(timestamp, datetime):
            raise AssertionError("cache_bars expected datetime timestamps")

        partition_dir = dataset_root / sanitized / timestamp.strftime("%Y/%m/%d")
        partition_dir.mkdir(parents=True, exist_ok=True)
        file_path = partition_dir / "stub.parquet"
        file_path.write_text("stub", encoding="utf-8")
        return file_path


class _StubBackfillManager(BackfillManager):
    def __init__(
        self,
        queue: TaskQueue | None,
        catalog: MarketDataCatalog,
        storage: _StubHistoricalStorage,
        websocket_hub: WebSocketHub | None = None,
        publisher: Any | None = None,
    ) -> None:
        super().__init__(
            queue,
            catalog=catalog,
            websocket_hub=websocket_hub,
            publisher=publisher,
        )
        self._storage = storage

    async def run_backfill_job_with_service(
        self,
        job_id: str,
        *,
        client: MarketDataServiceClient,
        storage: _StubHistoricalStorage | None = None,
    ) -> BackfillJob:
        return await super().run_backfill_job_with_service(
            job_id,
            client=client,
            storage=self._storage,
        )


class _DelayedMarketDataClient(_StubMarketDataClient):
    def __init__(self, gate: asyncio.Event) -> None:
        super().__init__()
        self._gate = gate

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        source: str | None = None,
        force_ib: bool | None = None,
    ) -> MarketDataRangeResponse:
        await self._gate.wait()
        return await super().fetch_historical(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            source=source,
            force_ib=force_ib,
        )


class _StubPublisher:
    def __init__(self) -> None:
        self.publish = AsyncMock(return_value=1)


class _StubWebSocketConnection:
    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.sent: list[Mapping[str, Any]] = []

    async def send_json(self, message: Mapping[str, Any]) -> None:
        self.sent.append(dict(message))

    async def close(self, code: int = 1000) -> None:  # pragma: no cover - defensive stub
        return


@pytest.fixture()
def data_app(tmp_path) -> Iterator[Tuple[TestClient, TaskQueue, WebSocketHub]]:
    market_root = tmp_path / "market-data"
    (market_root / "bars" / "AAPL" / "2024" / "01" / "01").mkdir(parents=True)
    (market_root / "bars" / "AAPL" / "2024" / "01" / "01" / "AAPL_20240101_20240102.parquet").write_text(
        "data"
    )
    (market_root / "bars" / "AAPL" / "2024" / "02" / "01").mkdir(parents=True)
    (market_root / "bars" / "AAPL" / "2024" / "02" / "01" / "AAPL_20240201.parquet").write_text("data")
    (market_root / "quotes" / "MSFT" / "2024" / "03" / "01").mkdir(parents=True)
    (market_root / "quotes" / "MSFT" / "2024" / "03" / "01" / "MSFT_2024-03-01.parquet").write_text("data")

    queue = TaskQueue(QueueSettings(name="backfill"))
    catalog = MarketDataCatalog(base_path=market_root)
    storage = _StubHistoricalStorage(market_root)
    hub = WebSocketHub()
    hub.broadcast = AsyncMock()
    manager = _StubBackfillManager(queue, catalog, storage, websocket_hub=hub)

    settings = AppSettings(
        market_data_path=str(market_root),
        backfill_queue_name="backfill",
    )
    resources = AppResources(
        queues={"backfill": queue},
        market_data_catalog=catalog,
        backfill_manager=manager,
        market_data_client=_StubMarketDataClient(),
        backfill_worker=_StubBackfillWorker(),
        websocket_hub=hub,
    )
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        yield client, queue, hub


@pytest.fixture()
def logs_app(tmp_path) -> Iterator[Tuple[TestClient, Path]]:
    log_config = LoggingConfig(module_name="server", log_dir=tmp_path, json_format=True)
    log_path = log_config.resolve_log_path()
    entries = [
        {
            "timestamp": "2024-06-01 09:00:00,000",
            "level": "info",
            "logger": "server.app",
            "message": "application boot",
            "request_id": "req-1",
        },
        {
            "timestamp": "2024-06-01 09:05:00,000",
            "level": "warning",
            "logger": "server.worker",
            "message": "latency spike detected",
            "request_id": "req-2",
        },
        {
            "timestamp": "2024-06-01 09:06:00,000",
            "level": "ERROR",
            "logger": "server.worker",
            "message": "backfill task failed",
            "request_id": "req-3",
            "job": "backfill",
        },
        {
            "timestamp": "2024-06-01T09:07:00+00:00",
            "level": "INFO",
            "logger": "server.app",
            "message": "service ready",
            "request_id": "req-4",
        },
    ]
    with log_path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    resources = AppResources(logging_config=log_config)
    application = create_app(resources=resources)
    with TestClient(application) as client:
        yield client, log_path


def _build_market_transport() -> httpx.MockTransport:
    ticker_latest = {
        "subscription_id": "ES",
        "symbol": "ES",
        "timestamp": HISTORICAL_END.isoformat(),
        "last": 101.3,
        "bid": 101.2,
        "ask": 101.3,
        "mid_price": 101.3,
    }
    dom_latest = {
        "subscription_id": "ES",
        "symbol": "ES",
        "timestamp": HISTORICAL_END.isoformat(),
        "depth": 1,
        "bids": [{"price": 101.0, "size": 5.0, "position": 0}],
        "asks": [{"price": 101.3, "size": 4.0, "position": 0}],
    }
    bar_latest = {
        "subscription_id": "ES",
        "symbol": "ES",
        "timestamp": HISTORICAL_END.isoformat(),
        "open": 101.0,
        "high": 101.6,
        "low": 100.8,
        "close": 101.25,
        "volume": 15.0,
    }

    subscription_start_payload = build_subscription_start_payload(
        subscription_id="ES",
        symbol="ES",
        status="created",
        stop_allowed=True,
        symbol_state={
            "symbol": "ES",
            "sec_type": "FUT",
            "exchange": "CME",
            "currency": "USD",
            "local_symbol": "ESM4",
            "simplified": "ESM4",
        },
        subscribers=[
            {
                "stream": "market.ticker",
                "owner_id": "ws:client-a",
                "source": "websocket",
                "reference_count": 1,
                "metadata": dict(ticker_latest),
            },
            {
                "stream": "market.dom",
                "owner_id": "ws:client-b",
                "source": "websocket",
                "reference_count": 1,
                "metadata": dict(dom_latest),
            },
            {
                "stream": "market.bar",
                "owner_id": "ws:client-c",
                "source": "websocket",
                "reference_count": 2,
                "metadata": dict(bar_latest),
            },
        ],
        streams={
            "ticker": {
                "enabled": True,
                "subscribers": [
                    {
                        "stream": "market.ticker",
                        "owner_id": "ws:client-a",
                        "source": "websocket",
                        "metadata": dict(ticker_latest),
                    }
                ],
            },
            "dom": {
                "enabled": True,
                "subscribers": [
                    {
                        "stream": "market.dom",
                        "owner_id": "ws:client-b",
                        "source": "websocket",
                        "metadata": dict(dom_latest),
                    }
                ],
            },
            "bars": {
                "enabled": True,
                "subscribers": [
                    {
                        "stream": "market.bar",
                        "owner_id": "ws:client-c",
                        "source": "websocket",
                        "metadata": dict(bar_latest),
                    }
                ],
            },
        },
    )

    subscription_list_payload = [
        build_subscription_config_payload(
            subscription_id="ES",
            symbol="ES",
            enable_dom=True,
            enable_ticker=True,
            enable_bars=True,
            stop_allowed=True,
            subscribers=subscription_start_payload["subscribers"],
        )
    ]


    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/market/subscription/start":
            body = json.loads(request.content.decode())
            assert body["symbol"] == "ES"
            return httpx.Response(200, json=subscription_start_payload)
        if request.url.path == "/market/subscription/stop":
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "ES"
            assert body["source"] == body["owner_id"]
            return httpx.Response(
                202,
                json={
                    "subscription_id": body["subscription_id"],
                    "symbol": body.get("symbol", "ES"),
                    "enable_dom": bool(body.get("enable_dom") is True),
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
                },
            )
        if request.url.path == "/market/subscription":
            return httpx.Response(200, json=subscription_list_payload)
        if request.url.path == "/market/ticker/latest":
            assert params.get("subscription_id") == "ES"
            return httpx.Response(200, json=ticker_latest)
        if request.url.path == "/market/bar/latest":
            assert params.get("subscription_id") == "ES"
            return httpx.Response(200, json=bar_latest)
        if request.url.path == "/market/dom/latest":
            assert params.get("subscription_id") == "ES"
            return httpx.Response(200, json=dom_latest)
        if request.url.path == "/market/historical":
            assert params.get("symbol") == "ES"
            assert params.get("start") == HISTORICAL_START.isoformat()
            assert params.get("end") == HISTORICAL_END.isoformat()
            assert "timeframe" not in params
            payload = {
                "symbol": "ES",
                "timeframe": "bar_1s",
                "count": 1,
                "items": [
                    {
                        "timestamp": HISTORICAL_START.isoformat(),
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.5,
                        "close": 100.5,
                        "volume": 10.0,
                    }
                ],
                "start": HISTORICAL_START.isoformat(),
                "end": HISTORICAL_END.isoformat(),
            }
            return httpx.Response(200, json=payload)
        if request.url.path == "/market/kline":
            assert params.get("symbol") == "ES"
            assert params.get("interval_seconds") == "60"
            assert params.get("duration_seconds") == "120"
            assert params.get("end") == KLINE_END.isoformat()
            payload = {
                "symbol": "ES",
                "timeframe": "bar_1s",
                "interval_seconds": 60,
                "duration_seconds": 120,
                "count": 2,
                "items": [
                    {
                        "timestamp": HISTORICAL_START.isoformat(),
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.5,
                        "close": 100.5,
                        "volume": 20.0,
                    },
                    {
                        "timestamp": (HISTORICAL_START.replace(minute=1)).isoformat(),
                        "open": 101.0,
                        "high": 102.0,
                        "low": 100.5,
                        "close": 101.5,
                        "volume": 30.0,
                    },
                ],
                "end": KLINE_END.isoformat(),
            }
            return httpx.Response(200, json=payload)
        if request.url.path == "/market/availability":
            if params.get("symbol") == "UNKNOWN":
                payload = {
                    "symbol": "UNKNOWN",
                    "data_type": "bar_1s",
                    "file_count": 0,
                    "total_size": 0,
                    "start": None,
                    "end": None,
                    "status": "missing",
                    "suggested_start": HISTORICAL_START.isoformat(),
                    "suggested_end": HISTORICAL_END.isoformat(),
                    "pending_backfill": params.get("refresh") == "true",
                    "backfill_job_id": "auto-job" if params.get("refresh") == "true" else None,
                }
                return httpx.Response(200, json=payload)
            assert params.get("refresh") == "true"
            payload = {
                "symbol": "ES",
                "data_type": "bar_1s",
                "file_count": 2,
                "total_size": 1024,
                "start": HISTORICAL_START.isoformat(),
                "end": HISTORICAL_END.isoformat(),
                "status": "ready",
                "suggested_start": None,
                "suggested_end": None,
                "pending_backfill": False,
                "backfill_job_id": None,
            }
            return httpx.Response(200, json=payload)
        raise AssertionError(f"unexpected request path: {request.url.path}")

    return httpx.MockTransport(handler)


@pytest.fixture()
def market_app() -> Iterator[TestClient]:
    transport = _build_market_transport()
    client = MarketDataServiceClient(
        "http://market-service",
        transport=transport,
    )
    settings = AppSettings(market_data_service_url="http://market-service")
    resources = AppResources(market_data_client=client)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as test_client:
        yield test_client


@pytest.mark.anyio("asyncio")
async def test_market_data_client_subscription_methods() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription/start":
            body = json.loads(request.content.decode())
            assert body["symbol"] == "ES"
            return httpx.Response(
                200,
                json=build_subscription_start_payload(
                    subscription_id="ES",
                    symbol="ES",
                    streams={
                        "ticker": {
                            "enabled": True,
                            "subscribers": [
                                {
                                    "stream": "market.ticker",
                                    "owner_id": "ws:test",
                                    "metadata": {
                                        "subscription_id": "ES",
                                        "symbol": "ES",
                                        "timestamp": HISTORICAL_END.isoformat(),
                                        "last": 100.5,
                                        "bid": 100.25,
                                        "ask": 100.75,
                                    },
                                }
                            ],
                        }
                    },
                ),
            )
        if path == "/market/subscription/stop":
            body = json.loads(request.content.decode())
            assert body["subscription_id"] == "ES"
            assert body["source"] == body["owner_id"]
            return httpx.Response(
                202,
                json={
                    "subscription_id": body["subscription_id"],
                    "symbol": body.get("symbol", "ES"),
                    "enable_dom": bool(body.get("enable_dom") is True),
                    "enable_ticker": False,
                    "enable_bars": False,
                    "subscribers": [],
                    "dom_subscribers": [],
                    "ticker_subscribers": [],
                    "bar_subscribers": [],
                    "status": "stopped",
                },
            )
        if path == "/market/subscription":
            return httpx.Response(
                200,
                json=[
                    {
                        "subscription_id": "ES",
                        "symbol": "ES",
                        "sec_type": "FUT",
                        "enable_dom": True,
                        "enable_ticker": True,
                        "enable_bars": False,
                        "subscribers": [],
                    }
                ],
            )
        if path == "/market/ticker/latest":
            params = dict(request.url.params)
            assert params["subscription_id"] == "ES"
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "timestamp": HISTORICAL_END.isoformat(),
                    "last": 100.5,
                    "bid": 100.25,
                    "ask": 100.75,
                    "mid_price": 100.5,
                    "spread": 0.5,
                },
            )
        if path == "/market/bar/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "timestamp": HISTORICAL_END.isoformat(),
                    "open": 100.0,
                    "high": 100.75,
                    "low": 99.5,
                    "close": 100.5,
                    "volume": 15.0,
                },
            )
        if path == "/market/dom/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "timestamp": HISTORICAL_END.isoformat(),
                    "depth": 1,
                    "bids": [
                        {"price": 100.25, "size": 2.0, "market_maker": "MM1", "position": 0}
                    ],
                    "asks": [
                        {"price": 100.75, "size": 1.0, "market_maker": "MM2", "position": 0}
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    start_request = MarketDataSubscriptionStartRequest(
        symbol="ES",
        enable_bars=False,
        source="api",
    )
    start_response = await client.start_subscription(start_request)
    assert start_response.subscription_id == "ES"
    assert start_response.symbol_state is not None
    assert start_response.symbol_state.symbol == "ES"
    assert start_response.symbol_state.simplified == "ES"

    subscriptions = await client.list_subscriptions()
    assert len(subscriptions) == 1
    assert subscriptions[0].symbol == "ES"
    assert subscriptions[0].stop_allowed is True

    ticker = await client.fetch_latest_ticker("ES")
    assert ticker.last == pytest.approx(100.5)
    dump = ticker.model_dump()
    assert "price_scale" not in dump
    assert "price_scale_source" not in dump
    if ticker.metadata:
        assert "price_scale" not in ticker.metadata
        assert "price_scale_source" not in ticker.metadata

    price = await client.fetch_latest_price("ES")
    assert isinstance(price, MarketDataPriceResponse)
    assert price.price == pytest.approx(100.5)
    assert price.price_source == "last"
    assert price.metadata in (None, {})

    bar = await client.fetch_latest_bar("ES")
    assert bar.close == pytest.approx(100.5)
    bar_dump = bar.model_dump()
    assert "price_scale" not in bar_dump
    assert "price_scale_source" not in bar_dump

    dom = await client.fetch_latest_dom("ES")
    assert dom.depth == 1
    dom_dump = dom.model_dump()
    assert "price_scale" not in dom_dump
    assert "price_scale_source" not in dom_dump

    stop_request = MarketDataSubscriptionStopRequest(
        subscription_id="ES",
        symbol="ES",
        owner_id="api",
        source="api",
        enable_dom=False,
        enable_ticker=False,
        enable_bars=False,
    )
    stop_response = await client.stop_subscription(stop_request)
    assert stop_response.subscription.subscription_id == "ES"
    assert stop_response.subscription.enable_dom is False
    assert stop_response.subscription.enable_ticker is False
    assert stop_response.subscription.enable_bars is False

    await client.aclose()


@pytest.mark.parametrize(
    "payload, expected_message",
    [
        (
            {
                "subscription_id": "sub-id",
                "symbol": "ES",
                "owner_id": "alpha",
                "source": "api",
                "enable_dom": True,
            },
            "At least one enable_* flag must be set to False",
        ),
        (
            {
                "subscription_id": "sub-id",
                "symbol": "ES",
                "owner_id": "alpha",
                "source": "api",
            },
            "At least one enable_* flag must be set to False",
        ),
    ],
)
def test_market_data_stop_request_validation_errors(payload, expected_message) -> None:
    with pytest.raises(ValidationError) as excinfo:
        MarketDataSubscriptionStopRequest(**payload)
    assert expected_message in str(excinfo.value)


def test_market_data_stop_request_symbol_payload() -> None:
    request = MarketDataSubscriptionStopRequest(
        symbol="ES",
        owner_id="owner",
        source="api",
        enable_dom=False,
        enable_ticker=True,
        enable_bars=False,
    )
    payload = request.to_payload()
    assert payload == {
        "symbol": "ES",
        "owner_id": "owner",
        "source": "api",
        "enable_dom": False,
        "enable_ticker": True,
        "enable_bars": False,
    }


@pytest.mark.anyio("asyncio")
async def test_market_data_client_ignores_price_scale_metadata() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription/start":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "MNQ",
                    "status": "created",
                    "streams": {},
                    "subscribers": [],
                },
            )
        if path == "/market/subscription":
            return httpx.Response(
                200,
                json=[
                    {
                        "subscription_id": "MNQ",
                        "symbol": "MNQ",
                        "sec_type": "FUT",
                        "ticker_channel": "market.ticker.MNQ",
                    }
                ],
            )
        if path == "/market/ticker/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "MNQ",
                    "symbol": "MNQ",
                    "last": 20100.0,
                    "timestamp": "2024-05-01T00:00:00+00:00",
                    "price_scale": 0.5,
                    "price_scale_source": "rule.FUT:MNQ",
                    "metadata": {
                        "price_scale": 0.5,
                        "price_scale_source": "rule.FUT:MNQ",
                    },
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    start_request = MarketDataSubscriptionStartRequest(
        symbol="MNQ",
        enable_dom=False,
        source="api",
    )
    await client.start_subscription(start_request)

    ticker = await client.fetch_latest_ticker("MNQ")
    assert ticker.last == pytest.approx(20100.0)
    ticker_dump = ticker.model_dump()
    assert "price_scale" not in ticker_dump
    assert "price_scale_source" not in ticker_dump
    if ticker.metadata:
        assert "price_scale" not in ticker.metadata
        assert "price_scale_source" not in ticker.metadata

    price = await client.fetch_latest_price("MNQ")
    assert price.price == pytest.approx(20100.0)
    assert price.metadata in (None, {})

    await client.aclose()


@pytest.mark.anyio("asyncio")
async def test_market_data_client_handles_no_data_snapshots() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/market/subscription/start":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "status": "created",
                    "streams": {},
                    "subscribers": [],
                },
            )
        if path == "/market/ticker/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "status": "no_data",
                    "reason": "ib_no_data",
                },
            )
        if path == "/market/bar/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "status": "no_data",
                    "reason": "ib_no_data",
                    "timestamp": None,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                },
            )
        if path == "/market/dom/latest":
            return httpx.Response(
                200,
                json={
                    "subscription_id": "ES",
                    "symbol": "ES",
                    "status": "no_data",
                    "reason": "ib_no_data",
                    "depth": 5,
                    "bids": [],
                    "asks": [],
                },
            )
        if path == "/market/subscription":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = MarketDataServiceClient("http://market", transport=transport)

    start_request = MarketDataSubscriptionStartRequest(
        symbol="ES",
        enable_bars=False,
        source="api",
    )
    await client.start_subscription(start_request)

    ticker = await client.fetch_latest_ticker("ES")
    assert ticker.status == "no_data"
    assert ticker.reason == "ib_no_data"
    assert ticker.last is None

    price = await client.fetch_latest_price("ES")
    assert price.price is None
    assert price.price_source is None

    bar = await client.fetch_latest_bar("ES")
    assert bar.status == "no_data"
    assert bar.reason == "ib_no_data"
    assert bar.timestamp is None

    dom = await client.fetch_latest_dom("ES")
    assert dom.status == "no_data"
    assert dom.depth == 5

    await client.aclose()


@pytest.fixture()
def risk_app() -> Iterator[TestClient]:
    rule_payload = {
        "id": "1",
        "symbol": "MNQ",
        "enabled": True,
        "position_limit": {"max_net": 10},
        "stop_loss_price": 24500.0,
        "take_profit_price": 25500.0,
        "stop_loss_offset": -100.0,
        "take_profit_offset": 150.0,
        "loss_limit": {"max_unrealized": -500.0},
        "trailing_stop": {"price_distance": 80.0, "percent": 0.02},
    }

    event_payload = {
        "id": "1",
        "symbol": "MNQ",
        "message": "position limit exceeded",
        "level": "critical",
        "created_at": "2024-05-01T00:00:00+00:00",
        "metrics": {"unrealized_pnl": -250.0},
        "actions": [
            {
                "action": "close_position",
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 5,
                "description": "Exit position due to breach",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/risk/rules" and request.method == "GET":
            return httpx.Response(200, json={"items": [rule_payload]})
        if request.url.path == "/risk/rules" and request.method == "POST":
            body = json.loads(request.content.decode())
            if "id" not in body:
                body["id"] = rule_payload["id"]
            return httpx.Response(201, json={"rule": {**rule_payload, **body}})
        if request.url.path == "/risk/rules/1" and request.method == "GET":
            return httpx.Response(200, json={"rule": rule_payload})
        if request.url.path == "/risk/rules/1" and request.method == "PUT":
            payload = json.loads(request.content.decode())
            assert payload["id"] == "1"
            return httpx.Response(200, json={"rule": payload})
        if request.url.path == "/risk/rules/1" and request.method == "DELETE":
            return httpx.Response(status_code=204)
        if request.url.path == "/risk/evaluate/order":
            body = json.loads(request.content.decode())
            assert body["symbol"] == "MNQ"
            return httpx.Response(
                200,
                json={
                    "permitted": False,
                    "reason": "position limit",
                    "events": [event_payload],
                },
            )
        if request.url.path == "/risk/evaluate/position":
            body = json.loads(request.content.decode())
            assert body["quantity"] == 15
            return httpx.Response(200, json={"events": [event_payload]})
        if request.url.path == "/risk/events":
            params = dict(request.url.params)
            assert params.get("limit") == "100"
            return httpx.Response(200, json={"items": [event_payload]})
        if request.url.path == "/risk/rules/1/events":
            params = dict(request.url.params)
            assert params.get("action") == "close_position"
            return httpx.Response(200, json={"items": [event_payload]})
        if request.url.path == "/risk/metrics":
            return httpx.Response(
                200,
                json={
                    "total_events": 1,
                    "events_by_level": {"critical": 1},
                    "actions": {"close_position": 1},
                    "last_event_at": "2024-05-01T00:00:00+00:00",
                    "tracked_metrics": {"unrealized_pnl": -250.0},
                    "rules": {
                        "1": {
                            "id": "1",
                            "events": 1,
                            "last_event_at": "2024-05-01T00:00:00+00:00",
                            "levels": {"critical": 1},
                            "actions": {"close_position": 1},
                            "metrics": {"unrealized_pnl": -250.0},
                        }
                    },
                },
            )
        raise AssertionError(f"unexpected request path: {request.url.path}")

    transport = httpx.MockTransport(handler)
    client = RiskServiceClient(
        "http://risk-service",
        transport=transport,
        price_normalizer=PriceNormalizer(rules={"MNQ": 0.5}),
    )
    settings = AppSettings(
        risk_service_url="http://risk-service",
        price_normalization_rules={"MNQ": 0.5},
    )
    resources = AppResources(risk_client=client)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture()
def strategy_app() -> Iterator[tuple[TestClient, list[dict[str, Any]]]]:
    template_payload = {
        "identifier": "mean-reversion",
        "name": "MeanReversionStrategy",
        "description": "Demo mean reversion template",
        "parameters": {
            "lookback": {"type": "int", "default": 5},
            "threshold": {"type": "float", "default": 0.5},
        },
    }

    strategy_payload = {
        "id": 101,
        "name": "mean-reversion",
        "description": "Mean reversion demo",
        "enabled": True,
        "active": False,
        "skip_weekends": True,
        "windows": [{"start": "09:30:00", "end": "16:00:00"}],
        "parameters": [
            {"name": "lookback", "type": "int", "value": 5},
            {"name": "threshold", "type": "float", "value": 0.5},
        ],
        "symbol": "MNQ",
        "instrument": "MNQ",
    }

    updated_strategy_payload = {
        **strategy_payload,
        "skip_weekends": False,
        "windows": [{"start": "10:00:00", "end": "15:00:00"}],
        "symbol": "ES",
        "instrument": "ES",
    }

    performance_payload = {
        "summary": {"trade_count": 3, "total_pnl": 120.0},
        "orders": {
            "items": [
                {
                    "strategy_id": 101,
                    "name": "mean-reversion",
                    "timestamp": "2024-05-01T10:00:00+00:00",
                    "quantity": 1,
                    "price": 100.0,
                    "side": "BUY",
                    "pnl": 10.0,
                }
            ],
            "total": 1,
            "page": 2,
            "page_size": 10,
            "has_next": False,
        },
        "realtime": {"pnl": 12.5, "drawdown": -3.0},
    }

    metrics_payload = {"metrics": {"pnl": 12.5, "exposure": 100000.0}}

    summary_payload = {
        "id": 101,
        "name": "mean-reversion",
        "strategy_id": "mean-reversion",
        "strategy_type": "mean-reversion",
        "title": "Mean Reversion",
        "description": "Mean reversion demo",
        "enabled": True,
        "parameters": {"symbol": "MNQ"},
        "primary_symbol": "MNQ",
        "data_source": "market-data",
        "strategy_origin": "internal",
        "trigger_count": 5,
        "last_triggered_at": "2024-05-01T09:55:00+00:00",
        "created_at": "2024-05-01T09:00:00+00:00",
        "updated_at": "2024-05-01T10:00:00+00:00",
        "schedule": {
            "skip_weekends": True,
            "windows": [{"start": "09:30:00", "end": "16:00:00"}],
        },
    }

    runtime_payload = {
        "strategy_id": 101,
        "name": "mean-reversion",
        "status": {"active": False, "enabled": True},
        "snapshot": {
            "summary": {"pnl": 12.5},
            "refreshed_at": "2024-05-01T10:00:00+00:00",
        },
        "trigger_count": 5,
        "last_triggered_at": "2024-05-01T09:55:00+00:00",
    }

    runtime_payload["snapshot"]["telemetry"] = {
        "refreshed_at": "2024-05-01T10:00:00+00:00",
        "subscriptions": [
            {
                "symbol": "MNQ",
                "interval": "1m",
                "subscribed_at": "2024-05-01T09:50:00+00:00",
                "refreshed_at": "2024-05-01T10:00:00+00:00",
            }
        ],
        "signals": [
            {
                "timestamp": "2024-05-01T09:58:00+00:00",
                "side": "BUY",
                "stage": "dispatch",
                "quantity": 2,
                "risk": {"result": "pass"},
                "notes": "breakout detected",
            }
        ],
        "processing_log": [
            {
                "timestamp": "2024-05-01T09:57:30+00:00",
                "step": "risk-check",
                "metric": 0.8,
                "threshold": 0.5,
                "comparison": ">=",
                "passed": True,
                "stage": "evaluate",
            }
        ],
    }

    risk_payload = {
        "risk_settings": {
            "id": 77,
            "strategy_id": 101,
            "max_position": 2,
            "forbid_pyramiding": False,
            "loss_threshold": 2500.0,
            "loss_duration_minutes": 15,
            "notify_on_breach": True,
            "created_at": "2024-05-01T09:00:00+00:00",
            "updated_at": "2024-05-01T10:00:00+00:00",
        }
    }

    risk_logs_payload = {
        "strategy_id": 101,
        "page": 2,
        "page_size": 5,
        "total": 8,
        "has_next": True,
        "generated_at": "2024-05-01T11:00:00+00:00",
        "entries": [
            {
                "timestamp": "2024-05-01T10:30:00+00:00",
                "level": "WARNING",
                "action": "halt",
                "status": "triggered",
                "message": "Max position exceeded",
                "context": {"position": 12, "max_position": 10},
            }
        ],
    }

    detail_payload = {
        "strategy": strategy_payload,
        "config": summary_payload,
        "runtime": runtime_payload,
        "risk": risk_payload["risk_settings"],
    }

    candles_payload = {
        "strategy_id": 101,
        "id": 101,
        "name": "mean-reversion",
        "symbol": "MNQ",
        "candles": {
            "symbol": "MNQ",
            "interval": "5m",
            "interval_seconds": 300,
            "duration_seconds": 86400,
            "candles": [
                {
                    "timestamp": "2024-05-01T09:00:00+00:00",
                    "open": 100.0,
                    "high": 105.0,
                    "low": 99.5,
                    "close": 104.0,
                    "volume": 1200,
                }
            ],
            "signals": [],
            "source": {
                "symbol": "MNQ",
                "timeframe": "1m",
                "interval_seconds": 300,
                "duration_seconds": 86400,
                "count": 1,
            },
        },
    }

    scanner_schedule_state: dict[str, Any] = {
        "frequency": "daily",
        "time_of_day": "09:30:00",
        "timezone": "UTC",
        "weekdays": [0, 1, 2, 3, 4],
        "offset_seconds": 0,
    }
    scanner_template_state: dict[str, Any] = {
        "child_strategy_type": "scanner-child",
        "child_parameters": {"symbol": "MNQ"},
        "max_children": 5,
        "selection_limit": 5,
    }
    scanner_metadata_payload = {
        "instruments": ["FUT", "STK"],
        "locations": ["STK.US.MAJOR", "STK.US.MINOR"],
        "scanCodes": ["HOT_BY_VOLUME", "TOP_PERC_GAIN"],
    }

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        entry = {
            "path": request.url.path,
            "method": request.method,
            "params": dict(request.url.params),
        }
        if request.content:
            entry["json"] = json.loads(request.content.decode())
        captured.append(entry)

        if request.url.path == "/strategies/templates" and request.method == "GET":
            return httpx.Response(200, json={"templates": [template_payload]})
        if request.url.path == "/strategies" and request.method == "GET":
            return httpx.Response(200, json={"strategies": [strategy_payload]})
        if request.url.path == "/strategies" and request.method == "POST":
            body = entry.get("json", {})
            assert body["strategy_id"] == "mean-reversion"
            assert body["schedule"]["skip_weekends"] is True
            assert body["schedule"]["windows"] == [{"start": "09:30:00", "end": "16:00:00"}]
            assert body["symbol"] == "MNQ"
            assert body["instrument"] == "MNQ"
            return httpx.Response(201, json={"strategy": strategy_payload})
        if request.url.path == "/strategies/101" and request.method == "GET":
            return httpx.Response(200, json=detail_payload)
        if request.url.path == "/strategies/101" and request.method == "PUT":
            body = entry.get("json", {})
            assert body["strategy_id"] == "mean-reversion"
            assert body["symbol"] == "ES"
            assert body["instrument"] == "ES"
            return httpx.Response(200, json={"strategy": updated_strategy_payload})
        if request.url.path == "/strategies/101/start":
            assert entry["params"].get("ignore_schedule") == "true"
            strategy_payload["active"] = True
            return httpx.Response(200, json={"message": "strategy start requested"})
        if request.url.path == "/strategies/101/stop":
            strategy_payload["active"] = False
            return httpx.Response(200, json={"message": "strategy stop requested"})
        if request.url.path == "/strategies/101/parameters":
            body = entry.get("json", {})
            assert body["parameters"] == {"threshold": 0.7}
            return httpx.Response(200, json={"parameters": body["parameters"]})
        if request.url.path == "/strategies/101/schedule":
            body = entry.get("json", {})
            assert body["skip_weekends"] is False
            assert body["windows"] == [{"start": "10:00", "end": "15:00"}]
            return httpx.Response(200, json={"strategy": updated_strategy_payload})
        if request.url.path == "/strategies/101/scanner/schedule":
            body = entry.get("json", {})
            for key, value in body.items():
                if value is None:
                    scanner_schedule_state.pop(key, None)
                else:
                    scanner_schedule_state[key] = value
            schedule_model = ScannerScheduleConfig.from_mapping(scanner_schedule_state)
            return httpx.Response(
                200,
                json={
                    "message": "Scanner schedule updated",
                    "scanner_schedule": schedule_model.describe(),
                },
            )
        if request.url.path == "/strategies/101/summary":
            body = entry.get("json", {})
            if "primary_symbol" in body:
                summary_payload["primary_symbol"] = body["primary_symbol"]
            if "data_source" in body:
                summary_payload["data_source"] = body["data_source"]
            return httpx.Response(200, json={"summary": summary_payload})
        if request.url.path == "/strategies/101/scanner/template":
            body = entry.get("json", {})
            for key, value in body.items():
                if key == "child_parameters":
                    if value is None:
                        scanner_template_state["child_parameters"] = {}
                    elif isinstance(value, Mapping):
                        params = dict(scanner_template_state.get("child_parameters") or {})
                        params.update(dict(value))
                        scanner_template_state["child_parameters"] = params
                    else:
                        raise AssertionError("child_parameters must be a mapping")
                elif value is None:
                    scanner_template_state[key] = None
                else:
                    scanner_template_state[key] = value
            response_payload = {
                "message": "Scanner template updated",
                "child_strategy_type": scanner_template_state.get("child_strategy_type"),
                "child_parameters": dict(
                    scanner_template_state.get("child_parameters") or {}
                ),
                "max_children": scanner_template_state.get("max_children"),
                "selection_limit": scanner_template_state.get("selection_limit"),
            }
            return httpx.Response(200, json=response_payload)
        if request.url.path == "/strategy/scanner/metadata" and request.method == "GET":
            return httpx.Response(200, json=scanner_metadata_payload)
        if request.url.path == "/strategies/101/runtime":
            params = entry["params"]
            if params.get("refresh") == "true":
                runtime_payload["snapshot"]["refreshed_at"] = "2024-05-01T10:01:00+00:00"
            return httpx.Response(200, json=runtime_payload)
        if request.url.path == "/strategies/101/performance":
            params = entry["params"]
            assert params["period"] == "week"
            assert params["page"] == "2"
            assert params["page_size"] == "10"
            return httpx.Response(200, json=performance_payload)
        if request.url.path == "/strategies/101/metrics":
            return httpx.Response(200, json=metrics_payload)
        if request.url.path == "/strategies/101/risk-settings" and request.method == "GET":
            return httpx.Response(200, json=risk_payload)
        if request.url.path == "/strategies/101/risk-settings" and request.method == "POST":
            body = entry.get("json", {})
            risk_payload["risk_settings"].update(body)
            return httpx.Response(200, json=risk_payload)
        if request.url.path == "/strategies/101/risk-logs":
            params = entry["params"]
            assert params["page_size"] == "5"
            if "limit" in params:
                assert params["limit"] == "10"
            response_payload = {**risk_logs_payload, "page": int(params["page"]) }
            return httpx.Response(200, json=response_payload)
        if request.url.path == "/strategies/101/candles":
            params = entry["params"]
            assert params["interval"] == "5m"
            assert "dom" not in params
            assert "trend" not in params
            return httpx.Response(200, json=candles_payload)
        if request.url.path == "/strategies/101" and request.method == "DELETE":
            return httpx.Response(200, json={"status": "deleted"})
        raise AssertionError(f"unexpected request path: {request.url.path}")

    transport = httpx.MockTransport(handler)
    client = StrategyServiceClient(
        "http://strategy-service",
        transport=transport,
    )
    settings = AppSettings(strategy_service_url="http://strategy-service")
    resources = AppResources(strategy_client=client)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as test_client:
        yield test_client, captured


@pytest.fixture()
def strategy_subscription_app_factory() -> Callable[[Any], tuple[TestClient, StrategyRecord]]:
    def _factory(coordinator: Any) -> tuple[TestClient, StrategyRecord]:
        now = datetime(2024, 5, 1, tzinfo=timezone.utc)
        record = StrategyRecord(
            id=321,
            strategy_type="mean-reversion",
            strategy_origin="internal",
            title="mean-reversion",
            description="",
            file_path=None,
            enabled=True,
            parameters={},
            schedule=None,
            scanner_profile=None,
            scanner_schedule=None,
            scanner_filter_definitions=None,
            scanner_tag_filters=None,
            child_strategy_type=None,
            child_parameters={},
            max_children=None,
            selection_limit=None,
            primary_symbol=None,
            data_source=None,
            trigger_count=0,
            last_triggered_at=None,
            created_at=now,
            updated_at=now,
        )

        class _StubRepository:
            def __init__(self, strategy_record: StrategyRecord) -> None:
                self._record = strategy_record

            async def get_record(self, strategy_id: int) -> StrategyRecord | None:
                if strategy_id != self._record.id:
                    return None
                return self._record

        app = FastAPI()
        app.include_router(strategy_router)
        app.state.strategy_repository = _StubRepository(record)
        app.state.strategy_resources = SimpleNamespace(
            subscription_coordinator=coordinator
        )

        client = TestClient(app)
        return client, record

    return _factory


@pytest.fixture()
def slow_strategy_app() -> Iterator[TestClient]:
    strategy_payload = {
        "id": "slow-1",
        "name": "slow-strategy",
        "description": "Slow request strategy",
        "file_path": None,
        "enabled": True,
        "active": False,
        "skip_weekends": True,
        "windows": [],
        "parameters": [],
    }

    performance_payload = {
        "summary": {"trade_count": 1, "total_pnl": 42.0},
        "orders": {
            "items": [
                {
                    "strategy_id": "slow-1",
                    "name": "slow-strategy",
                    "timestamp": "2024-05-01T10:00:00+00:00",
                    "quantity": 1,
                    "price": 123.45,
                    "side": "BUY",
                    "pnl": 42.0,
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 50,
            "has_next": False,
        },
        "realtime": {"pnl": 42.0, "drawdown": -1.0},
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/strategies" and request.method == "POST":
            await anyio.sleep(0.05)
            return httpx.Response(201, json={"strategy": strategy_payload})
        if (
            request.url.path == "/strategies/slow-1/performance"
            and request.method == "GET"
        ):
            await anyio.sleep(0.05)
            params = request.url.params
            if params.get("period"):
                assert params["period"] == "day"
            return httpx.Response(200, json=performance_payload)
        raise AssertionError(f"unexpected request path: {request.url.path}")

    transport = httpx.MockTransport(handler)
    client = StrategyServiceClient(
        "http://strategy-service",
        timeout=0.01,
        long_request_timeout=0.2,
        transport=transport,
    )
    settings = AppSettings(
        strategy_service_url="http://strategy-service",
        strategy_request_timeout=0.01,
        strategy_long_request_timeout=0.2,
    )
    resources = AppResources(strategy_client=client)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture()
def optimizer_app() -> Iterator[tuple[TestClient, list[dict[str, Any]]]]:
    job_payload = {
        "id": "101",
        "legacy_job_id": "demo-job",
        "plan_id": "plan-1",
        "strategy_id": "mean-reversion",
        "objective": "sharpe",
        "status": "completed",
        "progress": 1.0,
        "created_at": "2024-06-14T00:00:00+00:00",
        "updated_at": "2024-06-14T00:05:00+00:00",
        "metadata": {"requested_by": "qa", "symbol": "ESM4", "plan_id": "plan-1"},
        "parameter_space": {"base": {"lookback": [5, 10]}, "features": {}},
        "result": {
            "best_parameters": {"lookback": 5},
            "summary": {"sharpe": 1.5},
            "samples": 20,
            "completed_at": "2024-06-14T00:05:00+00:00",
        },
    }
    result_payload = {
        "id": job_payload["id"],
        "legacy_job_id": job_payload["legacy_job_id"],
        "plan_id": "plan-1",
        "status": "completed",
        "result": job_payload["result"],
        "error": None,
    }
    coverage_payload = {
        "symbol": "ESM4",
        "storage_root": "/data/dom/ESM4",
        "file_count": 4,
        "displayed_files": 1,
        "total_rows": 86400,
        "earliest_iso": "2024-06-13T00:00:00+00:00",
        "latest_iso": "2024-06-14T00:00:00+00:00",
        "files": [
            {
                "file": "ESM4_20240614.ndjson",
                "path": "/data/dom/ESM4/2024/06/14/ESM4_20240614.ndjson",
                "rows": 43200,
                "size": 1024,
                "modified_iso": "2024-06-14T00:05:30+00:00",
                "start_iso": "2024-06-14T00:00:00+00:00",
                "end_iso": "2024-06-14T00:00:01+00:00",
            }
        ],
    }
    metadata_payload = {
        "base_metrics": ["sharpe", "sortino"],
        "feature_metrics": ["drawdown"],
        "algorithms": ["grid", "bayesian"],
        "defaults": {"algorithm": "grid"},
    }
    data_range_payload = {"start_date": "2024-06-01", "end_date": "2024-06-14"}
    plan_state: dict[str, Any] = {
        "id": "plan-1",
        "name": "Plan Alpha",
        "symbol": "ESM4",
        "algorithm": "grid",
        "base_metrics": ["sharpe"],
        "feature_metrics": ["drawdown"],
        "parameters": {"lookback": 5},
        "start_date": "2024-06-01",
        "end_date": "2024-06-14",
        "frequency_minutes": 60,
        "iterations": 100,
        "created_at": "2024-06-14T00:00:00+00:00",
        "updated_at": "2024-06-14T00:00:00+00:00",
        "is_active": False,
        "last_run_at": None,
    }
    plan_deleted = {"value": False}
    plan_reports: list[dict[str, Any]] = []

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        entry = {
            "path": request.url.path,
            "method": request.method,
            "params": dict(request.url.params),
        }
        if request.content:
            entry["json"] = json.loads(request.content.decode())
        captured.append(entry)

        if request.url.path == "/optimizer/tasks" and request.method == "POST":
            payload = entry.get("json", {})
            assert payload["strategy_id"] == "mean-reversion"
            assert payload["parameter_space"] == {"base": {"lookback": [5, 10]}, "features": {}}
            assert payload["objective"] == "sharpe"
            assert payload["plan_id"] == "plan-1"
            assert payload["metadata"]["plan_id"] == "plan-1"
            assert payload["job_id"] == job_payload["id"]
            return httpx.Response(202, json={"job": job_payload})
        if request.url.path == "/optimizer/tasks" and request.method == "GET":
            return httpx.Response(200, json={"items": [job_payload]})
        if request.url.path in {
            f"/optimizer/tasks/{job_payload['id']}",
            f"/optimizer/tasks/{job_payload['legacy_job_id']}",
        } and request.method == "GET":
            return httpx.Response(200, json={"job": job_payload})
        if request.url.path in {
            f"/optimizer/tasks/{job_payload['id']}/result",
            f"/optimizer/tasks/{job_payload['legacy_job_id']}/result",
        }:
            return httpx.Response(200, json=result_payload)
        if request.url.path in {
            f"/optimizer/tasks/{job_payload['id']}/stop",
            f"/optimizer/tasks/{job_payload['legacy_job_id']}/stop",
        } and request.method == "POST":
            return httpx.Response(200, json={"accepted": True, "status": "stopping"})
        if request.url.path in {
            f"/optimizer/tasks/{job_payload['id']}",
            f"/optimizer/tasks/{job_payload['legacy_job_id']}",
        } and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        if request.url.path == "/optimize/metadata" and request.method == "GET":
            return httpx.Response(200, json=metadata_payload)
        if request.url.path == "/optimize/dom/coverage" and request.method == "GET":
            symbol = request.url.params.get("symbol")
            if symbol == "FAIL":
                return httpx.Response(502, json={"detail": "downstream error"})
            if symbol != "ESM4":
                return httpx.Response(404, json={"detail": "missing"})
            return httpx.Response(200, json={"items": [coverage_payload]})
        if request.url.path == "/optimize/plans/data-range" and request.method == "GET":
            symbol = request.url.params.get("symbol")
            if symbol == "MISSING":
                return httpx.Response(404, json={"detail": "symbol not found"})
            return httpx.Response(200, json=data_range_payload)
        if request.url.path == "/optimize/parameter-groups" and request.method == "GET":
            payload = {
                "groups": {
                    "1h": [
                        {
                            "planId": plan_state["id"],
                            "planName": plan_state["name"],
                            "symbol": plan_state["symbol"],
                            "horizon": "1h",
                            "topBySharpe": {
                                "combinationIndex": 1,
                                "parameters": {"lookback": 5},
                                "sharpe": 1.5,
                                "totalReturn": 0.2,
                                "maxDrawdown": -0.1,
                                "horizonSharpeRatio": 1.4,
                            },
                            "metrics": {
                                "sharpeRatio": 1.5,
                                "totalReturn": 0.2,
                                "maxDrawdown": -0.1,
                                "score": 92.0,
                            },
                            "rankings": {
                                "sharpeRatio": 1,
                                "totalReturn": 2,
                                "maxDrawdown": 3,
                            },
                        }
                    ]
                }
            }
            return httpx.Response(200, json=payload)
        if request.url.path == "/optimize/plans" and request.method == "GET":
            if plan_deleted["value"]:
                return httpx.Response(200, json={"plans": []})
            return httpx.Response(200, json={"plans": [plan_state]})
        if request.url.path == "/optimize/plans" and request.method == "POST":
            payload = entry.get("json", {})
            plan_state.update(
                {
                    "name": payload.get("name", plan_state["name"]),
                    "symbol": payload.get("symbol", plan_state["symbol"]),
                    "algorithm": payload.get("algorithm", plan_state["algorithm"]),
                    "base_metrics": payload.get("base_metrics", plan_state["base_metrics"]),
                    "feature_metrics": payload.get("feature_metrics", plan_state["feature_metrics"]),
                    "parameters": payload.get("parameters", plan_state["parameters"]),
                    "frequency_minutes": payload.get("frequency_minutes", plan_state["frequency_minutes"]),
                    "iterations": payload.get("iterations", plan_state["iterations"]),
                }
            )
            plan_state["created_at"] = "2024-06-14T00:00:00+00:00"
            plan_state["updated_at"] = "2024-06-14T00:00:00+00:00"
            plan_state["is_active"] = False
            plan_state["last_run_at"] = None
            plan_deleted["value"] = False
            return httpx.Response(201, json={"plan": plan_state})
        if request.url.path.startswith("/optimize/plans/") and request.method == "PATCH":
            payload = entry.get("json", {})
            plan_state.update({key: value for key, value in payload.items() if value is not None})
            plan_state["updated_at"] = "2024-06-14T00:10:00+00:00"
            return httpx.Response(200, json={"plan": plan_state})
        if request.url.path.endswith("/start") and request.method == "POST":
            plan_state["is_active"] = True
            plan_state["updated_at"] = "2024-06-14T00:15:00+00:00"
            return httpx.Response(200, json={"plan": plan_state})
        if request.url.path.endswith("/stop") and request.method == "POST":
            plan_state["is_active"] = False
            plan_state["updated_at"] = "2024-06-14T00:20:00+00:00"
            return httpx.Response(200, json={"plan": plan_state})
        if request.url.path.endswith("/run") and request.method == "POST":
            plan_state["last_run_at"] = "2024-06-14T00:25:00+00:00"
            plan_state["updated_at"] = "2024-06-14T00:25:00+00:00"
            report = {
                "task_id": "task-1",
                "state": "running",
                "created_at": "2024-06-14T00:25:00+00:00",
                "completed_at": None,
                "report": {
                    "summary": {
                        "best_sharpe": 1.5,
                        "successful_combinations": 1,
                        "tested_combinations": 1,
                    },
                    "top_combinations": [
                        {
                            "index": 1,
                            "feature": "base",
                            "parameters": {"lookback": 5},
                            "metrics": {
                                "sharpe_ratio": 1.5,
                                "max_drawdown": 0.1,
                                "total_return": 0.2,
                                "score": 90,
                            },
                        }
                    ],
                    "results": [
                        {
                            "index": 1,
                            "feature": "base",
                            "parameters": {"lookback": 5},
                            "metrics": {
                                "sharpe_ratio": 1.5,
                                "max_drawdown": 0.1,
                                "total_return": 0.2,
                                "score": 90,
                            },
                        }
                    ],
                },
                "runtime": {"status": "running"},
                "message": None,
            }
            plan_reports.insert(0, report)
            return httpx.Response(200, json={"plan": plan_state, "report": report})
        if request.url.path.endswith("/reports") and request.method == "GET":
            return httpx.Response(200, json={"reports": plan_reports})
        if request.url.path.startswith("/optimize/plans/") and request.method == "DELETE":
            plan_deleted["value"] = True
            return httpx.Response(200, json={"deleted": True})
        raise AssertionError(f"unexpected optimizer request: {request.url.path}")

    transport = httpx.MockTransport(handler)
    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=transport,
    )
    previous_optimizer_url = os.environ.get("OPTIMIZER_SERVICE_URL")
    os.environ["OPTIMIZER_SERVICE_URL"] = "http://optimizer-service"
    try:
        settings = AppSettings(
            optimizer_service_url="http://optimizer-service",
            service_discovery_enabled=False,
        )
        resources = AppResources(optimizer_client=client)
        application = create_app(settings=settings, resources=resources)
        with TestClient(application) as test_client:
            yield test_client, captured
    finally:
        if previous_optimizer_url is None:
            os.environ.pop("OPTIMIZER_SERVICE_URL", None)
        else:
            os.environ["OPTIMIZER_SERVICE_URL"] = previous_optimizer_url


def _login_token(client: TestClient) -> str:
    response = client.post(
        "/login",
        json={"username": "admin", "password": "admin"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


def test_login_and_me_endpoint(app: TestClient) -> None:
    token = _login_token(app)

    unauthorized = app.get("/auth/me")
    assert unauthorized.status_code == 401

    me_response = app.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me_response.status_code == 200
    payload = me_response.json()
    assert payload["username"] == "admin"
    assert payload["roles"] == ["admin"]


def test_request_id_middleware_sets_header(app: TestClient) -> None:
    request_id = "test-request-id"
    response = app.get("/system/info", headers={"X-Request-ID": request_id})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == request_id
    assert response.json()["request_id"] == request_id


def test_market_data_proxy_routes(market_app: TestClient) -> None:
    token = _login_token(market_app)
    headers = {"Authorization": f"Bearer {token}"}

    for prefix in ("", "/api"):
        base = f"{prefix}/market" if prefix else "/market"
        historical = market_app.get(
            f"{base}/historical",
            params={
                "symbol": "ES",
                "start": HISTORICAL_START.isoformat(),
                "end": HISTORICAL_END.isoformat(),
            },
            headers=headers,
        )
        assert historical.status_code == 200
        hist_payload = historical.json()
        assert hist_payload["symbol"] == "ES"
        assert hist_payload["count"] == 1
        hist_timestamp = datetime.fromisoformat(
            hist_payload["items"][0]["timestamp"].replace("Z", "+00:00")
        )
        assert hist_timestamp == HISTORICAL_START

        kline = market_app.get(
            f"{base}/kline",
            params={
                "symbol": "ES",
                "interval_seconds": 60,
                "duration_seconds": 120,
                "end": KLINE_END.isoformat(),
            },
            headers=headers,
        )
        assert kline.status_code == 200
        kline_payload = kline.json()
        assert kline_payload["interval_seconds"] == 60
        assert kline_payload["count"] == 2

        availability = market_app.get(
            f"{base}/availability",
            params={"symbol": "ES", "refresh": True},
            headers=headers,
        )
        assert availability.status_code == 200
        availability_payload = availability.json()
        assert availability_payload["file_count"] == 2
        assert availability_payload["status"] == "ready"

    for prefix in ("", "/api"):
        base = f"{prefix}/market" if prefix else "/market"
        missing = market_app.get(
            f"{base}/availability",
            params={"symbol": "UNKNOWN"},
            headers=headers,
        )
        assert missing.status_code == 200
        missing_payload = missing.json()
        assert missing_payload["status"] == "missing"
        assert missing_payload["file_count"] == 0

        missing_refresh = market_app.get(
            f"{base}/availability",
            params={"symbol": "UNKNOWN", "refresh": True},
            headers=headers,
        )
        assert missing_refresh.status_code == 200
        missing_refresh_payload = missing_refresh.json()
        assert missing_refresh_payload["pending_backfill"] is True
        assert missing_refresh_payload["backfill_job_id"]


def test_market_subscription_routes(market_app: TestClient) -> None:
    token = _login_token(market_app)
    headers = {"Authorization": f"Bearer {token}"}

    request_payload = {
        "symbol": "ES",
        "sec_type": "FUT",
        "exchange": "CME",
        "currency": "USD",
        "source": "api",
    }

    for prefix in ("", "/api"):
        base = f"{prefix}/market" if prefix else "/market"
        start = market_app.post(
            f"{base}/subscription/start", json=request_payload, headers=headers
        )
        assert start.status_code == 200
        start_payload = start.json()
        subscription_id = start_payload["subscription_id"]
        assert subscription_id == "ES"
        streams = start_payload["streams"]
        assert set(streams) == {"dom", "ticker", "bars"}
        assert start_payload["stop_allowed"] is True
        assert start_payload["symbol_state"]["simplified"] == "ESM4"
        bar_subscribers = streams["bars"].get("subscribers") or []
        assert bar_subscribers
        bar_metadata = bar_subscribers[0].get("metadata") or {}
        assert bar_metadata["close"] == pytest.approx(101.25)
        ticker_subscribers = streams["ticker"].get("subscribers") or []
        assert ticker_subscribers
        ticker_metadata = ticker_subscribers[0].get("metadata") or {}
        assert ticker_metadata["mid_price"] == pytest.approx(101.3)
        subscriber_streams = {
            (lambda stream: "bars" if stream == "bar" else stream)(
                (entry.get("stream") or "").split(".")[-1]
            )
            for entry in start_payload["subscribers"]
        }
        assert subscriber_streams == {"ticker", "dom", "bars"}

        listing = market_app.get(f"{base}/subscription", headers=headers)
        assert listing.status_code == 200
        listing_payload = listing.json()
        assert listing_payload[0]["symbol"] == "ES"
        symbol_metadata = listing_payload[0].get("symbol_metadata") or {}
        assert symbol_metadata.get("simplified") in {"ESM4", "ES"}
        listing_streams = {
            (lambda stream: "bars" if stream == "bar" else stream)(
                (subscriber.get("stream") or "").split(".")[-1]
            )
            for subscriber in listing_payload[0]["subscribers"]
        }
        assert listing_streams == {"ticker", "dom", "bars"}
        assert {
            sub.get("stream", "").split(".")[-1]
            for sub in listing_payload[0]["dom_subscribers"]
        } == {"dom"}
        assert {
            sub.get("stream", "").split(".")[-1]
            for sub in listing_payload[0]["ticker_subscribers"]
        } == {"ticker"}
        assert {
            ("bars" if stream == "bar" else stream)
            for stream in (
                sub.get("stream", "").split(".")[-1]
                for sub in listing_payload[0]["bar_subscribers"]
            )
        } == {"bars"}

        ticker = market_app.get(
            f"{base}/ticker/latest",
            params={"subscription_id": subscription_id},
            headers=headers,
        )
        assert ticker.status_code == 200
        ticker_payload = ticker.json()
        assert ticker_payload["last"] == pytest.approx(101.3)
        assert "price_scale" not in ticker_payload
        assert "price_scale_source" not in ticker_payload
        if "metadata" in ticker_payload and ticker_payload["metadata"]:
            assert "price_scale" not in ticker_payload["metadata"]
            assert "price_scale_source" not in ticker_payload["metadata"]

        dom = market_app.get(
            f"{base}/dom/latest",
            params={"subscription_id": subscription_id},
            headers=headers,
        )
        assert dom.status_code == 200
        dom_payload = dom.json()
        assert dom_payload["depth"] == 1
        assert "price_scale" not in dom_payload
        assert "price_scale_source" not in dom_payload
        if "metadata" in dom_payload and dom_payload["metadata"]:
            assert "price_scale" not in dom_payload["metadata"]
            assert "price_scale_source" not in dom_payload["metadata"]
        assert dom_payload["bids"][0]["price"] == pytest.approx(101.0)

        bar = market_app.get(
            f"{base}/bar/latest",
            params={"subscription_id": subscription_id},
            headers=headers,
        )
        assert bar.status_code == 200
        bar_payload = bar.json()
        assert bar_payload["close"] == pytest.approx(101.25)
        assert "price_scale" not in bar_payload
        assert "price_scale_source" not in bar_payload

        price = market_app.get(
            f"{base}/price",
            params={"subscription_id": subscription_id},
            headers=headers,
        )
        assert price.status_code == 200
        price_payload = price.json()
        assert price_payload["price"] == pytest.approx(101.3)
        assert price_payload["price_source"] == "last"

        stop = market_app.post(
            f"{base}/subscription/stop",
            json={
                "subscription_id": subscription_id,
                "symbol": "ES",
                "owner_id": "api",
                "source": "api",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": False,
            },
            headers=headers,
        )
        assert stop.status_code == 202
        assert stop.json()["subscription_id"] == subscription_id


def test_active_market_subscriptions_merge_account_service(
    monkeypatch: pytest.MonkeyPatch, market_app: TestClient
) -> None:
    token = _login_token(market_app)
    headers = {"Authorization": f"Bearer {token}"}

    market_client: MarketDataServiceClient = market_app.app.state.market_data_client

    async def fake_list_subscriptions(self: MarketDataServiceClient) -> list[MarketDataSubscriptionConfig]:
        subscriber = MarketDataSubscriptionSubscriber(
            stream="ticker",
            owner_id="strategy-service",
            source="market-data-service",
            reference_count=1,
            metadata={"timeframe": "1m", "channel": "md"},
        )
        return [
            MarketDataSubscriptionConfig(
                subscription_id="md-1",
                symbol="ES",
                sec_type="FUT",
                exchange="CME",
                enable_dom=False,
                enable_ticker=True,
                enable_bars=False,
                metadata={"timeframe": "1m"},
                subscribers=[subscriber],
            )
        ]

    market_client.list_subscriptions = MethodType(fake_list_subscriptions, market_client)

    class StubAccountClient(AccountServiceClient):
        def __init__(self) -> None:
            super().__init__("http://account-service")

        async def fetch_market_subscriptions(self) -> AccountMarketSubscriptionsResponse:
            return AccountMarketSubscriptionsResponse(
                owner_id="account-service",
                count=1,
                updated_at=datetime.now(timezone.utc),
                items=[
                    AccountMarketSubscriptionRecord(
                        subscription_id="md-1",
                        symbol="ES",
                        owner_id="account-service",
                        streams=[
                            {
                                "stream_type": "ticker",
                                "enabled": True,
                                "owner_count": 1,
                                "metadata": {"timeframe": "1m"},
                                "subscribers": [
                                    {
                                        "owner_id": "account-service",
                                        "source": "account-service",
                                        "metadata": {"timeframe": "1m"},
                                    }
                                ],
                            }
                        ],
                        metadata={
                            "symbol": "ES",
                            "timeframe": "1m",
                            "source": "account-service",
                        },
                        requested_at=datetime.now(timezone.utc),
                        source="account-service",
                    )
                ],
            )

    stub_client = StubAccountClient()

    async def fake_get_account_client(request: Request):
        return stub_client, None

    monkeypatch.setattr(market_routes, "_get_account_client", fake_get_account_client)

    response = market_app.get("/market/subscription/active", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list)
    assert len(payload) == 1
    entry = payload[0]
    assert entry["subscription_id"] == "md-1"
    assert sorted(entry.get("sources") or []) == ["account-service", "market-data-service"]
    assert entry["metadata"]["symbol"] == "ES"
    assert entry.get("owner_count") == 2
    subscribers = {
        subscriber["owner_id"]: subscriber
        for subscriber in entry.get("subscribers", [])
    }
    assert "account-service" in subscribers
    assert subscribers["account-service"]["source"] == "account-service"
    assert subscribers["account-service"]["stream"] == "ticker"
    assert "strategy-service" in subscribers
    assert subscribers["strategy-service"]["stream"] == "ticker"
    assert sorted(entry.get("owners") or []) == ["account-service", "strategy-service"]
    streams = {
        stream.get("stream_type"): stream for stream in entry.get("streams", [])
    }
    assert "ticker" in streams
    ticker_stream = streams["ticker"]
    assert ticker_stream.get("enabled") is True
    assert ticker_stream.get("owner_count") == 2
    ticker_subscribers = ticker_stream.get("subscribers") or []
    assert sorted(sub.get("owner_id") for sub in ticker_subscribers) == [
        "account-service",
        "strategy-service",
    ]
    assert any(sub.get("source") == "account-service" for sub in ticker_subscribers)
    assert any(
        isinstance((sub.get("metadata") or {}).get("timeframe"), str)
        for sub in ticker_subscribers
    )


def test_risk_proxy_routes(risk_app: TestClient) -> None:
    token = _login_token(risk_app)
    headers = {"Authorization": f"Bearer {token}"}

    list_response = risk_app.get("/risk/rules", headers=headers)
    assert list_response.status_code == 200
    list_payload = list_response.json()["items"][0]
    assert list_payload["id"] == "1"
    assert list_payload["symbol"] == "MNQ"
    assert list_payload["stop_loss_price"] == pytest.approx(12250.0)
    assert list_payload["take_profit_price"] == pytest.approx(12750.0)
    assert list_payload["stop_loss_offset"] == pytest.approx(-50.0)
    assert list_payload["take_profit_offset"] == pytest.approx(75.0)
    assert list_payload["loss_limit"]["max_unrealized"] == pytest.approx(-250.0)
    assert list_payload["trailing_stop"]["price_distance"] == pytest.approx(40.0)
    assert list_payload["price_scale"] == pytest.approx(0.5)
    assert list_payload["price_scale_source"] == "rule.MNQ"

    get_response = risk_app.get("/risk/rules/1", headers=headers)
    assert get_response.status_code == 200
    rule_payload = get_response.json()["rule"]
    assert rule_payload["symbol"] == "MNQ"
    assert rule_payload["price_scale"] == pytest.approx(0.5)

    create_response = risk_app.post(
        "/risk/rules",
        json={"symbol": "MNQ", "position_limit": {"max_net": 10}},
        headers=headers,
    )
    assert create_response.status_code == 201
    assert create_response.json()["rule"]["price_scale"] == pytest.approx(0.5)

    create_without_id = risk_app.post(
        "/risk/rules",
        json={
            "symbol": "MNQ",
            "position_limit": {"max_net": 10},
        },
        headers=headers,
    )
    assert create_without_id.status_code == 201

    update_payload = {
        "id": "1",
        "symbol": "MNQ",
        "enabled": False,
        "position_limit": {"max_net": 5},
        "stop_loss_price": 25000.0,
    }
    update_response = risk_app.put(
        "/risk/rules/1",
        json=update_payload,
        headers=headers,
    )
    assert update_response.status_code == 200
    assert update_response.json()["rule"]["enabled"] is False
    assert update_response.json()["rule"]["stop_loss_price"] == pytest.approx(12500.0)

    delete_response = risk_app.delete("/risk/rules/1", headers=headers)
    assert delete_response.status_code == 204

    order_eval = risk_app.post(
        "/risk/evaluate/order",
        json={
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 10,
            "current_position": 5,
        },
        headers=headers,
    )
    assert order_eval.status_code == 200
    assert order_eval.json()["permitted"] is False
    assert order_eval.json()["events"][0]["id"] == "1"

    position_eval = risk_app.post(
        "/risk/evaluate/position",
        json={
            "symbol": "MNQ",
            "quantity": 15,
            "avg_cost": 100.0,
            "market_price": 95.0,
        },
        headers=headers,
    )
    assert position_eval.status_code == 200
    assert position_eval.json()["events"]
    assert position_eval.json()["events"][0]["id"] == "1"

    events_response = risk_app.get(
        "/risk/events",
        params={"limit": 100},
        headers=headers,
    )
    assert events_response.status_code == 200
    assert events_response.json()["items"]
    assert events_response.json()["items"][0]["id"] == "1"

    rule_events_response = risk_app.get(
        "/risk/rules/1/events",
        params={"limit": 50, "action": "close_position"},
        headers=headers,
    )
    assert rule_events_response.status_code == 200
    assert rule_events_response.json()["items"]
    assert rule_events_response.json()["items"][0]["id"] == "1"

    metrics_response = risk_app.get("/risk/metrics", headers=headers)
    assert metrics_response.status_code == 200
    payload = metrics_response.json()
    assert payload["total_events"] == 1
    assert payload["rules"]["1"]["id"] == "1"
    assert payload["rules"]["1"]["events"] == 1

    compat_metrics = risk_app.get("/api/risk/metrics", headers=headers)
    assert compat_metrics.status_code == 200


def test_strategy_proxy_routes(
    strategy_app: tuple[TestClient, list[dict[str, Any]]]
) -> None:
    client, captured = strategy_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    templates = client.get("/strategy/templates", headers=headers)
    assert templates.status_code == 200
    template_payload = templates.json()["templates"]
    identifiers = {entry["identifier"] for entry in template_payload}
    assert "mean-reversion" in identifiers
    assert "dom_momentum" in identifiers

    strategies = client.get("/strategy", headers=headers)
    assert strategies.status_code == 200
    assert strategies.json()["strategies"][0]["name"] == "mean-reversion"

    detail_response = client.get("/strategy/101", headers=headers)
    assert detail_response.status_code == 200
    assert detail_response.json()["config"]["primary_symbol"] == "MNQ"

    create_response = client.post(
        "/strategy",
        json={
            "strategy_id": "mean-reversion",
            "strategy_type": "mean-reversion",
            "title": "Mean Reversion",
            "description": "Mean reversion demo",
            "symbol": "MNQ",
            "instrument": "MNQ",
            "enabled": True,
            "parameters": {"threshold": 0.5},
            "schedule": {
                "skip_weekends": True,
                "windows": [{"start": "09:30:00", "end": "16:00:00"}],
            },
            "auto_start": False,
            "ignore_schedule": False,
        },
        headers=headers,
    )
    assert create_response.status_code == 201

    update_response = client.put(
        "/strategy/101",
        json={
            "strategy_id": "mean-reversion",
            "strategy_type": "mean-reversion",
            "title": "Mean Reversion",
            "description": "Updated description",
            "symbol": "ES",
            "instrument": "ES",
            "enabled": True,
            "parameters": {"threshold": 0.6},
            "schedule": {
                "skip_weekends": False,
                "windows": [{"start": "10:00:00", "end": "15:00:00"}],
            },
            "auto_start": False,
            "ignore_schedule": False,
        },
        headers=headers,
    )
    assert update_response.status_code == 200
    assert update_response.json()["strategy"]["symbol"] == "ES"

    summary_response = client.post(
        "/strategy/101/summary",
        json={"primary_symbol": "ES", "data_source": "market-data"},
        headers=headers,
    )
    assert summary_response.status_code == 200
    assert summary_response.json()["summary"]["primary_symbol"] == "ES"

    start_response = client.post(
        "/strategy/101/start",
        params={"ignore_schedule": True},
        headers=headers,
    )
    assert start_response.status_code == 200
    assert start_response.json()["strategy"]["active"] is True

    params_response = client.post(
        "/strategy/101/parameters",
        json={"parameters": {"threshold": 0.7}},
        headers=headers,
    )
    assert params_response.status_code == 200
    assert params_response.json()["parameters"]["threshold"] == 0.7

    schedule_response = client.post(
        "/strategy/101/schedule",
        json={
            "skip_weekends": False,
            "windows": [{"start": "10:00", "end": "15:00"}],
        },
        headers=headers,
    )
    assert schedule_response.status_code == 200
    assert schedule_response.json()["strategy"]["skip_weekends"] is False

    scanner_schedule_patch = {
        "frequency": "weekly",
        "time_of_day": "15:30:00",
        "timezone": "Europe/London",
        "weekdays": [1, "fri"],
        "offset_seconds": 120,
    }
    scanner_schedule_response = client.patch(
        "/strategy/101/scanner/schedule",
        json=scanner_schedule_patch,
        headers=headers,
    )
    assert scanner_schedule_response.status_code == 200
    scanner_schedule_payload = scanner_schedule_response.json()["scanner_schedule"]
    assert scanner_schedule_payload["frequency"] == "weekly"
    assert scanner_schedule_payload["timezone"] == "Europe/London"
    assert scanner_schedule_payload["time_of_day"] == "15:30:00"
    assert set(scanner_schedule_payload["weekdays"]) == {1, 4}
    assert scanner_schedule_payload["offset_seconds"] == 120

    scanner_template_patch = {
        "child_strategy_type": "scanner-child-v2",
        "child_parameters": {"order_quantity": 3},
        "max_children": 7,
        "selection_limit": 4,
    }
    scanner_template_response = client.put(
        "/strategy/101/scanner/child-config",
        json=scanner_template_patch,
        headers=headers,
    )
    assert scanner_template_response.status_code == 200
    scanner_template_payload = scanner_template_response.json()
    assert scanner_template_payload["child_strategy_type"] == "scanner-child-v2"
    assert scanner_template_payload["child_parameters"]["order_quantity"] == 3
    assert scanner_template_payload["child_parameters"]["symbol"] == "MNQ"
    assert scanner_template_payload["max_children"] == 7
    assert scanner_template_payload["selection_limit"] == 4

    metadata_response = client.get(
        "/strategy/scanner/metadata",
        headers=headers,
    )
    assert metadata_response.status_code == 200
    metadata_payload = metadata_response.json()
    assert metadata_payload["instruments"] == ["FUT", "STK"]
    assert metadata_payload["locations"] == ["STK.US.MAJOR", "STK.US.MINOR"]
    assert metadata_payload["scanCodes"] == ["HOT_BY_VOLUME", "TOP_PERC_GAIN"]

    legacy_metadata = client.get("/strategies/scanner/metadata", headers=headers)
    assert legacy_metadata.status_code == 200
    assert legacy_metadata.json()["scanCodes"] == ["HOT_BY_VOLUME", "TOP_PERC_GAIN"]

    compat_metadata = client.get("/api/strategy/scanner/metadata", headers=headers)
    assert compat_metadata.status_code == 200
    assert compat_metadata.json()["instruments"] == ["FUT", "STK"]

    runtime_response = client.get(
        "/strategy/101/runtime",
        params={"refresh": True},
        headers=headers,
    )
    assert runtime_response.status_code == 200
    runtime_body = runtime_response.json()
    assert runtime_body["strategy_id"] == 101
    assert runtime_body["name"] == "mean-reversion"
    assert runtime_body["status"]["enabled"] is True

    telemetry_response = client.get(
        "/strategy/101/telemetry",
        params={"refresh": True},
        headers=headers,
    )
    assert telemetry_response.status_code == 200
    telemetry_payload = telemetry_response.json()
    assert telemetry_payload["subscriptions"]
    assert telemetry_payload["subscriptions"][0]["symbol"] == "MNQ"
    assert telemetry_payload["signals"]
    assert telemetry_payload["signals"][0]["risk"]["result"] == "pass"
    assert telemetry_payload["processing_log"]
    assert telemetry_payload["processing_log"][0]["step"] == "risk-check"

    performance = client.get(
        "/strategy/101/performance",
        params={"period": "week", "page": 2, "page_size": 10},
        headers=headers,
    )
    assert performance.status_code == 200
    payload = performance.json()
    assert payload["summary"]["trade_count"] == 3
    assert payload["orders"]["page"] == 2
    assert payload["orders"]["items"][0]["strategy_id"] == 101
    assert payload["orders"]["items"][0]["name"] == "mean-reversion"

    metrics = client.get(
        "/strategy/101/metrics",
        headers=headers,
    )
    assert metrics.status_code == 200
    assert metrics.json()["metrics"]["pnl"] == 12.5

    risk_detail = client.get(
        "/strategy/101/risk-settings",
        headers=headers,
    )
    assert risk_detail.status_code == 200
    detail_risk_payload = risk_detail.json()["risk_settings"]
    assert detail_risk_payload["id"] == 77
    assert detail_risk_payload["strategy_id"] == 101
    assert detail_risk_payload["max_position"] == 2

    risk_logs = client.get(
        "/strategy/101/risk-logs",
        params={"page": 2, "page_size": 5, "limit": 10},
        headers=headers,
    )
    assert risk_logs.status_code == 200
    risk_logs_payload = risk_logs.json()
    assert risk_logs_payload["page"] == 2
    assert risk_logs_payload["page_size"] == 5
    assert risk_logs_payload["entries"][0]["message"] == "Max position exceeded"

    risk_update = client.post(
        "/strategy/101/risk-settings",
        json={"max_position": 3, "loss_threshold": 3000.0},
        headers=headers,
    )
    assert risk_update.status_code == 200
    update_risk_payload = risk_update.json()["risk_settings"]
    assert update_risk_payload["id"] == 77
    assert update_risk_payload["strategy_id"] == 101
    assert update_risk_payload["max_position"] == 3

    candles = client.get(
        "/strategy/101/candles",
        params={"interval": "5m"},
        headers=headers,
    )
    assert candles.status_code == 200
    candle_payload = candles.json()["candles"]
    assert candle_payload["candles"][0]["open"] == 100.0
    assert candle_payload["symbol"] == "MNQ"

    stop_response = client.post(
        "/strategy/101/stop",
        headers=headers,
    )
    assert stop_response.status_code == 200
    assert stop_response.json()["strategy"]["active"] is False

    delete_response = client.delete(
        "/strategy/101",
        headers=headers,
    )
    assert delete_response.status_code == 200
    assert delete_response.json()["status"] == "deleted"

    legacy_listing = client.get("/strategies", headers=headers)
    assert legacy_listing.status_code == 200
    assert legacy_listing.json()["strategies"][0]["name"] == "mean-reversion"

    legacy_detail = client.get("/strategies/101", headers=headers)
    assert legacy_detail.status_code == 200
    assert legacy_detail.json()["config"]["primary_symbol"] == "ES"

    legacy_child_config_response = client.put(
        "/strategies/101/scanner/child-config",
        json=scanner_template_patch,
        headers=headers,
    )
    assert legacy_child_config_response.status_code == 200
    legacy_child_payload = legacy_child_config_response.json()
    assert legacy_child_payload["child_strategy_type"] == "scanner-child-v2"
    assert legacy_child_payload["child_parameters"]["order_quantity"] == 3
    assert legacy_child_payload["max_children"] == 7
    assert legacy_child_payload["selection_limit"] == 4

    legacy_risk = client.get(
        "/strategies/101/risk-settings", headers=headers
    )
    assert legacy_risk.status_code == 200
    legacy_risk_payload = legacy_risk.json()["risk_settings"]
    assert legacy_risk_payload["id"] == 77
    assert legacy_risk_payload["strategy_id"] == 101
    assert legacy_risk_payload["max_position"] == 3

    legacy_risk_logs = client.get(
        "/strategies/101/risk-logs",
        params={"page": 1, "page_size": 5},
        headers=headers,
    )
    assert legacy_risk_logs.status_code == 200
    legacy_risk_logs_payload = legacy_risk_logs.json()
    assert legacy_risk_logs_payload["page"] == 1
    assert legacy_risk_logs_payload["entries"][0]["status"] == "triggered"

    legacy_candles = client.get(
        "/strategies/101/candles",
        params={"interval": "5m"},
        headers=headers,
    )
    assert legacy_candles.status_code == 200
    legacy_payload = legacy_candles.json()["candles"]
    assert legacy_payload["candles"][0]["open"] == 100.0
    assert legacy_payload["symbol"] == "MNQ"

    legacy_templates = client.get("/strategies/templates", headers=headers)
    assert legacy_templates.status_code == 200
    legacy_payload = legacy_templates.json()["templates"]
    legacy_identifiers = {entry["identifier"] for entry in legacy_payload}
    assert "mean-reversion" in legacy_identifiers
    assert "dom_momentum" in legacy_identifiers

    compat_templates = client.get("/api/strategy/templates", headers=headers)
    assert compat_templates.status_code == 200

    schedule_entries = [
        entry
        for entry in captured
        if entry["path"] == "/strategies/101/scanner/schedule"
    ]
    assert len(schedule_entries) == 1
    assert schedule_entries[0]["json"] == scanner_schedule_patch

    template_entries = [
        entry
        for entry in captured
        if entry["path"] == "/strategies/101/scanner/template"
    ]
    assert len(template_entries) == 2
    for entry in template_entries:
        assert entry["json"] == scanner_template_patch

    metadata_entries = [
        entry for entry in captured if entry["path"] == "/strategy/scanner/metadata"
    ]
    assert len(metadata_entries) == 1

    assert len(captured) == 32
    assert captured[0]["path"] == "/strategies/templates"
    assert captured[1]["path"] == "/strategies"
    assert captured[-1]["path"] == "/strategies/templates"


def test_strategy_create_allows_long_running_request(
    slow_strategy_app: TestClient,
) -> None:
    client = slow_strategy_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/strategy",
        json={
            "strategy_id": "slow-strategy",
            "strategy_type": "mean-reversion",
            "title": "Slow Strategy",
            "description": "Allow longer downstream processing",
            "symbol": "ES",
            "instrument": "ES",
            "enabled": True,
            "parameters": {},
            "schedule": {
                "skip_weekends": True,
                "windows": [{"start": "09:30:00", "end": "16:00:00"}],
            },
            "auto_start": False,
            "ignore_schedule": False,
        },
        headers=headers,
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["strategy"]["id"] == "slow-1"


def test_strategy_performance_allows_long_running_request(
    slow_strategy_app: TestClient,
) -> None:
    client = slow_strategy_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get(
        "/strategy/slow-1/performance",
        params={"period": "day"},
        headers=headers,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total_pnl"] == 42.0
    assert payload["orders"]["items"][0]["name"] == "slow-strategy"


def test_strategy_subscription_resync_success(
    strategy_subscription_app_factory: Callable[[Any], tuple[TestClient, StrategyRecord]]
) -> None:
    refresh_subscription = AsyncMock(return_value=True)
    coordinator = SimpleNamespace(refresh_subscription=refresh_subscription)
    client, record = strategy_subscription_app_factory(coordinator)

    with client:
        response = client.post(
            f"/strategies/{record.id}/subscription/resync"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "strategy_id": record.id,
        "strategy": record.name,
        "refreshed": True,
        "message": "Subscription refresh triggered",
    }
    refresh_subscription.assert_awaited_once_with(record.name)


def test_strategy_subscription_resync_rejected(
    strategy_subscription_app_factory: Callable[[Any], tuple[TestClient, StrategyRecord]]
) -> None:
    refresh_subscription = AsyncMock(return_value=False)
    coordinator = SimpleNamespace(refresh_subscription=refresh_subscription)
    client, record = strategy_subscription_app_factory(coordinator)

    with client:
        response = client.post(
            f"/strategies/{record.id}/subscription/resync"
        )

    assert response.status_code == 503
    payload = response.json()
    assert payload["strategy_id"] == record.id
    assert payload["strategy"] == record.name
    assert payload["refreshed"] is False
    assert "declined" in payload["message"]
    refresh_subscription.assert_awaited_once_with(record.name)


def test_strategy_subscription_resync_exception(
    strategy_subscription_app_factory: Callable[[Any], tuple[TestClient, StrategyRecord]]
) -> None:
    refresh_subscription = AsyncMock(side_effect=RuntimeError("service unavailable"))
    coordinator = SimpleNamespace(refresh_subscription=refresh_subscription)
    client, record = strategy_subscription_app_factory(coordinator)

    with client:
        response = client.post(
            f"/strategies/{record.id}/subscription/resync"
        )

    assert response.status_code == 502
    payload = response.json()
    assert payload["strategy_id"] == record.id
    assert payload["strategy"] == record.name
    assert payload["refreshed"] is False
    assert "service unavailable" in payload["message"]
    refresh_subscription.assert_awaited_once_with(record.name)


def test_optimizer_proxy_routes(
    optimizer_app: tuple[TestClient, list[dict[str, Any]]]
) -> None:
    client, captured = optimizer_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    unauthorized = client.get("/optimizer/tasks")
    assert unauthorized.status_code == 401

    submission = client.post(
        "/optimizer/tasks",
        json={
            "strategy_id": "mean-reversion",
            "parameter_space": {"base": {"lookback": [5, 10]}},
            "objective": "sharpe",
            "metadata": {"requested_by": "qa", "plan_id": "plan-1"},
            "plan_id": "plan-1",
            "id": "101",
        },
        headers=headers,
    )
    assert submission.status_code == 202
    job_payload = submission.json()["job"]
    canonical_id = job_payload["id"]
    assert canonical_id == "101"
    assert canonical_id.isdigit()
    assert job_payload["legacy_job_id"] == "demo-job"
    assert job_payload["job_id"] == "demo-job"
    assert job_payload["plan_id"] == "plan-1"
    assert job_payload["status"] == "completed"

    metadata = client.get("/optimizer/metadata", headers=headers)
    assert metadata.status_code == 200
    metadata_body = metadata.json()
    assert metadata_body["algorithms"] == ["grid", "bayesian"]
    assert metadata_body["defaults"]["algorithm"] == "grid"

    listing = client.get("/optimizer/tasks", headers=headers)
    assert listing.status_code == 200
    listing_items = listing.json()["items"]
    assert listing_items
    assert listing_items[0]["id"] == canonical_id
    assert listing_items[0]["legacy_job_id"] == "demo-job"
    assert listing_items[0]["job_id"] == "demo-job"

    detail = client.get(f"/optimizer/tasks/{canonical_id}", headers=headers)
    assert detail.status_code == 200
    detail_payload = detail.json()["job"]
    assert detail_payload["id"] == canonical_id
    assert detail_payload["job_id"] == "demo-job"
    assert detail_payload["progress"] == 1.0

    legacy_detail = client.get("/optimizer/tasks/demo-job", headers=headers)
    assert legacy_detail.status_code == 200
    assert legacy_detail.json()["job"]["id"] == canonical_id

    result = client.get(f"/optimizer/tasks/{canonical_id}/result", headers=headers)
    assert result.status_code == 200
    result_payload = result.json()
    assert result_payload["id"] == canonical_id
    assert result_payload["id"].isdigit()
    assert result_payload["legacy_job_id"] == "demo-job"
    assert result_payload["job_id"] == "demo-job"
    assert result_payload["result"]["best_parameters"]["lookback"] == 5
    assert result_payload["plan_id"] == "plan-1"

    stop_response = client.post(
        f"/optimizer/tasks/{canonical_id}/stop",
        headers=headers,
    )
    assert stop_response.status_code == 200
    stop_payload = stop_response.json()
    assert stop_payload["accepted"] is True
    assert stop_payload["status"] == "stopping"

    delete_response = client.delete(
        f"/optimizer/tasks/{canonical_id}",
        headers=headers,
    )
    assert delete_response.status_code == 200
    assert delete_response.json() == {"deleted": True}

    coverage = client.get(
        "/optimizer/dom/coverage",
        params={"symbol": "ESM4", "limit": 10},
        headers=headers,
    )
    assert coverage.status_code == 200
    payload = coverage.json()
    assert payload["items"][0]["symbol"] == "ESM4"
    assert payload["items"][0]["status"] == "available"
    assert payload["items"][0]["samples"] == 86400

    coverage_fail = client.get(
        "/optimizer/dom/coverage",
        params={"symbol": "FAIL"},
        headers=headers,
    )
    assert coverage_fail.status_code == 502
    assert coverage_fail.json()["detail"] == "downstream error"

    created_plan = client.post(
        "/optimizer/plans",
        json={
            "name": "Plan Beta",
            "symbol": "ESM4",
            "frequency_minutes": 30,
        },
        headers=headers,
    )
    assert created_plan.status_code == 201
    plan_id = created_plan.json()["plan"]["id"]
    assert created_plan.json()["plan"]["name"] == "Plan Beta"

    plan_listing = client.get("/optimizer/plans", headers=headers)
    assert plan_listing.status_code == 200
    assert plan_listing.json()["plans"][0]["id"] == plan_id

    plan_update = client.patch(
        f"/optimizer/plans/{plan_id}",
        json={"iterations": 200},
        headers=headers,
    )
    assert plan_update.status_code == 200
    assert plan_update.json()["plan"]["iterations"] == 200

    data_range = client.get(
        "/optimizer/plans/data-range",
        params={"symbol": "ESM4"},
        headers=headers,
    )
    assert data_range.status_code == 200
    assert data_range.json()["start_date"] == "2024-06-01"
    assert data_range.json()["end_date"] == "2024-06-14"

    parameter_groups = client.get(
        "/optimizer/parameter-groups",
        headers=headers,
    )
    assert parameter_groups.status_code == 200
    groups_payload = parameter_groups.json()
    assert "1h" in groups_payload["groups"]
    group_entry = groups_payload["groups"]["1h"][0]
    assert group_entry["planId"] == plan_id
    assert group_entry["rankings"]["sharpeRatio"] == 1

    plan_start = client.post(f"/optimizer/plans/{plan_id}/start", headers=headers)
    assert plan_start.status_code == 200
    assert plan_start.json()["plan"]["is_active"] is True

    plan_run = client.post(f"/optimizer/plans/{plan_id}/run", headers=headers)
    assert plan_run.status_code == 200
    assert plan_run.json()["report"]["task_id"] == "task-1"

    plan_reports = client.get(
        f"/optimizer/plans/{plan_id}/reports", headers=headers
    )
    assert plan_reports.status_code == 200
    assert plan_reports.json()["reports"][0]["state"] == "running"

    plan_stop = client.post(f"/optimizer/plans/{plan_id}/stop", headers=headers)
    assert plan_stop.status_code == 200
    assert plan_stop.json()["plan"]["is_active"] is False

    plan_delete = client.delete(f"/optimizer/plans/{plan_id}", headers=headers)
    assert plan_delete.status_code == 200
    assert plan_delete.json()["deleted"] is True

    after_delete = client.get("/optimizer/plans", headers=headers)
    assert after_delete.status_code == 200
    assert after_delete.json()["plans"] == []

    compat_groups = client.get("/api/parameter-groups", headers=headers)
    assert compat_groups.status_code == 200
    assert compat_groups.json() == groups_payload

    compat_listing = client.get("/api/optimizer/tasks", headers=headers)
    assert compat_listing.status_code == 200
    compat_items = compat_listing.json().get("items", [])
    assert compat_items and compat_items[0]["plan_id"] == "plan-1"
    assert compat_items[0]["job_id"] == "demo-job"
    assert compat_items[0]["legacy_job_id"] == "demo-job"
    assert compat_items[0]["id"] == canonical_id
    assert compat_items[0]["id"].isdigit()

    compat_metadata = client.get("/api/optimizer/metadata", headers=headers)
    assert compat_metadata.status_code == 200
    assert compat_metadata.json()["base_metrics"] == ["sharpe", "sortino"]

    compat_coverage = client.get(
        "/api/optimizer/dom/coverage",
        params={"symbol": "ESM4"},
        headers=headers,
    )
    assert compat_coverage.status_code == 200

    submit_entry = next(
        entry for entry in captured if entry["path"] == "/optimizer/tasks" and entry["method"] == "POST"
    )
    assert submit_entry["json"]["parameter_space"] == {"base": {"lookback": [5, 10]}, "features": {}}
    assert submit_entry["json"]["plan_id"] == "plan-1"
    assert submit_entry["json"]["metadata"]["plan_id"] == "plan-1"
    assert submit_entry["json"]["job_id"] == "101"

    coverage_entry = next(
        entry
        for entry in captured
        if entry["path"] == "/optimize/dom/coverage" and entry["method"] == "GET"
    )
    assert coverage_entry["params"]["symbol"] == "ESM4"
    assert coverage_entry["params"]["limit"] == "10"

    plan_create_entry = next(
        entry
        for entry in captured
        if entry["path"] == "/optimize/plans" and entry["method"] == "POST"
    )
    assert plan_create_entry["json"]["name"] == "Plan Beta"

    plan_run_entry = next(
        entry
        for entry in captured
        if entry["path"] == f"/optimize/plans/{plan_id}/run" and entry["method"] == "POST"
    )
    assert plan_run_entry["path"].endswith("/run")

    stop_entry = next(
        entry
        for entry in captured
        if entry["path"] == f"/optimizer/tasks/{job_payload['id']}/stop" and entry["method"] == "POST"
    )
    assert stop_entry["path"].endswith("/stop")

    metadata_entry = next(
        entry
        for entry in captured
        if entry["path"] == "/optimize/metadata" and entry["method"] == "GET"
    )
    assert metadata_entry["params"] == {}

    parameter_group_entries = [
        entry
        for entry in captured
        if entry["path"] == "/optimize/parameter-groups" and entry["method"] == "GET"
    ]
    assert len(parameter_group_entries) >= 2
    assert parameter_group_entries[0]["params"] == {}

    range_entry = next(
        entry
        for entry in captured
        if entry["path"] == "/optimize/plans/data-range" and entry["method"] == "GET"
    )
    assert range_entry["params"]["symbol"] == "ESM4"

    settings = client.app.state.settings  # type: ignore[attr-defined]
    assert any(doc.name == "optimizer" for doc in settings.service_docs)
    assert "optimizer.progress" in settings.websocket_channels


def test_optimizer_dom_coverage_route_normalizes_summary() -> None:
    available_summary = {
        "symbol": "ESM4",
        "storage_root": "/data/dom/ESM4",
        "file_count": 2,
        "displayed_files": 1,
        "total_rows": 120,
        "earliest_iso": "2024-06-13T00:00:00Z",
        "latest_iso": "2024-06-14T00:00:00+00:00",
        "files": [
            {
                "file": "ESM4_20240614.ndjson",
                "path": "/data/dom/ESM4/2024/06/14/ESM4_20240614.ndjson",
                "rows": 60,
                "size": 2048,
                "modified_iso": "2024-06-14T00:05:00Z",
                "start_iso": "2024-06-14T00:00:00Z",
                "end_iso": "2024-06-14T00:00:01Z",
            }
        ],
    }
    missing_summary = {
        "symbol": "NQM4",
        "storage_root": "/data/dom/NQM4",
        "file_count": 0,
        "displayed_files": 0,
        "total_rows": 0,
        "earliest_iso": None,
        "latest_iso": None,
        "files": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/optimize/dom/coverage"
        return httpx.Response(200, json={"items": [available_summary, missing_summary]})

    client = OptimizerServiceClient(
        "http://optimizer-service",
        transport=httpx.MockTransport(handler),
    )
    settings = AppSettings(optimizer_service_url="http://optimizer-service")
    resources = AppResources(optimizer_client=client)
    application = create_app(settings=settings, resources=resources)

    with TestClient(application) as http_client:
        token = _login_token(http_client)
        response = http_client.get(
            "/optimizer/dom/coverage",
            params={"symbol": "ESM4", "limit": 5},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 2

    available = items[0]
    assert available["symbol"] == "ESM4"
    assert available["status"] == "available"
    assert available["samples"] == 120
    assert datetime.fromisoformat(available["start_at"]) == datetime(
        2024, 6, 13, tzinfo=timezone.utc
    )
    assert datetime.fromisoformat(available["end_at"]) == datetime(
        2024, 6, 14, tzinfo=timezone.utc
    )
    assert datetime.fromisoformat(available["generated_at"]) == datetime(
        2024, 6, 14, 0, 5, tzinfo=timezone.utc
    )

    missing = items[1]
    assert missing["symbol"] == "NQM4"
    assert missing["status"] == "missing"
    assert missing["samples"] == 0
    assert missing["start_at"] is None
    assert missing["end_at"] is None
    assert missing["generated_at"] is None


def test_optimizer_plan_data_range_not_found(
    optimizer_app: tuple[TestClient, list[dict[str, Any]]]
) -> None:
    client, _ = optimizer_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    missing = client.get(
        "/optimizer/plans/data-range",
        params={"symbol": "MISSING"},
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "symbol not found"


def test_optimizer_parameter_groups_downstream_error(
    optimizer_app: tuple[TestClient, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = optimizer_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    async def _raise_error(self: OptimizerServiceClient) -> None:
        raise OptimizerServiceResponseError(502, "downstream error")

    monkeypatch.setattr(
        OptimizerServiceClient,
        "list_parameter_groups",
        _raise_error,
    )

    response = client.get("/optimizer/parameter-groups", headers=headers)

    assert response.status_code == 502
    assert response.json()["detail"] == "downstream error"


def test_system_logs_returns_paginated_entries(
    logs_app: Tuple[TestClient, Path]
) -> None:
    client, log_path = logs_app
    response = client.get("/system/logs?page=1&page_size=2")
    assert response.status_code == 200
    payload = response.json()

    assert payload["pagination"]["total"] == 4
    assert payload["pagination"]["page"] == 1
    assert payload["pagination"]["page_size"] == 2
    assert payload["pagination"]["has_next"] is True
    assert payload["available_levels"] == ["ERROR", "INFO", "WARNING"]
    assert payload["source"]["path"] == str(log_path)

    entries = payload["entries"]
    assert len(entries) == 2
    assert entries[0]["sequence"] > entries[1]["sequence"]
    assert entries[0]["message"] == "service ready"
    assert entries[0]["level"] == "INFO"
    assert entries[1]["message"] == "backfill task failed"
    assert entries[1]["context"]["job"] == "backfill"
    assert payload["latest_sequence"] == entries[0]["sequence"]


def test_system_logs_supports_filters(logs_app: Tuple[TestClient, Path]) -> None:
    client, _ = logs_app

    level_response = client.get("/system/logs?level=error")
    assert level_response.status_code == 200
    level_payload = level_response.json()
    assert len(level_payload["entries"]) == 1
    assert level_payload["entries"][0]["level"] == "ERROR"

    range_response = client.get("/system/logs?start=2024-06-01T09:05:30Z")
    assert range_response.status_code == 200
    range_payload = range_response.json()
    assert len(range_payload["entries"]) == 2
    cutoff = datetime.fromisoformat("2024-06-01T09:05:30+00:00")
    assert all(
        datetime.fromisoformat(entry["timestamp"]) >= cutoff
        for entry in range_payload["entries"]
    )

    search_response = client.get("/system/logs?search=backfill")
    assert search_response.status_code == 200
    search_payload = search_response.json()
    assert len(search_payload["entries"]) == 1
    assert search_payload["entries"][0]["message"] == "backfill task failed"


def test_system_logs_stream_returns_incremental_entries(
    logs_app: Tuple[TestClient, Path]
) -> None:
    client, log_path = logs_app

    initial = client.get("/system/logs?page=1&page_size=2")
    assert initial.status_code == 200
    initial_payload = initial.json()
    last_sequence = initial_payload["latest_sequence"]
    assert isinstance(last_sequence, int)

    new_entry = {
        "timestamp": "2024-06-01T09:08:00+00:00",
        "level": "INFO",
        "logger": "server.worker",
        "message": "scheduler heartbeat",
        "request_id": "req-5",
    }
    with log_path.open("a", encoding="utf-8") as handle:
        json.dump(new_entry, handle, ensure_ascii=False)
        handle.write("\n")

    stream_response = client.get(f"/system/logs/stream?after_sequence={last_sequence}")
    assert stream_response.status_code == 200
    stream_payload = stream_response.json()
    assert stream_payload["entries"], stream_payload
    assert stream_payload["entries"][0]["message"] == "scheduler heartbeat"
    assert stream_payload["latest_sequence"] > last_sequence
    assert stream_payload["available_levels"] == ["ERROR", "INFO", "WARNING"]

    repeat_response = client.get(
        f"/system/logs/stream?after_sequence={stream_payload['latest_sequence']}"
    )
    assert repeat_response.status_code == 200
    repeat_payload = repeat_response.json()
    assert repeat_payload["entries"] == []


def test_system_logs_stream_respects_filters(logs_app: Tuple[TestClient, Path]) -> None:
    client, _ = logs_app

    error_stream = client.get("/system/logs/stream?level=error")
    assert error_stream.status_code == 200
    error_payload = error_stream.json()
    assert len(error_payload["entries"]) == 1
    assert error_payload["entries"][0]["level"] == "ERROR"

    range_stream = client.get("/system/logs/stream?start=2024-06-01T09:06:30Z")
    assert range_stream.status_code == 200
    range_payload = range_stream.json()
    assert all(
        datetime.fromisoformat(entry["timestamp"]) >= datetime.fromisoformat("2024-06-01T09:06:30+00:00")
        for entry in range_payload["entries"]
    )


def test_system_logs_requires_logging_configuration() -> None:
    application = create_app(resources=AppResources())
    with TestClient(application) as client:
        response = client.get("/system/logs")
        assert response.status_code == 503


def test_system_services_reports_discovery_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCOUNT_SERVICE_URL", "http://account-env")

    resources = AppResources(service_discovery=_MissingServiceDiscovery())
    application = create_app(resources=resources)

    with TestClient(application) as client:
        response = client.get("/system/services")

        assert response.status_code == 200
        payload = response.json()

        discovery = payload.get("discovery")
        assert isinstance(discovery, dict)
        assert "account" in discovery.get("missing", [])

        app_settings = client.app.state.settings
        assert app_settings.account_service_url is None
        assert client.app.state.account_client is None


def test_docs_aggregation(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"openapi": "3.1.0", "info": {"title": "Orders API"}}

    class DummyResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def read(self) -> bytes:
            return json.dumps(self._data).encode("utf-8")

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    captured_requests: list[Any] = []

    def fake_urlopen(request: UrlRequest, timeout: float) -> DummyResponse:
        captured_requests.append(request)
        return DummyResponse(payload)

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", fake_urlopen)

    settings = AppSettings(
        service_docs=(
            ServiceDocConfig(name="orders", openapi_url="http://orders/openapi.json"),
        ),
        docs_request_timeout=0.1,
        service_docs_auth_header_name="Authorization",
        service_docs_auth_header_value="Bearer global-token",
    )
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        summary_response = client.get("/system/services")
        assert summary_response.status_code == 200
        summary_payload = summary_response.json()
        services = summary_payload["services"]
        assert "discovery" in summary_payload
        orders_entries = [entry for entry in services if entry.get("name") == "orders"]
        assert orders_entries, "orders service should be included in summary"
        service_entry = orders_entries[0]
        assert service_entry["name"] == "orders"
        assert service_entry["url"].endswith("/openapi.json")
        assert service_entry["status"] == "online"
        assert service_entry["error"] is None
        assert service_entry["kind"] == "service"
        assert isinstance(service_entry["fetched_at"], str)

        assert captured_requests, "expected docs fetch to be invoked"
        fetched_request = captured_requests[0]
        assert fetched_request.get_header("Authorization") == "Bearer global-token"

        docs_response = client.get("/system/docs/aggregate")
        assert docs_response.status_code == 200
        docs_payload = docs_response.json()
        assert "generated_at" in docs_payload
        assert docs_payload["summary"]["service_count"] == len(docs_payload["services"])

        application_entry = docs_payload["services"][0]
        assert application_entry["kind"] == "application"
        assert application_entry["openapi"]["openapi"]
        assert application_entry["summary"]["path_count"] >= 1

        downstream_entry = next(
            item for item in docs_payload["services"] if item["name"] == "orders"
        )
        assert downstream_entry["openapi"]["info"]["title"] == "Orders API"
        assert downstream_entry["summary"]["path_count"] == 0


def test_account_service_docs_auto_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"openapi": "3.1.0", "info": {"title": "Account API"}}

    class DummyResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def read(self) -> bytes:
            return json.dumps(self._data).encode("utf-8")

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    captured_requests: list[tuple[str, str | None]] = []

    def fake_urlopen(request: UrlRequest, timeout: float) -> DummyResponse:
        url = request.get_full_url()
        if url == "http://account-service/openapi.json":
            captured_requests.append((url, request.get_header("Authorization")))
        return DummyResponse(payload)

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", fake_urlopen)

    settings = AppSettings(account_service_url="http://account-service")
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        docs_response = client.get("/system/docs/aggregate")
        assert docs_response.status_code == 200
        docs_payload = docs_response.json()
        accounts = [item for item in docs_payload["services"] if item["name"] == "account"]
        assert accounts, "account service docs should be present"
    assert accounts[0]["openapi"]["info"]["title"] == "Account API"
    assert ("http://account-service/openapi.json", None) in captured_requests


def test_orders_service_docs_auto_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"openapi": "3.1.0", "info": {"title": "Orders API"}}

    class DummyResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def read(self) -> bytes:
            return json.dumps(self._data).encode("utf-8")

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    captured_requests: list[tuple[str, str | None]] = []

    def fake_urlopen(request: UrlRequest, timeout: float) -> DummyResponse:
        url = request.get_full_url()
        if url == "http://orders-service/openapi.json":
            captured_requests.append((url, request.get_header("Authorization")))
        return DummyResponse(payload)

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", fake_urlopen)

    settings = AppSettings(orders_service_url="http://orders-service")
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        docs_response = client.get("/system/docs/aggregate")
        assert docs_response.status_code == 200
        docs_payload = docs_response.json()
        orders_docs = [
            item for item in docs_payload["services"] if item["name"] == "orders"
        ]
        assert orders_docs, "orders service docs should be present"
        assert orders_docs[0]["openapi"]["info"]["title"] == "Orders API"
    assert ("http://orders-service/openapi.json", None) in captured_requests


def test_market_data_service_docs_auto_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"openapi": "3.1.0", "info": {"title": "Market Data API"}}

    class DummyResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def read(self) -> bytes:
            return json.dumps(self._data).encode("utf-8")

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    captured_requests: list[tuple[str, str | None]] = []

    def fake_urlopen(request: UrlRequest, timeout: float) -> DummyResponse:
        url = request.get_full_url()
        if url == "http://market-service/openapi.json":
            captured_requests.append((url, request.get_header("Authorization")))
        return DummyResponse(payload)

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", fake_urlopen)

    settings = AppSettings(market_data_service_url="http://market-service")
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        docs_response = client.get("/system/docs/aggregate")
        assert docs_response.status_code == 200
        docs_payload = docs_response.json()
        market_docs = [
            item for item in docs_payload["services"] if item["name"] == "market-data"
        ]
        assert market_docs, "market data service docs should be present"
        assert market_docs[0]["openapi"]["info"]["title"] == "Market Data API"
    assert ("http://market-service/openapi.json", None) in captured_requests


def test_docs_aggregate_uses_cached_results_when_service_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "openapi": "3.1.0",
        "info": {"title": "Orders API"},
        "paths": {"/orders": {"get": {"summary": "List orders"}}},
    }

    class DummyResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def read(self) -> bytes:
            return json.dumps(self._data).encode("utf-8")

        def __enter__(self) -> "DummyResponse":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    call_count = {"value": 0}
    captured_requests: list[tuple[str, str | None]] = []

    def fake_urlopen(request: Request, timeout: float) -> DummyResponse:
        url = request.get_full_url()
        if url == "http://orders/openapi.json":
            call_count["value"] += 1
            captured_requests.append((url, request.get_header("Authorization")))
            if call_count["value"] == 1:
                return DummyResponse(payload)
            raise URLError("downstream offline")
        return DummyResponse(payload)

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", fake_urlopen)

    settings = AppSettings(
        service_docs=(
            ServiceDocConfig(name="orders", openapi_url="http://orders/openapi.json"),
        ),
        docs_request_timeout=0.1,
    )
    application = create_app(settings=settings, resources=AppResources())

    with TestClient(application) as client:
        first_response = client.get("/system/docs/aggregate")
        assert first_response.status_code == 200
        first_payload = first_response.json()
        orders_entry = next(
            item for item in first_payload["services"] if item["name"] == "orders"
        )
        assert orders_entry["status"] == "online"
        assert orders_entry["summary"]["path_count"] == 1
        assert orders_entry["summary"]["operation_count"] == 1

        second_response = client.get("/system/docs/aggregate")
        assert second_response.status_code == 200
        second_payload = second_response.json()
        cached_entry = next(
            item for item in second_payload["services"] if item["name"] == "orders"
        )
        assert cached_entry["status"] == "stale"
        assert cached_entry["summary"]["path_count"] == 1
        assert cached_entry["summary"]["operation_count"] == 1
        assert cached_entry["openapi"]["info"]["title"] == "Orders API"
        assert "downstream offline" in (cached_entry["error"] or "")
        assert cached_entry["fetched_at"] == orders_entry["fetched_at"]
        assert captured_requests == [
            ("http://orders/openapi.json", None),
            ("http://orders/openapi.json", None),
        ]


def test_docs_aggregate_marks_cached_entries_stale_when_downstream_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Orders API"},
        "paths": {"/orders": {"get": {"summary": "List orders"}}},
    }
    cached_summary = summarise_openapi_spec(cached_spec)
    cached_timestamp = "2024-06-01T12:00:00+00:00"

    def failing_urlopen(request: UrlRequest, timeout: float) -> None:
        raise URLError("downstream timeout")

    monkeypatch.setattr("server.documentation.urllib.request.urlopen", failing_urlopen)

    settings = AppSettings(
        service_docs=(
            ServiceDocConfig(name="orders", openapi_url="http://orders/openapi.json"),
        ),
        docs_request_timeout=0.1,
    )
    application = create_app(settings=settings, resources=AppResources())
    application.state._cached_service_docs = {
        "orders": ServiceDocResult(
            name="orders",
            url="http://orders/openapi.json",
            status="online",
            openapi=cached_spec,
            summary=cached_summary,
            fetched_at=cached_timestamp,
        ),
    }

    with TestClient(application) as client:
        response = client.get("/system/docs/aggregate")

    assert response.status_code == 200
    payload = response.json()
    orders = [item for item in payload["services"] if item["name"] == "orders"]
    assert orders, payload
    entry = orders[0]
    assert entry["status"] == "stale"
    assert entry["openapi"] == cached_spec
    assert entry["summary"] == cached_summary
    assert entry["fetched_at"] == cached_timestamp
    assert "downstream timeout" in (entry["error"] or "")

def test_account_settings_websocket_defaults() -> None:
    settings = AppSettings(account_service_url="http://account-service/api")
    assert "account.snapshots" in settings.websocket_channels
    assert "account.positions" in settings.websocket_channels

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    assert mappings["account.snapshots"] == "account.snapshot"
    assert mappings["account.positions"] == "positions.update"


def test_orders_settings_websocket_defaults() -> None:
    settings = AppSettings(orders_service_url="http://orders-service/api")
    assert "orders.status" in settings.websocket_channels
    assert "orders.fill" in settings.websocket_channels
    assert "orders.snapshot" in settings.websocket_channels

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    assert mappings["orders.status"] == "orders.status"
    assert mappings["orders.fill"] == "orders.fill"
    assert mappings["orders.snapshot"] == "orders.snapshot"


def test_ai_model_ops_settings_websocket_defaults() -> None:
    settings = AppSettings(ai_model_ops_service_url="http://ai-model-ops/api")
    assert any(doc.name == "ai-model-ops" for doc in settings.service_docs)
    assert "ai_model_ops.progress" in settings.websocket_channels
    assert "ai_model_ops.result" in settings.websocket_channels

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    assert mappings["ai_model_ops.progress"] == "ai_model_ops.progress"
    assert mappings["ai_model_ops.result"] == "ai_model_ops.result"


def test_news_service_settings_websocket_defaults() -> None:
    settings = AppSettings(news_service_url="http://news-service/api")
    assert any(doc.name == "news-service" for doc in settings.service_docs)
    assert "news_service.signals" in settings.websocket_channels
    assert "news_service.model.activated" in settings.websocket_channels

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    assert mappings["news_service.signals"] == "news_service.signals"
    assert (
        mappings["news_service.model.activated"]
        == "news_service.model.activated"
    )


def test_market_data_settings_websocket_defaults() -> None:
    settings = AppSettings(market_data_service_url="http://market-service/api")
    channels = set(settings.websocket_channels)
    assert {"market.ticker", "market.dom", "market.depth", "market.bar"}.issubset(
        channels
    )

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    assert mappings["market.ticker"] == "market.ticker"
    assert mappings["market.dom"] == "market.dom"
    assert mappings["market.depth"] == "market.depth"
    assert mappings["market.bar"] == "market.bar"


def test_market_data_settings_websocket_with_prefix() -> None:
    settings = AppSettings(
        market_data_service_url="http://market-service/api",
        websocket_channel_prefix="stream.",
    )
    channels = set(settings.websocket_channels)
    base_topics = {"market.ticker", "market.dom", "market.depth", "market.bar"}
    prefixed_topics = {f"stream.{topic}" for topic in base_topics}
    assert base_topics.issubset(channels)
    assert prefixed_topics.issubset(channels)

    mappings = {
        mapping.source: mapping.target for mapping in settings.websocket_channel_mappings
    }
    for topic in base_topics:
        assert mappings[topic] == topic
        assert mappings[f"stream.{topic}"] == topic


def test_websocket_subscription_and_broadcast(app: TestClient) -> None:
    hub = app.app.state.websocket_hub

    with app.websocket_connect("/ws/events") as websocket:
        welcome = websocket.receive_json()
        assert welcome["type"] == "welcome"
        assert welcome.get("username") is None

        websocket.send_json({"action": "subscribe", "topics": ["orders.status"]})
        ack = websocket.receive_json()
        assert ack == {
            "type": "ack",
            "action": "subscribe",
            "topics": ["orders.status"],
        }

        anyio.from_thread.run(hub.broadcast, "orders.status", {"price": 100})
        event = websocket.receive_json()
        assert event["type"] == "event"
        assert event["event"] == "orders.status"
        assert event["payload"] == {"price": 100}

        websocket.send_json({"action": "ping"})
        pong = websocket.receive_json()
        assert pong["type"] == "pong"


def test_websocket_rejects_invalid_topics(app: TestClient) -> None:
    with app.websocket_connect("/ws/events") as websocket:
        websocket.receive_json()

        websocket.send_json({"action": "subscribe", "topics": ["unknown.topic"]})
        response = websocket.receive_json()

        assert response["type"] == "error"
        assert "Invalid topics" in response["message"]


def test_websocket_services_refresh_ack(app: TestClient) -> None:
    refreshed = False

    async def _refresh_stub() -> None:
        nonlocal refreshed
        refreshed = True

    app.app.state.refresh_service_status_cache = _refresh_stub

    with app.websocket_connect("/ws/events") as websocket:
        websocket.receive_json()
        websocket.send_json({"action": "services.refresh"})
        response = websocket.receive_json()

        assert response == {"type": "ack", "action": "services.refresh"}

    assert refreshed is True


def test_websocket_market_subscription_ack(market_app: TestClient) -> None:
    with market_app.websocket_connect("/ws/events") as websocket:
        welcome = websocket.receive_json()
        assert welcome["type"] == "welcome"

        websocket.send_json(
            {
                "action": "subscribe",
                "topics": ["market.ticker", "market.bar"],
                "symbol": "ES",
                "timeframe": "1m",
            }
        )
        ack = websocket.receive_json()

        assert ack["type"] == "ack"
        assert ack["action"] == "subscribe"
        assert ack["subscription_id"] == "ES"
        assert ack["symbol"] == "ES"
        assert ack["timeframe"] == "1m"
        assert ack["enable_ticker"] is True
        assert ack["enable_bars"] is True
        assert ack["enable_dom"] is False
        assert ack["topics"] == sorted(["market.ticker", "market.bar"])

        topic_streams = ack.get("topic_streams", {})
        assert "market.ticker" in topic_streams
        ticker_stream = topic_streams["market.ticker"]
        assert ticker_stream["stream_type"] == "ticker"
        assert ticker_stream["enabled"] is True
        assert "market.bar" in topic_streams
        bar_stream = topic_streams["market.bar"]
        assert bar_stream["stream_type"] == "bars"
        assert bar_stream["enabled"] is True
        streams_summary = ack.get("streams", {})
        assert streams_summary.get("ticker", {}).get("enabled") is True
        assert streams_summary.get("bars", {}).get("enabled") is True


class _RecordingStreamManager:
    def __init__(self) -> None:
        self.registered: list[tuple[str, Any]] = []
        self.removed: list[tuple[str, list[str] | None]] = []
        self.released: list[str] = []
        self.stopped: list[tuple[str, ...]] = []

    async def register_subscription(self, client_id: str, details: Any) -> None:
        self.registered.append((client_id, details))

    async def remove_topics(self, client_id: str, topics: Iterable[str] | None) -> None:
        self.removed.append((client_id, list(topics) if topics is not None else None))

    async def stop_streams(self, subscription_ids: Iterable[str]) -> None:
        self.stopped.append(tuple(subscription_ids))

    async def release_client(self, client_id: str) -> None:
        self.released.append(client_id)


def test_websocket_registers_stream_manager() -> None:
    transport = _build_market_transport()
    client = MarketDataServiceClient("http://market-service", transport=transport)
    stream_manager = _RecordingStreamManager()
    resources = AppResources(
        market_data_client=client,
        market_stream_manager=stream_manager,
    )
    settings = AppSettings(market_data_service_url="http://market-service")
    application = create_app(settings=settings, resources=resources)

    with TestClient(application) as test_client:
        with test_client.websocket_connect("/ws/events") as websocket:
            welcome = websocket.receive_json()
            assert welcome["type"] == "welcome"

            websocket.send_json(
                {
                    "action": "subscribe",
                    "topics": ["market.dom", "market.ticker"],
                    "symbol": "ES",
                    "timeframe": "1m",
                }
            )
            ack = websocket.receive_json()
            assert ack["type"] == "ack"
            assert stream_manager.registered, "stream manager was not registered"

            client_id, details = stream_manager.registered[-1]
            assert client_id == welcome["client_id"]
            assert getattr(details.record, "subscription_id", None) == "ES"
            assert getattr(details.record, "symbol", None) == "ES"

        # Client disconnect should trigger release
        assert stream_manager.released == [client_id]

def test_notification_crud_and_listing(app: TestClient) -> None:
    token = _login_token(app)
    headers = {"Authorization": f"Bearer {token}"}

    initial = app.get("/notifications", headers=headers)
    assert initial.status_code == 200
    assert initial.json() == {"items": [], "total": 0, "unread": 0}

    created = app.post(
        "/notifications",
        json={"message": "Order filled", "level": "success", "category": "orders"},
        headers=headers,
    )
    assert created.status_code == 201
    payload = created.json()
    notification_id = payload["id"]
    assert isinstance(notification_id, str)
    assert notification_id
    assert payload["message"] == "Order filled"
    assert payload["read"] is False

    listing = app.get("/notifications", headers=headers)
    assert listing.status_code == 200
    data = listing.json()
    assert data["total"] == 1
    assert data["unread"] == 1
    assert data["items"][0]["id"] == notification_id

    ack = app.post(f"/notifications/{notification_id}/ack", headers=headers)
    assert ack.status_code == 200
    assert ack.json()["read"] is True

    ack_many = app.post(
        "/notifications/ack",
        json={"ids": [notification_id]},
        headers=headers,
    )
    assert ack_many.status_code == 200
    assert ack_many.json() == {"updated": 0}

    ack_all = app.post("/notifications/ack-all", headers=headers)
    assert ack_all.status_code == 200
    assert ack_all.json() == {"updated": 0}

    delete = app.delete(f"/notifications/{notification_id}", headers=headers)
    assert delete.status_code == 204

    final_listing = app.get("/notifications", headers=headers)
    assert final_listing.status_code == 200
    assert final_listing.json() == {"items": [], "total": 0, "unread": 0}


def test_notifications_broadcast_over_websocket(app: TestClient) -> None:
    token = _login_token(app)
    headers = {"Authorization": f"Bearer {token}"}

    with app.websocket_connect("/ws/events") as websocket:
        welcome = websocket.receive_json()
        assert welcome["type"] == "welcome"

        websocket.send_json({"action": "subscribe", "topics": ["notifications"]})
        ack = websocket.receive_json()
        assert ack == {"type": "ack", "action": "subscribe", "topics": ["notifications"]}

        create = app.post(
            "/notifications",
            json={"message": "Risk alert", "level": "warning"},
            headers=headers,
        )
        assert create.status_code == 201

        event = websocket.receive_json()
        assert event["type"] == "event"
        assert event["event"] == "notifications"
        assert event["payload"]["message"] == "Risk alert"


def test_service_monitoring_and_restart_flow() -> None:
    registry = ServiceRegistry(
        [
            ServiceDefinition(
                name="orders",
                health_url=None,
                restart_command=("echo", "restart orders"),
                log_path="/var/log/orders.log",
                metadata={"team": "trade"},
            )
        ]
    )

    status = ServiceStatus(
        service=registry.get("orders"),
        status="unknown",
        healthy=False,
        last_checked=datetime.now(timezone.utc),
        latency_ms=None,
        error="Health endpoint not configured",
        status_code=None,
    )

    class DummyChecker:
        async def check_all(self) -> list[ServiceStatus]:
            return [status]

    class DummyController:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def restart_service(self, name: str) -> RestartResult:
            self.calls.append(name)
            return RestartResult(
                service=registry.get(name),
                command=("echo", "restart orders"),
                return_code=0,
                stdout="restarted",
                stderr="",
                duration_ms=5.0,
            )

        async def restart_all(self) -> list[RestartResult]:
            return [await self.restart_service("orders")]

    controller = DummyController()

    resources = AppResources(
        service_registry=registry,
        service_health_checker=DummyChecker(),
        service_controller=controller,
    )

    settings = AppSettings(managed_services=tuple())
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        listing = client.get("/services", headers=headers)
        assert listing.status_code == 200
        payload = listing.json()
        service_entry = payload["services"][0]
        assert service_entry["name"] == "orders"
        assert service_entry["status"] == "unknown"
        assert service_entry["metadata"] == {"team": "trade"}
        restart_info = service_entry["restart"]
        assert restart_info["available"] is True
        assert restart_info["mode"] == "command"
        assert restart_info["reason"] is None

        restart = client.post("/services/orders/restart", headers=headers)
        assert restart.status_code == 202
        restart_payload = restart.json()
        assert restart_payload["service"] == "orders"
        assert restart_payload["status"] == "completed"
        assert restart_payload["succeeded"] is True
        assert restart_payload["mode"] == "command"
        assert "detail" in restart_payload
        assert controller.calls == ["orders"]

        restart_all = client.post("/services/restart-all", headers=headers)
        assert restart_all.status_code == 200
        restart_all_payload = restart_all.json()
        assert restart_all_payload["results"][0]["service"] == "orders"
        assert restart_all_payload["results"][0]["succeeded"] is True


def test_market_data_catalog_listing(
    data_app: Tuple[TestClient, TaskQueue, WebSocketHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = data_app
    record_counts = {
        "AAPL_20240101_20240102.parquet": 1_000,
        "AAPL_20240201.parquet": 2_000,
        "MSFT_2024-03-01.parquet": 1_500,
    }

    def _fake_read_parquet_record_count(path: Path) -> int | None:
        return record_counts.get(path.name)

    monkeypatch.setattr(
        "server.market_data._read_parquet_record_count",
        _fake_read_parquet_record_count,
    )

    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/data/market/ranges", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 3
    assert payload["last_refreshed"] is not None
    symbols = {item["symbol"] for item in payload["items"]}
    assert symbols == {"AAPL", "MSFT"}
    assert all("record_count" in item for item in payload["items"])
    all_counts = sorted(item["record_count"] for item in payload["items"])
    assert all_counts == [1_000, 1_500, 2_000]

    filtered = client.get(
        "/data/market/ranges",
        params={"data_type": "bars", "symbol": "AAPL"},
        headers=headers,
    )
    assert filtered.status_code == 200
    filtered_payload = filtered.json()
    assert filtered_payload["total"] == 2
    assert all(item["symbol"] == "AAPL" for item in filtered_payload["items"])
    assert sorted(item["record_count"] for item in filtered_payload["items"]) == [1_000, 2_000]

    refresh = client.post("/data/market/catalog/refresh", headers=headers)
    assert refresh.status_code == 200
    assert refresh.json()["total"] == 3


def test_backfill_job_lifecycle(
    data_app: Tuple[TestClient, TaskQueue, WebSocketHub]
) -> None:
    client, queue, _ = data_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    payload = {
        "symbol": "AAPL",
        "data_type": "bars",
        "start": "2024-01-01T00:00:00+00:00",
        "end": "2024-01-02T00:00:00+00:00",
        "metadata": {"source": "test"},
    }

    create = client.post("/data/market/backfill", json=payload, headers=headers)
    assert create.status_code == 202
    create_payload = create.json()
    assert create_payload["executed"] is False
    job = create_payload["job"]
    assert job["status"] == "pending"
    assert queue.size() == 1

    listing = client.get("/data/market/backfill", headers=headers)
    assert listing.status_code == 200
    listing_payload = listing.json()
    assert listing_payload["total"] == 1
    assert listing_payload["items"][0]["id"] == job["id"]

    run = client.post(f"/data/market/backfill/{job['id']}/run", headers=headers)
    assert run.status_code == 200
    run_payload = run.json()
    assert run_payload["status"] == "completed"
    assert run_payload["attempts"] == 1
    assert run_payload["metadata"]["record_count"] == 3
    assert run_payload["metadata"]["file_path"].endswith("stub.parquet")

    detail = client.get(f"/data/market/backfill/{job['id']}", headers=headers)
    assert detail.status_code == 200
    detail_payload = detail.json()
    assert detail_payload["status"] == "completed"


def test_backfill_history_enqueues_when_queue_present(
    data_app: Tuple[TestClient, TaskQueue, WebSocketHub]
) -> None:
    client, queue, hub = data_app
    token = _login_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/data/market/backfill/history",
        json={"symbol": "ES", "sec_type": "FUT"},
        headers=headers,
    )
    assert response.status_code == 202
    payload = response.json()
    assert payload["executed"] is False
    job = payload["job"]
    assert job["metadata"]["source"] == "ui-history"
    start = datetime.fromisoformat(job["start"])
    end = datetime.fromisoformat(job["end"])
    assert end > start
    expected_start = data_routes._quarter_month_start(end)
    assert start == expected_start
    now = datetime.now(timezone.utc)
    assert abs((end - now).total_seconds()) < 10
    assert queue.size() >= 1
    assert hub.broadcast.await_count >= 1
    topic, payload = hub.broadcast.await_args_list[0].args[:2]
    assert topic == f"{MARKET_DATA_BACKFILL_TOPIC_PREFIX}.{job['id']}"
    assert payload["job"]["executed"] is False
    assert payload["progress"]["status"] == "pending"


def test_backfill_history_runs_in_background_without_queue(tmp_path) -> None:
    market_root = tmp_path / "market-data"
    catalog = MarketDataCatalog(base_path=market_root)
    storage = _StubHistoricalStorage(market_root)
    hub = WebSocketHub()
    manager = _StubBackfillManager(None, catalog, storage, websocket_hub=hub)
    gate = asyncio.Event()
    delayed_client = _DelayedMarketDataClient(gate)
    resources = AppResources(
        market_data_catalog=catalog,
        backfill_manager=manager,
        market_data_client=delayed_client,
        websocket_hub=hub,
    )
    settings = AppSettings(market_data_path=str(market_root))
    application = create_app(settings=settings, resources=resources)

    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(
            "/data/market/backfill/history",
            json={"symbol": "ES"},
            headers=headers,
        )

        assert response.status_code == 202
        payload = response.json()
        assert payload["executed"] is False
        job = payload["job"]

        background_tasks = list(getattr(client.app.state, "background_tasks", []))
        assert background_tasks, "Expected a background task to be scheduled"

        topic = f"{MARKET_DATA_BACKFILL_TOPIC_PREFIX}.{job['id']}"
        connection = _StubWebSocketConnection()

        async def _register_subscriber() -> None:
            await hub.register_client("client-1", connection)
            await hub.subscribe("client-1", [topic])

        anyio.from_thread.run(_register_subscriber)

        async def _release_gate() -> None:
            gate.set()

        anyio.from_thread.run(_release_gate)

        async def _await_background_tasks() -> None:
            await asyncio.gather(*background_tasks)

        anyio.from_thread.run(_await_background_tasks)

        messages = connection.sent
        assert messages, "Expected websocket messages to be delivered"
        statuses = [
            message["payload"]["progress"]["status"]
            for message in messages
            if message.get("payload", {}).get("progress")
        ]
        assert "info" in statuses
        assert "completed" in statuses

        async def _fetch_job() -> BackfillJob:
            return await manager.get_job(job["id"])

        completed_job = anyio.from_thread.run(_fetch_job)

    assert completed_job.status == "completed"
    assert completed_job.metadata.get("record_count") == 3
    assert completed_job.metadata.get("source") == "ui-history"


def test_run_backfill_job_with_service_emits_progress(tmp_path) -> None:
    market_root = tmp_path / "market-data"
    catalog = MarketDataCatalog(base_path=market_root)
    storage = _StubHistoricalStorage(market_root)
    hub = WebSocketHub()
    hub.broadcast = AsyncMock()
    manager = _StubBackfillManager(None, catalog, storage, websocket_hub=hub)
    client = _StubMarketDataClient()

    async def _execute() -> None:
        job = await manager.enqueue_backfill(
            "ES",
            "bar_1m",
            HISTORICAL_START,
            HISTORICAL_END,
            metadata={"source": "test"},
        )
        results["job"] = job
        await manager.run_backfill_job_with_service(job.id, client=client)

    results: dict[str, BackfillJob] = {}
    anyio.run(_execute, backend="asyncio")
    job = results["job"]

    topics = [call.args[0] for call in hub.broadcast.await_args_list]
    assert f"{MARKET_DATA_BACKFILL_TOPIC_PREFIX}.{job.id}" in topics
    progress_statuses = [
        call.args[1]["progress"]["status"]
        for call in hub.broadcast.await_args_list
        if call.args[1]["progress"] is not None and "status" in call.args[1]["progress"]
    ]
    assert "pending" in progress_statuses
    assert "running" in progress_statuses
    assert "completed" in progress_statuses
    final_payload = hub.broadcast.await_args_list[-1].args[1]
    assert final_payload["job"]["status"] == "completed"
    assert final_payload["job"]["executed"] is True


def test_backfill_events_publish_to_redis(tmp_path) -> None:
    market_root = tmp_path / "market-data"
    catalog = MarketDataCatalog(base_path=market_root)
    storage = _StubHistoricalStorage(market_root)
    hub = WebSocketHub()
    hub.broadcast = AsyncMock()
    publisher = _StubPublisher()
    manager = _StubBackfillManager(
        None,
        catalog,
        storage,
        websocket_hub=hub,
        publisher=publisher,
    )
    client = _StubMarketDataClient()

    async def _execute() -> None:
        job = await manager.enqueue_backfill(
            "ES",
            "bar_1m",
            HISTORICAL_START,
            HISTORICAL_END,
            metadata={"source": "test"},
        )
        results["job"] = job
        await manager.run_backfill_job_with_service(job.id, client=client)

    results: dict[str, BackfillJob] = {}
    anyio.run(_execute, backend="asyncio")
    job = results["job"]

    assert publisher.publish.await_count == hub.broadcast.await_count
    assert publisher.publish.await_count > 0
    expected_channel = f"{MARKET_DATA_BACKFILL_TOPIC_PREFIX}.{job.id}"
    for publish_call in publisher.publish.await_args_list:
        assert publish_call.args[0] == expected_channel

    for publish_call, hub_call in zip(
        publisher.publish.await_args_list,
        hub.broadcast.await_args_list,
    ):
        assert publish_call.args[1] == hub_call.args[1]
def test_account_proxy_routes() -> None:
    summary_payload = {
        "account": "DU123",
        "currency": "USD",
        "updated_at": "2024-05-01T00:00:00+00:00",
        "fields": {
            "NetLiquidation": {"value": "100000", "currency": "USD"},
        },
        "metrics": {
            "NetLiquidation": 100000.0,
            "RealizedPnL": 250.0,
            "UnrealizedPnL": -40.0,
        },
    }
    positions_payload = {
        "account": "DU123",
        "currency": "USD",
        "updated_at": "2024-05-01T00:00:00+00:00",
        "positions": [
            {
                "account": "DU123",
                "contract_id": 123,
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
                "currency": "USD",
                "position": 2.0,
                "avg_cost": 4200.5,
                "price_scale": 1.0,
                "price_scale_source": "default",
            }
        ],
        "count": 1,
    }
    captured: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
            }
        )
        if request.url.path in {"/summary", "/account/summary"}:
            return httpx.Response(200, json=summary_payload)
        if request.url.path in {"/positions", "/account/positions"}:
            return httpx.Response(200, json=positions_payload)
        if request.url.path == "/subscribe" or request.url.path == "/account/subscribe":
            return httpx.Response(200, json={"status": "subscribed", "subscriptions": 1})
        if request.url.path == "/unsubscribe" or request.url.path == "/account/unsubscribe":
            return httpx.Response(200, json={"status": "unsubscribed", "subscriptions": 0})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        account_client=AccountServiceClient("http://account", transport=transport)
    )
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        summary_response = client.get("/account/summary", headers=headers)
        assert summary_response.status_code == 200
        assert summary_response.json()["account"] == "DU123"
        assert summary_response.json()["metrics"]["RealizedPnL"] == pytest.approx(250.0)
        assert summary_response.json()["metrics"]["UnrealizedPnL"] == pytest.approx(-40.0)
        assert captured[0]["path"].endswith("/summary")
        assert captured[0]["params"] == {}

        positions_response = client.get(
            "/account/positions",
            params={"refresh": "true"},
            headers=headers,
        )
        assert positions_response.status_code == 200
        assert positions_response.json()["count"] == 1
        assert captured[1]["path"].endswith("/positions")
        assert captured[1]["params"] == {"refresh": "true"}

        subscribe_response = client.post("/account/subscribe", headers=headers)
        assert subscribe_response.status_code == 200
        assert subscribe_response.json()["status"] == "subscribed"
        assert captured[2]["path"].endswith("/subscribe")

        unsubscribe_response = client.post("/account/unsubscribe", headers=headers)
        assert unsubscribe_response.status_code == 200
        assert unsubscribe_response.json()["status"] == "unsubscribed"
        assert captured[3]["path"].endswith("/unsubscribe")

        compat_summary = client.get("/api/account/summary", headers=headers)
        assert compat_summary.status_code == 200
        assert compat_summary.json()["account"] == "DU123"
        assert captured[4]["path"].endswith("/summary")
        assert captured[4]["params"] == {}

        compat_positions = client.get("/api/account/positions", headers=headers)
        assert compat_positions.status_code == 200
        assert compat_positions.json()["count"] == 1
        assert captured[5]["path"].endswith("/positions")
        assert captured[5]["params"] == {}

        compat_subscribe = client.post("/api/account/subscribe", headers=headers)
        assert compat_subscribe.status_code == 200
        assert compat_subscribe.json()["status"] == "subscribed"
        assert captured[6]["path"].endswith("/subscribe")

        compat_unsubscribe = client.post("/api/account/unsubscribe", headers=headers)
        assert compat_unsubscribe.status_code == 200
        assert compat_unsubscribe.json()["status"] == "unsubscribed"
        assert captured[7]["path"].endswith("/unsubscribe")


@pytest.mark.anyio("asyncio")
async def test_account_client_strips_account_suffix() -> None:
    summary_payload = {
        "account": "DU123",
        "currency": "USD",
        "updated_at": "2024-05-01T00:00:00+00:00",
        "fields": {},
        "metrics": {},
    }
    captured: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(200, json=summary_payload)

    transport = httpx.MockTransport(handler)
    client = AccountServiceClient("http://account-service/account", transport=transport)

    response = await client.fetch_summary()
    assert response.account == "DU123"
    assert captured == ["/account/summary"]


def test_account_proxy_forwards_pnl_metrics() -> None:
    expected_metrics = {"RealizedPnL": 310.25, "UnrealizedPnL": -12.5}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/summary"):
            return httpx.Response(
                200,
                json={
                    "account": "DU321",
                    "currency": "USD",
                    "updated_at": "2024-05-02T00:00:00+00:00",
                    "fields": {},
                    "metrics": {
                        "RealizedPnL": expected_metrics["RealizedPnL"],
                        "UnrealizedPnL": expected_metrics["UnrealizedPnL"],
                    },
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        account_client=AccountServiceClient("http://account", transport=transport)
    )
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["metrics"]["RealizedPnL"] == pytest.approx(
            expected_metrics["RealizedPnL"]
        )
        assert payload["metrics"]["UnrealizedPnL"] == pytest.approx(
            expected_metrics["UnrealizedPnL"]
        )


def test_account_proxy_error_response() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "Account unavailable"})

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        account_client=AccountServiceClient("http://account", transport=transport)
    )
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == "DEMO"
        assert response.headers["X-Account-Service-Status"] == "Account unavailable"


def test_account_proxy_unavailable() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        account_client=AccountServiceClient("http://account", transport=transport)
    )
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/account/summary", headers=headers)
    assert response.status_code == 200
    payload = response.json()
    assert payload["account"] == "DEMO"
    assert response.headers["X-Account-Service-Status"] == "Account service request failed"


def test_account_client_recovers_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "account-old.local":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(
            200,
            json={
                "account": "DU789",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            },
        )

    transport = httpx.MockTransport(handler)

    class PatchedAccountServiceClient(AccountServiceClient):
        def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
            super().__init__(base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(account_routes, "AccountServiceClient", PatchedAccountServiceClient)

    resolve_calls = {"count": 0}

    async def fake_resolve(request: Request) -> tuple[str | None, float, str | None]:
        resolve_calls["count"] += 1
        if resolve_calls["count"] == 1:
            return "http://account-old.local", 5.0, None
        return "http://account-new.local", 5.0, None

    monkeypatch.setattr(account_routes, "_resolve_account_service_url", fake_resolve)

    original_invalidate = account_routes._invalidate_account_client
    invalidate_calls = {"count": 0}

    async def tracking_invalidate(request: Request) -> None:
        invalidate_calls["count"] += 1
        await original_invalidate(request)

    monkeypatch.setattr(account_routes, "_invalidate_account_client", tracking_invalidate)

    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=AppResources())

    with TestClient(application) as client:
        client.app.state.account_client = None
        client.app.state.account_client_url = None
        client.app.state.account_client_timeout = None
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        first = client.get("/account/summary", headers=headers)
        assert first.status_code == 200
        assert first.json()["account"] == "DEMO"
        assert hosts and hosts[0] == "account-old.local"
        assert invalidate_calls["count"] == 1
        assert client.app.state.account_client is None

        second = client.get("/account/summary", headers=headers)
        assert second.status_code == 200
        assert hosts[-1] == "account-new.local"
        assert resolve_calls["count"] >= 2
        rebuilt_client = client.app.state.account_client
        assert rebuilt_client is not None
        assert rebuilt_client.base_url == "http://account-new.local"
        assert second.json()["account"] == "DU789"


def test_account_client_rebuilds_when_url_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "account-one.local":
            payload = {
                "account": "DU111",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            }
        else:
            payload = {
                "account": "DU222",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            }
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(handler)

    class PatchedAccountServiceClient(AccountServiceClient):
        def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
            super().__init__(base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(account_routes, "AccountServiceClient", PatchedAccountServiceClient)

    settings = AppSettings(
        account_service_url="http://account-one.local",
        account_request_timeout=1.0,
    )
    application = create_app(settings=settings, resources=AppResources())

    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        first = client.get("/account/summary", headers=headers)
        assert first.status_code == 200
        assert first.json()["account"] == "DU111"
        assert hosts[0] == "account-one.local"
        first_client = client.app.state.account_client
        assert first_client is not None
        assert first_client.base_url == "http://account-one.local"
        assert client.app.state.account_client_timeout == 1.0

        client.app.state.settings = replace(
            client.app.state.settings,
            account_service_url="http://account-two.local",
            account_request_timeout=2.0,
        )

        second = client.get("/account/summary", headers=headers)
        assert second.status_code == 200
        assert second.json()["account"] == "DU222"
        assert hosts[-1] == "account-two.local"
        second_client = client.app.state.account_client
        assert second_client is not None
        assert second_client.base_url == "http://account-two.local"
        assert client.app.state.account_client_timeout == 2.0
        assert second_client is not first_client


def test_account_proxy_uses_service_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    instance = ServiceInstance(name="account", url="http://discovered-account")

    class DummyDiscovery:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get_service(self, name: str) -> ServiceInstance | None:
            self.calls.append(name)
            if name == "account":
                return instance
            return None

    class DummyAccountClient:
        created: list["DummyAccountClient"] = []

        def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
            self.base_url = self.normalize_base_url(base_url)
            self.timeout = timeout
            DummyAccountClient.created.append(self)

        @staticmethod
        def normalize_base_url(base_url: str) -> str:
            return AccountServiceClient.normalize_base_url(base_url)

        async def fetch_summary(
            self, *, refresh: bool = False
        ) -> AccountSummaryResponse:
            return AccountSummaryResponse(
                account="DU123",
                currency="USD",
                updated_at=datetime.now(timezone.utc),
                fields={},
                metrics={},
            )

        async def fetch_positions(
            self, *, refresh: bool = False
        ) -> AccountPositionsResponse:
            return AccountPositionsResponse(
                account="DU123",
                currency="USD",
                updated_at=datetime.now(timezone.utc),
                positions=[],
                count=0,
            )

        async def subscribe(self) -> AccountSubscriptionStatus:
            return AccountSubscriptionStatus(status="subscribed", subscriptions=1)

        async def unsubscribe(self) -> AccountSubscriptionStatus:
            return AccountSubscriptionStatus(status="unsubscribed", subscriptions=0)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        "server.routes.account.AccountServiceClient",
        DummyAccountClient,
    )

    resources = AppResources(service_discovery=DummyDiscovery())
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)

    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        assert DummyAccountClient.created
        assert DummyAccountClient.created[0].base_url == "http://discovered-account"

        second_response = client.get("/account/summary", headers=headers)
        assert second_response.status_code == 200

    assert len(DummyAccountClient.created) == 1


def test_account_proxy_service_discovery_missing() -> None:
    class DummyDiscovery:
        async def get_service(self, name: str) -> ServiceInstance | None:
            return None

    resources = AppResources(service_discovery=DummyDiscovery())
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == "DEMO"
        assert (
            response.headers["X-Account-Service-Status"]
            == "Account service endpoint is not registered"
        )


def test_account_proxy_service_discovery_error() -> None:
    class FailingDiscovery:
        async def get_service(self, name: str) -> ServiceInstance | None:
            raise ServiceDiscoveryError("boom")

    resources = AppResources(service_discovery=FailingDiscovery())
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == "DEMO"
        assert response.headers["X-Account-Service-Status"].startswith(
            "Account service discovery failed"
        )


def test_account_proxy_without_discovery() -> None:
    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=AppResources())
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        response = client.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == "DEMO"
        assert (
            response.headers["X-Account-Service-Status"]
            == "Account service client is not configured"
        )


def test_account_summary_warning_logged_once(app: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    token = _login_token(app)
    headers = {"Authorization": f"Bearer {token}"}

    for _ in range(3):
        response = app.get("/account/summary", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["account"] == "DEMO"
        assert payload["currency"] == "USD"
        assert response.headers["X-Account-Service-Status"] == "Account service client is not configured"

    warning_records = [
        record
        for record in caplog.records
        if record.levelname == "WARNING"
        and record.message == "Account service discovery warning"
    ]
    assert len(warning_records) == 1
    assert warning_records[0].__dict__.get("account_service.warning") == (
        "Account service client is not configured"
    )


def test_orders_proxy_routes() -> None:
    listing_payload = {
        "items": [
            {
                "id": 1,
                "symbol": "AAPL",
                "status": "Submitted",
                "side": "BUY",
                "quantity": 10,
                "filled_quantity": 0,
                "account": "DU123",
                "order_type": "LMT",
                "created_at": "2024-05-01T00:00:00+00:00",
                "updated_at": "2024-05-01T00:00:00+00:00",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 50,
        "has_next": False,
    }
    order_record = {
        "id": 1,
        "symbol": "AAPL",
        "status": "Submitted",
        "side": "BUY",
        "quantity": 10,
        "filled_quantity": 0,
        "account": "DU123",
        "order_type": "LMT",
        "created_at": "2024-05-01T00:00:00+00:00",
        "updated_at": "2024-05-01T00:00:00+00:00",
    }
    cancel_all_payload = {"cancelled": [1], "failed": []}
    sync_payload = {"updated": [order_record], "received_at": "2024-05-01T12:00:00+00:00"}
    captured: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        item = {
            "method": request.method,
            "path": request.url.path,
            "params": dict(request.url.params),
            "status_values": request.url.params.get_list("status"),
        }
        if request.content:
            item["json"] = json.loads(request.content.decode())
        captured.append(item)
        if request.method == "GET" and request.url.path == "/orders":
            return httpx.Response(200, json=listing_payload)
        if request.method == "POST" and request.url.path == "/orders":
            return httpx.Response(201, json={"order": order_record})
        if request.method == "POST" and request.url.path == "/orders/cancel":
            return httpx.Response(200, json={"order": order_record})
        if request.method == "DELETE" and request.url.path == "/orders/1":
            return httpx.Response(200, json={"order": order_record})
        if request.method == "POST" and request.url.path == "/orders/cancel_all":
            return httpx.Response(200, json=cancel_all_payload)
        if request.method == "POST" and request.url.path == "/orders/sync":
            return httpx.Response(200, json=sync_payload)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        orders_client=OrderServiceClient("http://orders", transport=transport)
    )
    settings = AppSettings(orders_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        listing = client.get(
            "/orders",
            params={"symbol": "AAPL", "status": ["Submitted"]},
            headers=headers,
        )
        assert listing.status_code == 200
        assert listing.json()["total"] == 1
        assert captured[0]["path"] == "/orders"
        assert captured[0]["params"]["symbol"] == "AAPL"
        assert captured[0]["status_values"] == ["Submitted"]

        submitted = client.post(
            "/orders",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 10, "order_type": "LMT"},
            headers=headers,
        )
        assert submitted.status_code == 201
        assert submitted.json()["order"]["symbol"] == "AAPL"
        assert captured[1]["path"] == "/orders"

        alias_submit = client.post(
            "/orders/submit",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 5, "order_type": "MKT"},
            headers=headers,
        )
        assert alias_submit.status_code == 201

        cancelled = client.delete(
            "/orders/1",
            params={"reason": "user"},
            headers=headers,
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["order"]["status"] == "Submitted"
        assert captured[3]["params"]["reason"] == "user"

        cancel_alias = client.post(
            "/orders/cancel",
            json={"id": 1, "reason": "duplicate"},
            headers=headers,
        )
        assert cancel_alias.status_code == 200

        cancel_all = client.post(
            "/orders/cancel_all",
            json={"reason": "risk"},
            headers=headers,
        )
        assert cancel_all.status_code == 200
        assert cancel_all.json()["cancelled"] == [1]
        assert captured[-1]["path"] == "/orders/cancel_all"
        assert captured[-1]["json"] == {"reason": "risk"}

        bulk = client.post(
            "/orders/bulk",
            json={},
            headers=headers,
        )
        assert bulk.status_code == 200

        synchronised = client.post(
            "/orders/sync",
            headers=headers,
        )
        assert synchronised.status_code == 200
        body = synchronised.json()
        assert body["updated"][0]["id"] == order_record["id"]
        assert body["received_at"] == sync_payload["received_at"]

        compat_listing = client.get(
            "/api/orders",
            params={"symbol": "AAPL"},
            headers=headers,
        )
        assert compat_listing.status_code == 200
    assert captured[-1]["path"] == "/orders"


def test_position_order_uses_primary_exchange() -> None:
    submitted: list[dict[str, object]] = []

    class _StubOrdersClient:
        async def submit_order(self, order: Mapping[str, object]) -> OrderRecordPayload:
            payload = dict(order)
            submitted.append(payload)
            now = datetime.now(timezone.utc)
            return OrderRecordPayload(
                id=1,
                symbol=str(payload["symbol"]),
                side=str(payload.get("side", "")),
                status="Submitted",
                quantity=float(payload.get("quantity", 0)),
                filled_quantity=0.0,
                account=str(payload.get("account", "DU123")),
                order_type=str(payload.get("order_type", "MKT")),
                created_at=now,
                updated_at=now,
            )

        async def aclose(self) -> None:  # pragma: no cover - test stub cleanup
            return None

    class _StubAccountClient:
        base_url = "http://account-service"

        async def fetch_positions(self) -> AccountPositionsResponse:
            now = datetime.now(timezone.utc)
            return AccountPositionsResponse(
                account="DU123",
                currency="USD",
                updated_at=now,
                positions=[
                    AccountPosition(
                        account="DU123",
                        symbol="AAPL",
                        sec_type="STK",
                        exchange="NASDAQ",
                        currency="USD",
                        position=10,
                        avg_cost=150.0,
                    )
                ],
                count=1,
            )

        async def aclose(self) -> None:  # pragma: no cover - test stub cleanup
            return None

    resources = AppResources(
        orders_client=_StubOrdersClient(),
        account_client=_StubAccountClient(),
    )
    settings = AppSettings(service_discovery_enabled=False)
    application = create_app(settings=settings, resources=resources)

    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.post(
            "/orders/close_position",
            json={"symbol": "AAPL"},
            headers=headers,
        )

    assert response.status_code == 201
    assert submitted
    payload = submitted[0]
    assert payload["exchange"] == "SMART"
    assert payload["primary_exchange"] == "NASDAQ"


def test_normalise_submission_payload_for_futures() -> None:
    payload = {
        "symbol": " mnqz4 ",
        "side": "sell",
        "order_type": "mkt",
        "quantity": 2,
        "destination": "CME",
        "time_in_force": "day",
        "currency": "usd",
        "order_source": "Manual",
        "sec_type": "fut",
    }

    normalized = _normalise_submission_payload(payload)

    assert normalized["symbol"] == "MNQZ4"
    assert normalized["side"] == "SELL"
    assert normalized["order_type"] == "MKT"
    assert normalized["tif"] == "DAY"
    assert normalized["exchange"] == "CME"
    assert normalized["currency"] == "USD"
    assert normalized["order_source"] == "manual"
    assert "destination" not in normalized


def test_normalise_submission_payload_for_futures_with_expiry_symbol() -> None:
    payload = {
        "symbol": " esu4 ",
        "side": "buy",
        "order_type": "limit",
        "quantity": 1,
        "exchange": "GLOBEX",
        "sec_type": "fut",
    }

    normalized = _normalise_submission_payload(payload)

    assert normalized["symbol"] == "ESU4"
    assert normalized["side"] == "BUY"
    assert normalized["order_type"] == "LIMIT"
    assert normalized["exchange"] == "CME"


def test_normalise_submission_payload_for_met_future_normalises_exchange() -> None:
    payload = {
        "symbol": " met ",
        "side": "buy",
        "order_type": "mkt",
        "quantity": 1,
        "exchange": "SMART",
        "sec_type": "fut",
        "currency": "usd",
    }

    normalized = _normalise_submission_payload(payload)

    assert normalized["symbol"] == "MET"
    assert normalized["side"] == "BUY"
    assert normalized["order_type"] == "MKT"
    assert normalized["exchange"] == "CME"
    assert normalized["sec_type"] == "FUT"
    assert normalized["currency"] == "USD"


def test_orders_proxy_error_response() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "Invalid order"})

    transport = httpx.MockTransport(handler)
    resources = AppResources(
        orders_client=OrderServiceClient("http://orders", transport=transport)
    )
    settings = AppSettings(orders_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.post(
            "/orders",
            json={"symbol": "AAPL", "side": "BUY", "quantity": 0, "order_type": "MKT"},
            headers=headers,
        )
        assert response.status_code == 422
        assert response.json()["detail"] == "Invalid order"


def test_orders_proxy_unavailable() -> None:
    resources = AppResources()
    settings = AppSettings(orders_service_url=None)
    application = create_app(settings=settings, resources=resources)
    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        response = client.get("/orders", headers=headers)
        assert response.status_code == 503
        assert response.json()["detail"] == "Orders service client is not configured"


def test_websocket_json_safe_converts_datetime_and_nested_structures() -> None:
    timestamp = datetime(2024, 3, 10, 12, 30, tzinfo=timezone.utc)
    price = Decimal("123.45")
    identifier = uuid.uuid4()
    payload = {
        "timestamp": timestamp,
        "nested": {"values": [price, {"at": timestamp}]},
        "set_values": {"alpha", "beta"},
        "identifier": identifier,
    }

    result = _json_safe(payload)

    assert result["timestamp"] == timestamp.isoformat()
    assert result["nested"]["values"][0] == pytest.approx(float(price))
    assert result["nested"]["values"][1]["at"] == timestamp.isoformat()
    assert sorted(result["set_values"]) == ["alpha", "beta"]
    assert result["identifier"] == str(identifier)

def test_account_client_recovers_after_timeout_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "account-old.local":
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(
            200,
            json={
                "account": "DU789",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            },
        )

    transport = httpx.MockTransport(handler)

    class PatchedAccountServiceClient(AccountServiceClient):
        def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
            super().__init__(base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(account_routes, "AccountServiceClient", PatchedAccountServiceClient)

    resolve_calls = {"count": 0}

    async def fake_resolve(request: Request) -> tuple[str | None, float, str | None]:
        resolve_calls["count"] += 1
        if resolve_calls["count"] == 1:
            return "http://account-old.local", 5.0, None
        return "http://account-new.local", 5.0, None

    monkeypatch.setattr(account_routes, "_resolve_account_service_url", fake_resolve)

    original_invalidate = account_routes._invalidate_account_client
    invalidate_calls = {"count": 0}

    async def tracking_invalidate(request: Request) -> None:
        invalidate_calls["count"] += 1
        await original_invalidate(request)

    monkeypatch.setattr(account_routes, "_invalidate_account_client", tracking_invalidate)

    settings = AppSettings(account_service_url=None)
    application = create_app(settings=settings, resources=AppResources())

    with TestClient(application) as client:
        client.app.state.account_client = None
        client.app.state.account_client_url = None
        client.app.state.account_client_timeout = None
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        first = client.get("/account/summary", headers=headers)
        assert first.status_code == 200
        assert first.json()["account"] == "DEMO"
        assert hosts and hosts[0] == "account-old.local"
        assert invalidate_calls["count"] == 1
        assert client.app.state.account_client is None

        second = client.get("/account/summary", headers=headers)
        assert second.status_code == 200
        assert hosts[-1] == "account-new.local"
        assert resolve_calls["count"] >= 2
        rebuilt_client = client.app.state.account_client
        assert rebuilt_client is not None
        assert rebuilt_client.base_url == "http://account-new.local"
        assert second.json()["account"] == "DU789"


def test_account_client_rebuilds_when_url_changes_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host or "")
        if request.url.host == "account-one.local":
            payload = {
                "account": "DU111",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            }
        else:
            payload = {
                "account": "DU222",
                "currency": "USD",
                "updated_at": datetime(2024, 5, 1, tzinfo=timezone.utc).isoformat(),
                "fields": {},
                "metrics": {},
            }
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(handler)

    class PatchedAccountServiceClient(AccountServiceClient):
        def __init__(self, base_url: str, *, timeout: float = 5.0) -> None:
            super().__init__(base_url, timeout=timeout, transport=transport)

    monkeypatch.setattr(account_routes, "AccountServiceClient", PatchedAccountServiceClient)

    settings = AppSettings(
        account_service_url="http://account-one.local",
        account_request_timeout=1.0,
    )
    application = create_app(settings=settings, resources=AppResources())

    with TestClient(application) as client:
        token = _login_token(client)
        headers = {"Authorization": f"Bearer {token}"}

        first = client.get("/account/summary", headers=headers)
        assert first.status_code == 200
        assert first.json()["account"] == "DU111"
        assert hosts[0] == "account-one.local"
        first_client = client.app.state.account_client
        assert first_client is not None
        assert first_client.base_url == "http://account-one.local"
        assert client.app.state.account_client_timeout == 1.0

        client.app.state.settings = replace(
            client.app.state.settings,
            account_service_url="http://account-two.local",
            account_request_timeout=2.0,
        )

        second = client.get("/account/summary", headers=headers)
        assert second.status_code == 200
        assert second.json()["account"] == "DU222"
        assert hosts[-1] == "account-two.local"
        second_client = client.app.state.account_client
        assert second_client is not None
        assert second_client.base_url == "http://account-two.local"
        assert client.app.state.account_client_timeout == 2.0
        assert second_client is not first_client
