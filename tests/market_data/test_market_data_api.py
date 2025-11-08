"""Integration tests for the Market Data API FastAPI application."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncio
from typing import Any, Callable, Mapping, MutableMapping, Sequence
import pytest
from fastapi import status
from fastapi.testclient import TestClient

import src.market_data.service as service_module

from src.common.market_data import aggregate_records
from src.market_data import (
    HistoricalBar,
    HistoricalDataProvider,
    LocalDataIndexer,
    MarketDataApiResources,
    MarketDataApiSettings,
    MarketDataSubscription,
    RealTimeDataUnavailableError,
    create_app,
)
from src.market_data.service import (
    ActiveSubscriptionSnapshot,
    ContractQualificationError,
    MarketDataService,
    SubscriptionNotFoundError,
    SubscriptionUpsertResult,
    SymbolSubscriptionAmbiguousError,
    SymbolSubscriptionNotFoundError,
)

pytest.importorskip("pyarrow")
pytest.importorskip("fastapi")


def _generate_bars(start: datetime, count: int) -> list[HistoricalBar]:
    bars: list[HistoricalBar] = []
    for index in range(count):
        timestamp = start + timedelta(seconds=index)
        base = 100 + index
        bars.append(
            HistoricalBar(
                timestamp=timestamp,
                open=base,
                high=base + 0.5,
                low=base - 0.5,
                close=base + 0.25,
                volume=10 + index,
            )
        )
    return bars


class StubMarketDataService:
    def __init__(self) -> None:
        self.configs: dict[str, MarketDataSubscription] = {}
        self.historical: dict[str, list[dict[str, Any]]] = {}
        self.latest_bar: dict[str, dict[str, Any]] = {}
        self.latest_dom: dict[str, dict[str, Any]] = {}
        self.latest_ticker: dict[str, dict[str, Any]] = {}
        self.direct_bars_payload: list[dict[str, Any]] = []
        self.owners: dict[str, dict[str, int]] = {}

    async def startup(self) -> None:  # pragma: no cover - stub
        return None

    async def shutdown(self) -> None:  # pragma: no cover - stub
        return None

    async def upsert_subscription(
        self,
        config: MarketDataSubscription,
        *,
        replace_subscription_id: str | None = None,
        owner_id: str | None = None,
    ) -> SubscriptionUpsertResult:
        owner_key = owner_id or "__default__"
        if replace_subscription_id:
            self.configs.pop(replace_subscription_id, None)
            self.historical.pop(replace_subscription_id, None)
            self.latest_bar.pop(replace_subscription_id, None)
            self.latest_dom.pop(replace_subscription_id, None)
            self.latest_ticker.pop(replace_subscription_id, None)
            self.owners.pop(replace_subscription_id, None)

        self.configs[config.subscription_id] = config
        owners = self.owners.setdefault(config.subscription_id, {})
        total_before = sum(owners.values())
        owners[owner_key] = owners.get(owner_key, 0) + 1
        created_new_stream = total_before == 0
        snapshot = {
            "timestamp": datetime(2024, 1, 1, tzinfo=UTC).isoformat(),
            "open": 100.0,
            "high": 101.0,
            "low": 99.5,
            "close": 100.5,
            "volume": 10,
            "wap": 100.2,
            "count": 3,
        }
        self.historical[config.subscription_id] = [snapshot]
        self.latest_bar[config.subscription_id] = snapshot
        self.latest_dom[config.subscription_id] = {"depth": 0}
        self.latest_ticker[config.subscription_id] = {"last": 100.5}
        return SubscriptionUpsertResult(
            subscription_id=config.subscription_id,
            created_new_stream=created_new_stream,
        )

    async def remove_subscription(
        self,
        subscription_id: str,
        *,
        owner_id: str | None = None,
        source: str | None = None,
    ) -> None:
        owner_key = owner_id or "__default__"
        owners = self.owners.setdefault(subscription_id, {})
        count = owners.get(owner_key, 0)
        if count > 1:
            owners[owner_key] = count - 1
            return
        owners.pop(owner_key, None)
        if owners:
            return
        if subscription_id not in self.configs:
            raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
        self.configs.pop(subscription_id, None)
        self.historical.pop(subscription_id, None)
        self.latest_bar.pop(subscription_id, None)
        self.latest_dom.pop(subscription_id, None)
        self.latest_ticker.pop(subscription_id, None)
        self.owners.pop(subscription_id, None)

    async def list_active(self) -> list[ActiveSubscriptionSnapshot]:
        snapshots: list[ActiveSubscriptionSnapshot] = []
        for config in self.configs.values():
            owner_counts = self.owners.get(config.subscription_id, {})
            owner_payloads: dict[str, dict[str, Any]] = {}
            streams_summary: dict[str, dict[str, Any]] = {
                "dom": {"request_id": None, "subscribers": []},
                "ticker": {"request_id": None, "subscribers": []},
                "bars": {"request_id": None, "subscribers": []},
            }
            for owner_id, count in owner_counts.items():
                source_value = f"stub:{owner_id.split('::', 1)[0]}"
                feature_flags = {
                    "dom": bool(config.enable_dom),
                    "ticker": bool(config.enable_ticker),
                    "bars": bool(config.enable_bars),
                }
                attachments = [
                    {
                        "owner_id": owner_id,
                        "name": owner_id,
                        "source": source_value,
                        "subscribed_at": None,
                        "features": feature_flags,
                        "metadata": {"source": source_value},
                    }
                    for _ in range(count)
                ]
                owner_payloads[owner_id] = {
                    "dom": int(count) if feature_flags["dom"] else 0,
                    "ticker": int(count) if feature_flags["ticker"] else 0,
                    "bars": int(count) if feature_flags["bars"] else 0,
                    "reference_count": count,
                    "features": feature_flags,
                    "attachments": attachments,
                }
                for stream_key, enabled in feature_flags.items():
                    stream_block = streams_summary[stream_key]
                    if enabled:
                        stream_block.setdefault("total_references", 0)
                        stream_block["total_references"] += count
                        stream_block["subscribers"].append(
                            {
                                "owner_id": owner_id,
                                "name": owner_id,
                                "source": source_value,
                                "reference_count": count,
                                "subscribed_at": None,
                                "features": feature_flags,
                                "attachments": attachments,
                            }
                        )
            snapshots.append(
                ActiveSubscriptionSnapshot(
                    config=config, owners=owner_payloads, streams=streams_summary
                )
            )
        return snapshots

    async def get_historical_bars(self, subscription_id: str) -> list[dict[str, Any]] | None:
        return self.historical.get(subscription_id)

    async def get_latest_bar(
        self, subscription_id: str, *, force_refresh: bool = False
    ) -> dict[str, Any] | None:
        return self.latest_bar.get(subscription_id)

    async def get_latest_dom(
        self, subscription_id: str, *, force_refresh: bool = False, depth_rows: int | None = None
    ) -> dict[str, Any] | None:
        return self.latest_dom.get(subscription_id)

    async def get_latest_price(
        self, subscription_id: str, *, force_refresh: bool = False, snapshot: bool | None = None
    ) -> dict[str, Any] | None:
        return self.latest_ticker.get(subscription_id)

    async def fetch_direct_bars(
        self,
        symbol: str,
        *,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        use_rth: bool | None = None,
    ) -> list[dict[str, Any]]:
        return [dict(bar) for bar in self.direct_bars_payload]

    async def resolve_active_subscription(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
    ) -> MarketDataSubscription:
        matches = self._match_configs(
            symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
        if not matches:
            raise SymbolSubscriptionNotFoundError(f"No subscription for symbol {symbol}")
        if len(matches) > 1:
            raise SymbolSubscriptionAmbiguousError(
                f"Multiple subscriptions match {symbol}: "
                f"{', '.join(config.subscription_id for config in matches)}"
            )
        return matches[0]

    async def get_latest_bar_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        force_refresh: bool | None = None,
    ) -> dict[str, Any] | None:
        matches = self._match_configs(
            symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
        if not matches:
            return None
        return self.latest_bar.get(matches[0].subscription_id)

    async def get_latest_dom_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        depth_rows: int | None = None,
    ) -> dict[str, Any] | None:
        matches = self._match_configs(
            symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
        if not matches:
            return None
        return self.latest_dom.get(matches[0].subscription_id)

    async def get_latest_ticker_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        snapshot: bool = True,
    ) -> dict[str, Any] | None:
        matches = self._match_configs(
            symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )
        if not matches:
            return None
        return self.latest_ticker.get(matches[0].subscription_id)

    def _match_configs(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
    ) -> list[MarketDataSubscription]:
        symbol_key = symbol.upper()
        sec_type_key = sec_type.upper() if sec_type else None
        exchange_key = exchange.upper() if exchange else None
        currency_key = currency.upper() if currency else None
        local_symbol_key = local_symbol.upper() if local_symbol else None
        matches: list[MarketDataSubscription] = []
        for config in self.configs.values():
            if config.symbol.upper() != symbol_key:
                continue
            if sec_type_key and config.sec_type != sec_type_key:
                continue
            if exchange_key and (config.exchange or "") != exchange_key:
                continue
            if currency_key and (config.currency or "") != currency_key:
                continue
            local_value = config.local_symbol.upper() if config.local_symbol else ""
            if local_symbol_key and local_value != local_symbol_key:
                continue
            matches.append(config)
        return matches


def _create_application(
    tmp_path, service=None, *, settings: MarketDataApiSettings
) -> tuple[TestClient, HistoricalDataProvider]:
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)

    resources = MarketDataApiResources(
        provider=provider,
        indexer=indexer,
        market_data_service=service,
    )
    app = create_app(settings=settings, resources=resources)
    client = TestClient(app)
    return client, provider


def test_fetch_historical_range(
    tmp_path, market_data_api_settings_factory
) -> None:
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, provider = _create_application(tmp_path, settings=settings)

    start = datetime(2024, 1, 1, tzinfo=UTC)
    bars = _generate_bars(start, 5)
    asyncio.run(provider.cache_bars("ES", bars))

    with client:
        response = client.get(
            "/market/historical",
            params={
                "symbol": "ES",
                "start": (start + timedelta(seconds=1)).isoformat(),
                "end": (start + timedelta(seconds=3)).isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "ES"
        assert payload["count"] == 3
        timestamps = [item["timestamp"] for item in payload["items"]]
        assert timestamps[0] == (start + timedelta(seconds=1)).isoformat()
        assert payload["items"][0]["open"] == pytest.approx(bars[1].open)


def test_fetch_historical_range_uses_ib_fallback_when_cache_empty(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    base = datetime(2024, 4, 1, tzinfo=UTC)
    stub_service.direct_bars_payload = [
        {
            "symbol": "MNQ",
            "timestamp": base.isoformat(),
            "open": 15000.0,
            "high": 15010.0,
            "low": 14990.0,
            "close": 15005.0,
            "volume": 100.0,
        },
        {
            "symbol": "MNQ",
            "timestamp": (base + timedelta(minutes=5)).isoformat(),
            "open": 15005.0,
            "high": 15015.0,
            "low": 14995.0,
            "close": 15010.0,
            "volume": 120.0,
        },
    ]
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.get(
            "/market/historical",
            params={
                "symbol": "MNQ",
                "timeframe": "bar_5m",
                "start": base.isoformat(),
                "end": (base + timedelta(minutes=5)).isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == len(stub_service.direct_bars_payload)
        assert payload["items"][0]["timestamp"] == base.isoformat()
        assert payload["items"][0]["close"] == pytest.approx(15005.0)


def test_fetch_historical_range_prefers_ib_when_requested(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, provider = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    cached_start = datetime(2024, 3, 1, tzinfo=UTC)
    cached_bars = _generate_bars(cached_start, 3)
    asyncio.run(provider.cache_bars("MNQ", cached_bars))

    ib_start = datetime(2024, 5, 1, tzinfo=UTC)
    stub_service.direct_bars_payload = [
        {
            "symbol": "MNQ",
            "timestamp": ib_start.isoformat(),
            "open": 20000.0,
            "high": 20010.0,
            "low": 19990.0,
            "close": 20005.0,
            "volume": 250.0,
        },
        {
            "symbol": "MNQ",
            "timestamp": (ib_start + timedelta(minutes=1)).isoformat(),
            "open": 20005.0,
            "high": 20015.0,
            "low": 19995.0,
            "close": 20010.0,
            "volume": 275.0,
        },
    ]

    with client:
        response = client.get(
            "/market/historical",
            params={
                "symbol": "MNQ",
                "timeframe": "bar_1m",
                "source": "ib",
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == len(stub_service.direct_bars_payload)
        assert payload["items"][0]["timestamp"] == stub_service.direct_bars_payload[0]["timestamp"]
        assert payload["items"][0]["close"] == pytest.approx(20005.0)
        assert payload["start"] == stub_service.direct_bars_payload[0]["timestamp"]
        assert payload["end"] == stub_service.direct_bars_payload[-1]["timestamp"]


def test_startup_survives_redis_connection_failure(
    tmp_path, market_data_api_settings_factory
) -> None:
    class FailingRedisManager:
        def __init__(self) -> None:
            self.closed = False

        async def init_pool(self):
            raise ConnectionError("simulated redis connection failure")

        async def close(self) -> None:
            self.closed = True

    stub_service = StubMarketDataService()
    indexer = LocalDataIndexer(tmp_path)
    provider = HistoricalDataProvider(tmp_path, indexer=indexer)
    redis_manager = FailingRedisManager()

    resources = MarketDataApiResources(
        provider=provider,
        indexer=indexer,
        market_data_service=stub_service,
        redis_manager=redis_manager,  # type: ignore[arg-type]
    )
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_SERVICE_REGISTRY_ENABLED": True}
    )
    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        payload = health.json()
        assert payload["status"] == "ok"
        dependencies = payload["dependencies"]
        assert dependencies["provider"] is True
        assert dependencies["indexer"] is True

        subscriptions = client.get("/market/subscription")
        assert subscriptions.status_code == 200
        assert subscriptions.json() == []

    assert redis_manager.closed is True
    assert resources.redis_manager is None


def test_fetch_kline_aggregation(
    tmp_path, market_data_api_settings_factory
) -> None:
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, provider = _create_application(tmp_path, settings=settings)

    start = datetime(2024, 2, 1, tzinfo=UTC)
    bars = _generate_bars(start, 6)
    asyncio.run(provider.cache_bars("NQ", bars))

    with client:
        response = client.get(
            "/market/kline",
            params={
                "symbol": "NQ",
                "interval_seconds": 2,
                "duration_seconds": 6,
                "end": (start + timedelta(seconds=5)).isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "NQ"
        assert payload["interval_seconds"] == 2
        assert payload["count"] == 3
        first = payload["items"][0]
        assert first["timestamp"] == start.isoformat()
        assert first["high"] == pytest.approx(max(bar.high for bar in bars[:2]))


def test_fetch_kline_uses_ib_fallback_when_cache_empty(
    tmp_path, market_data_api_settings_factory, monkeypatch
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    base = datetime(2024, 4, 2, tzinfo=UTC)
    stub_service.direct_bars_payload = [
        {
            "symbol": "MNQ",
            "timestamp": (base + timedelta(minutes=offset)).isoformat(),
            "open": 15000.0 + offset,
            "high": 15005.0 + offset,
            "low": 14995.0 + offset,
            "close": 15002.5 + offset,
            "volume": 50.0 + offset,
        }
        for offset in (0, 5, 10)
    ]
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    end_time = base + timedelta(minutes=10)

    helper_calls: list[list[dict[str, Any]]] = []
    original_helper = aggregate_records

    def _record_helper(
        records: Sequence[Mapping[str, Any]],
        *,
        symbol: str | None,
        interval: timedelta,
        timestamp_getter: Callable[[Mapping[str, Any]], datetime | None],
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[MutableMapping[str, Any]]:
        helper_calls.append([dict(record) for record in records])
        return original_helper(
            records,
            symbol=symbol,
            interval=interval,
            timestamp_getter=timestamp_getter,
            start=start,
            end=end,
        )

    monkeypatch.setattr(
        "src.market_data.routes.market.aggregate_records",
        _record_helper,
    )

    with client:
        response = client.get(
            "/market/kline",
            params={
                "symbol": "MNQ",
                "timeframe": "bar_5m",
                "interval_seconds": 300,
                "duration_seconds": 900,
                "end": end_time.isoformat(),
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["count"] == 3
        assert payload["items"][0]["timestamp"] == base.isoformat()
        assert payload["items"][0]["open"] == pytest.approx(15000.0)

        assert len(helper_calls) == 1
        assert helper_calls[0] == stub_service.direct_bars_payload
def test_get_availability(
    tmp_path, market_data_api_settings_factory
) -> None:
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, provider = _create_application(tmp_path, settings=settings)

    start = datetime(2024, 3, 1, tzinfo=UTC)
    bars = _generate_bars(start, 3)
    asyncio.run(provider.cache_bars("CL", bars))

    with client:
        response = client.get(
            "/market/availability",
            params={"symbol": "CL"},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["symbol"] == "CL"
        assert payload["file_count"] == 1
        assert payload["start"].startswith("2024-03-01T00:00:00")
        assert payload["status"] == "ready"

        missing = client.get(
            "/market/availability",
            params={"symbol": "UNKNOWN"},
        )
        assert missing.status_code == 200
        missing_payload = missing.json()
        assert missing_payload["status"] == "missing"
        assert missing_payload["file_count"] == 0
        assert missing_payload["suggested_start"]
        assert missing_payload["suggested_end"]
def test_subscription_routes_use_stub_service(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": True,
            },
        )
        assert response.status_code == 200
        payload = response.json()
        subscription_id = payload["subscription_id"]
        assert subscription_id in stub_service.configs
        snapshots = payload.get("snapshots") or {}
        bars_payload: list[dict[str, Any]] | None = None
        if isinstance(snapshots, Mapping):
            history_entry = snapshots.get("historical")
            if isinstance(history_entry, Mapping):
                candidate_bars = history_entry.get("bars")
                if isinstance(candidate_bars, list) and candidate_bars:
                    bars_payload = [dict(bar) for bar in candidate_bars if isinstance(bar, Mapping)]
        if bars_payload is None:
            legacy_bars = payload.get("historical_bars")
            if isinstance(legacy_bars, list) and legacy_bars:
                bars_payload = [dict(bar) for bar in legacy_bars if isinstance(bar, Mapping)]
        assert bars_payload is not None and bars_payload
        assert bars_payload[0]["open"] == 100.0
        assert payload["status"] == "created"

        listing = client.get("/market/subscription")
        assert listing.status_code == 200
        body = listing.json()
        assert len(body) == 1
        state = body[0]
        assert state["symbol"] == "ES"
        assert state["subscription_id"] == subscription_id
        assert state["enable_bars"] is True
        assert state["enable_dom"] is False
        subscribers = state.get("subscribers")
        if isinstance(subscribers, list):
            dom_subscribers = [
                subscriber
                for subscriber in subscribers
                if subscriber.get("stream") == "dom"
            ]
            bar_subscribers = [
                subscriber
                for subscriber in subscribers
                if subscriber.get("stream") == "bars"
            ]
        else:
            dom_subscribers = state.get("dom_subscribers", [])
            bar_subscribers = state.get("bar_subscribers", [])
        assert dom_subscribers == []
        assert [item["owner_id"] for item in bar_subscribers] == ["__default__"]
        assert bar_subscribers[0]["source"] == "stub:__default__"

        latest_bar = client.get(
            "/market/bar/latest",
            params={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
            },
        )
        assert latest_bar.status_code == 200
        assert latest_bar.json()["close"] == 100.5

        stop = client.post(
            "/market/subscription/stop",
            json={"subscription_id": subscription_id},
        )
        assert stop.status_code == 202
        assert stop.json()["subscription_id"] == subscription_id

        missing = client.get(
            "/market/bar/latest",
            params={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
                "ensure_snapshot": False,
            },
        )
        assert missing.status_code == 404


def test_subscription_start_allows_replacing_existing_subscription(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        initial = client.post(
            "/market/subscription/start",
            json={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "SMART",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": True,
            },
        )
        assert initial.status_code == 200
        initial_id = initial.json()["subscription_id"]
        assert initial_id == "ES"

        updated = client.post(
            "/market/subscription/start",
            json={
                "subscription_id": initial_id,
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": True,
            },
        )
        assert updated.status_code == 200
        updated_payload = updated.json()
        updated_id = updated_payload["subscription_id"]
        assert updated_id == "ES"
        assert updated_payload["status"] == "created"

        listing = client.get("/market/subscription")
        assert listing.status_code == 200
        payload = listing.json()
        assert [item["subscription_id"] for item in payload] == [updated_id]
        assert payload[0]["exchange"] == "CME"
        subscribers = payload[0].get("subscribers")
        if isinstance(subscribers, list):
            bar_subscribers = [
                subscriber
                for subscriber in subscribers
                if subscriber.get("stream") == "bars"
            ]
        else:
            bar_subscribers = payload[0].get("bar_subscribers", [])
        assert [item["owner_id"] for item in bar_subscribers] == ["__default__"]


def test_subscription_start_handles_contract_qualification_failure(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()

    async def _fail(*_args: Any, **_kwargs: Any) -> SubscriptionUpsertResult:
        raise ContractQualificationError(
            "Unable to qualify contract for UNKNOWN_0; IB did not return a conId"
        )

    stub_service.upsert_subscription = _fail  # type: ignore[assignment]

    settings = market_data_api_settings_factory({"MARKET_DATA_APP_DEBUG": True})
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "UNKNOWN_0",
                "sec_type": "STK",
                "exchange": "SMART",
                "enable_dom": False,
                "enable_ticker": False,
                "enable_bars": True,
            },
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["detail"] == (
        "Unable to qualify contract for UNKNOWN_0; IB did not return a conId"
    )


@pytest.mark.parametrize(
    "endpoint,method_name",
    [
        ("/market/bar/latest", "get_latest_bar_by_symbol"),
        ("/market/ticker/latest", "get_latest_ticker_by_symbol"),
        ("/market/dom/latest", "get_latest_dom_by_symbol"),
    ],
)
def test_latest_routes_report_realtime_failures(
    tmp_path, market_data_api_settings_factory, endpoint, method_name
) -> None:
    stub_service = StubMarketDataService()

    async def _fail(*args, **kwargs):
        raise RealTimeDataUnavailableError(
            "IB failure", reason="ib_request_failed"
        )

    setattr(stub_service, method_name, _fail)

    settings = market_data_api_settings_factory(
        {"MARKET_DATA_APP_DEBUG": True}
    )
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.get(
            endpoint,
            params={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
            },
        )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    payload = response.json()
    detail = payload["detail"]
    assert detail["message"] == "IB failure"
    assert detail["reason"] == "ib_request_failed"


@pytest.mark.parametrize(
    "endpoint,method_name",
    [
        ("/market/bar/latest", "get_latest_bar_by_symbol"),
        ("/market/ticker/latest", "get_latest_ticker_by_symbol"),
        ("/market/dom/latest", "get_latest_dom_by_symbol"),
    ],
)
def test_latest_routes_return_placeholder_on_no_data(
    tmp_path, market_data_api_settings_factory, endpoint, method_name
) -> None:
    stub_service = StubMarketDataService()

    async def _placeholder(*args, **kwargs):
        payload = {
            "subscription_id": "ES",
            "symbol": "ES",
            "status": "no_data",
            "reason": "ib_no_data",
        }
        if method_name == "get_latest_dom_by_symbol":
            payload.update({"bids": [], "asks": [], "depth": 0})
        if method_name == "get_latest_bar_by_symbol":
            payload.update({"timestamp": None, "open": None, "high": None, "low": None, "close": None})
        if method_name == "get_latest_ticker_by_symbol":
            payload.update({"timestamp": None, "last": None})
        return payload

    setattr(stub_service, method_name, _placeholder)

    settings = market_data_api_settings_factory({"MARKET_DATA_APP_DEBUG": True})
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.get(
            endpoint,
            params={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
            },
        )

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] == "no_data"
    assert payload["reason"] == "ib_no_data"
    assert payload["symbol"] == "ES"


def test_dom_latest_returns_placeholder_on_dom_unsupported(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()

    async def _unsupported(*args, **kwargs):
        return {
            "subscription_id": "ES",
            "symbol": "ES",
            "sec_type": "FUT",
            "exchange": "CME",
            "status": "no_data",
            "reason": "ib_dom_unsupported",
            "timestamp": None,
            "depth": 5,
            "bids": [],
            "asks": [],
        }

    stub_service.get_latest_dom_by_symbol = _unsupported  # type: ignore[assignment]

    settings = market_data_api_settings_factory({"MARKET_DATA_APP_DEBUG": True})
    client, _ = _create_application(
        tmp_path, service=stub_service, settings=settings
    )

    with client:
        response = client.get(
            "/market/dom/latest",
            params={
                "symbol": "ES",
                "sec_type": "FUT",
                "exchange": "CME",
            },
        )

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] == "no_data"
    assert payload["reason"] == "ib_dom_unsupported"
    assert payload["symbol"] == "ES"
    assert payload["bids"] == []
    assert payload["asks"] == []


@pytest.mark.anyio()
async def test_upsert_subscription_adds_new_owner_without_restart(
    monkeypatch, market_data_service_settings_factory
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)

    bootstrap_calls: list[str] = []
    start_calls: list[str] = []
    stop_calls: list[str] = []

    async def fake_bootstrap(self: MarketDataService, handle: service_module._SubscriptionHandle) -> None:
        bootstrap_calls.append(handle.config.subscription_id)

    async def fake_start(self: service_module._SubscriptionHandle) -> None:
        start_calls.append(self.config.subscription_id)

    async def fake_stop(
        self: service_module._SubscriptionHandle, reason: str | None = None
    ) -> None:
        stop_calls.append(self.config.subscription_id)

    async def fake_resolve_contract(self: MarketDataService, config: MarketDataSubscription) -> object:
        return object()

    monkeypatch.setattr(
        service_module.MarketDataService,
        "_bootstrap_subscription",
        fake_bootstrap,
        raising=False,
    )
    monkeypatch.setattr(
        service_module.MarketDataService,
        "_resolve_contract",
        fake_resolve_contract,
        raising=False,
    )
    monkeypatch.setattr(service_module._SubscriptionHandle, "start", fake_start, raising=False)
    monkeypatch.setattr(service_module._SubscriptionHandle, "stop", fake_stop, raising=False)

    config_a = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
    )
    result_a = await service.upsert_subscription(config_a, owner_id="owner-a")

    assert start_calls == ["ES"]
    assert bootstrap_calls == ["ES"]
    assert stop_calls == []
    assert result_a.created_new_stream is True
    assert result_a.status == "created"

    config_b = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
    )
    result_b = await service.upsert_subscription(config_b, owner_id="owner-b")

    assert start_calls == ["ES"]
    assert bootstrap_calls == ["ES"]
    assert stop_calls == []
    assert result_b.created_new_stream is False
    assert result_b.status == "attached"
    assert service._subscription_owners["ES"] == {"owner-a": 1, "owner-b": 1}


@pytest.mark.anyio()
async def test_upsert_subscription_upgrades_features_in_place(
    monkeypatch, market_data_service_settings_factory
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)

    bootstrap_calls: list[str] = []
    start_calls: list[str] = []
    stop_calls: list[str] = []
    bar_calls: list[str] = []

    async def fake_bootstrap(self: MarketDataService, handle: service_module._SubscriptionHandle) -> None:
        bootstrap_calls.append(handle.config.subscription_id)

    async def fake_start(self: service_module._SubscriptionHandle) -> None:
        start_calls.append(self.config.subscription_id)

    async def fake_stop(
        self: service_module._SubscriptionHandle, reason: str | None = None
    ) -> None:
        stop_calls.append(self.config.subscription_id)

    async def fake_resolve_contract(self: MarketDataService, config: MarketDataSubscription) -> object:
        return object()

    def fake_bar_start(self: service_module._SubscriptionHandle) -> None:
        bar_calls.append(self.config.subscription_id)

    monkeypatch.setattr(
        service_module.MarketDataService,
        "_bootstrap_subscription",
        fake_bootstrap,
        raising=False,
    )
    monkeypatch.setattr(
        service_module.MarketDataService,
        "_resolve_contract",
        fake_resolve_contract,
        raising=False,
    )
    monkeypatch.setattr(service_module._SubscriptionHandle, "start", fake_start, raising=False)
    monkeypatch.setattr(service_module._SubscriptionHandle, "stop", fake_stop, raising=False)
    monkeypatch.setattr(
        service_module._SubscriptionHandle,
        "ensure_bar_stream_started",
        fake_bar_start,
        raising=False,
    )

    initial = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
    )
    await service.upsert_subscription(initial, owner_id="alpha")

    upgrade = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=True
    )
    upgrade_result = await service.upsert_subscription(upgrade, owner_id="alpha")

    assert start_calls == ["ES"]
    assert bar_calls == ["ES"]
    assert stop_calls == []
    assert bootstrap_calls == ["ES", "ES"]
    handle = service._subscriptions["ES"]
    assert handle.config.enable_bars is True
    assert handle.config.enable_ticker is True
    assert upgrade_result.created_new_stream is False


@pytest.mark.anyio()
async def test_remove_subscription_only_stops_on_last_owner(
    monkeypatch, market_data_service_settings_factory
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)

    bootstrap_calls: list[str] = []
    start_calls: list[str] = []
    stop_calls: list[str] = []

    async def fake_bootstrap(self: MarketDataService, handle: service_module._SubscriptionHandle) -> None:
        bootstrap_calls.append(handle.config.subscription_id)

    async def fake_start(self: service_module._SubscriptionHandle) -> None:
        start_calls.append(self.config.subscription_id)

    async def fake_stop(
        self: service_module._SubscriptionHandle, reason: str | None = None
    ) -> None:
        stop_calls.append(self.config.subscription_id)

    async def fake_resolve_contract(self: MarketDataService, config: MarketDataSubscription) -> object:
        return object()

    monkeypatch.setattr(
        service_module.MarketDataService,
        "_bootstrap_subscription",
        fake_bootstrap,
        raising=False,
    )
    monkeypatch.setattr(
        service_module.MarketDataService,
        "_resolve_contract",
        fake_resolve_contract,
        raising=False,
    )
    monkeypatch.setattr(service_module._SubscriptionHandle, "start", fake_start, raising=False)
    monkeypatch.setattr(service_module._SubscriptionHandle, "stop", fake_stop, raising=False)

    config = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
    )
    await service.upsert_subscription(config, owner_id="owner-a")
    await service.upsert_subscription(
        MarketDataSubscription(
            symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
        ),
        owner_id="owner-b",
    )

    await service.remove_subscription("ES", owner_id="owner-a")

    assert stop_calls == []
    assert "ES" in service._subscriptions
    assert service._subscription_owners["ES"] == {"owner-b": 1}

    await service.remove_subscription("ES", owner_id="owner-b")

    assert stop_calls == ["ES"]
    assert "ES" not in service._subscriptions
    passive_record = service._passive_configs.get("ES")
    assert passive_record is not None
    assert passive_record.config.subscription_id == "ES"


@pytest.mark.anyio()
async def test_repeated_start_stop_balances_reference_counts(
    monkeypatch, market_data_service_settings_factory
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)

    start_calls: list[str] = []
    stop_calls: list[str] = []

    async def fake_bootstrap(self: MarketDataService, handle: service_module._SubscriptionHandle) -> None:
        return None

    async def fake_start(self: service_module._SubscriptionHandle) -> None:
        start_calls.append(self.config.subscription_id)

    async def fake_stop(
        self: service_module._SubscriptionHandle, reason: str | None = None
    ) -> None:
        stop_calls.append(self.config.subscription_id)

    async def fake_resolve_contract(self: MarketDataService, config: MarketDataSubscription) -> object:
        return object()

    monkeypatch.setattr(
        service_module.MarketDataService,
        "_bootstrap_subscription",
        fake_bootstrap,
        raising=False,
    )
    monkeypatch.setattr(
        service_module.MarketDataService,
        "_resolve_contract",
        fake_resolve_contract,
        raising=False,
    )
    monkeypatch.setattr(service_module._SubscriptionHandle, "start", fake_start, raising=False)
    monkeypatch.setattr(service_module._SubscriptionHandle, "stop", fake_stop, raising=False)

    config = MarketDataSubscription(
        symbol="ES", enable_ticker=True, enable_dom=False, enable_bars=False
    )

    first = await service.upsert_subscription(config, owner_id="alpha")
    second = await service.upsert_subscription(config, owner_id="alpha")
    third = await service.upsert_subscription(config, owner_id="beta")

    assert first.created_new_stream is True
    assert second.created_new_stream is False
    assert third.created_new_stream is False
    assert start_calls == ["ES"]
    assert service._subscription_owners["ES"] == {"alpha": 2, "beta": 1}

    await service.remove_subscription("ES", owner_id="alpha")
    assert "ES" in service._subscriptions
    assert service._subscription_owners["ES"] == {"alpha": 1, "beta": 1}
    assert stop_calls == []

    await service.remove_subscription("ES", owner_id="beta")
    assert service._subscription_owners["ES"] == {"alpha": 1}
    assert stop_calls == []

    await service.remove_subscription("ES", owner_id="alpha")
    assert stop_calls == ["ES"]
    assert "ES" not in service._subscriptions
