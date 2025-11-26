"""Integration tests for the Market Data API FastAPI application."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncio
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence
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
        self._owner_attachments: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.upsert_invocations: list[dict[str, Any]] = []

    async def startup(self) -> None:  # pragma: no cover - stub
        return None

    async def shutdown(self) -> None:  # pragma: no cover - stub
        return None

    @staticmethod
    def _parse_owner(owner_token: str | None) -> tuple[str, str, str]:
        token = owner_token or "__default__::unknown::default"
        owner, stream, source = token.split("::", 2) if "::" in token else (token, "unknown", "default")
        return owner or "__default__", stream or "unknown", source or "default"

    @staticmethod
    def _sources_match(candidate: str | None, requested: str | None) -> bool:
        if not requested:
            return True
        if candidate == requested:
            return True
        if candidate and candidate.startswith("stub:"):
            suffix = candidate.split("stub:", 1)[-1]
            if suffix == requested:
                return True
        return False

    @staticmethod
    def _feature_map(config: MarketDataSubscription) -> dict[str, bool]:
        return {
            "dom": bool(config.enable_dom),
            "ticker": bool(config.enable_ticker),
            "bars": bool(config.enable_bars),
        }

    @staticmethod
    def _resolve_stream(config: MarketDataSubscription) -> str:
        if config.enable_dom:
            return "dom"
        if config.enable_ticker:
            return "ticker"
        if config.enable_bars:
            return "bars"
        return "ticker"

    async def upsert_subscription(
        self,
        config: MarketDataSubscription,
        *,
        replace_subscription_id: str | None = None,
        owner_id: str | None = None,
    ) -> SubscriptionUpsertResult:
        metadata_snapshot = dict(config.metadata) if config.metadata else None
        stream_token = self._resolve_stream(config)
        feature_snapshot = self._feature_map(config)
        self.upsert_invocations.append(
            {
                "subscription_id": config.subscription_id,
                "stream": stream_token,
                "enable_dom": bool(config.enable_dom),
                "enable_ticker": bool(config.enable_ticker),
                "enable_bars": bool(config.enable_bars),
                "owner_id": owner_id,
                "metadata": metadata_snapshot,
                "replace": replace_subscription_id,
            }
        )
        if replace_subscription_id:
            self.configs.pop(replace_subscription_id, None)
            self.historical.pop(replace_subscription_id, None)
            self.latest_bar.pop(replace_subscription_id, None)
            self.latest_dom.pop(replace_subscription_id, None)
            self.latest_ticker.pop(replace_subscription_id, None)
            self._owner_attachments.pop(replace_subscription_id, None)

        existing = self.configs.get(config.subscription_id)
        if existing is not None:
            config.enable_dom = config.enable_dom or bool(existing.enable_dom)
            config.enable_ticker = config.enable_ticker or bool(existing.enable_ticker)
            config.enable_bars = config.enable_bars or bool(existing.enable_bars)

        self.configs[config.subscription_id] = config
        owner_states = self._owner_attachments.setdefault(config.subscription_id, {})
        total_before = sum(len(entries) for entries in owner_states.values())

        owner_token = owner_id or f"__default__::{self._resolve_stream(config)}::default"
        owner, stream, source = self._parse_owner(owner_token)
        features = feature_snapshot
        resolved_source = source if source not in {"default", ""} else f"stub:{owner}"
        subscribed_at = datetime(2024, 1, 1, tzinfo=UTC)
        attachment = {
            "owner_token": owner_token,
            "owner_id": owner,
            "name": owner,
            "stream": stream,
            "source": resolved_source,
            "features": features,
            "metadata": {"source": resolved_source, "owner_id": owner},
            "subscribed_at": subscribed_at.isoformat(),
            "pushed_at": (subscribed_at + timedelta(minutes=5)).isoformat(),
        }
        owner_entries = owner_states.setdefault(owner_token, [])
        created_new_stream = total_before == 0 or not owner_entries
        owner_entries.append(attachment)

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
        streams: Iterable[str] | None = None,
        source: str | None = None,
    ) -> None:
        owner_states = self._owner_attachments.get(subscription_id)
        owner_token = owner_id or "__default__::unknown::default"
        requested_streams: tuple[str, ...] = ()
        if streams is not None:
            requested_streams = tuple(
                token
                for token in (
                    (stream.strip().lower() if isinstance(stream, str) else None)
                    for stream in streams
                )
                if token
            )
            if not requested_streams:
                raise SubscriptionNotFoundError(
                    f"subscription {subscription_id} not found"
                )
        if owner_states is not None:
            normalized_source = source.strip() if isinstance(source, str) else None
            entries = owner_states.get(owner_token, [])
            owner_name = None
            if owner_token and owner_token != owner_id:
                owner_name, _, _ = self._parse_owner(owner_token)
            else:
                owner_name = self._parse_owner(owner_token)[0]
            if not entries and owner_id:
                search_owner = owner_name or owner_id
                for candidate_token, candidate_entries in owner_states.items():
                    if not candidate_entries:
                        continue
                    candidate_owner = candidate_entries[0].get("owner_id")
                    if candidate_owner != search_owner:
                        continue
                    if normalized_source:
                        if not any(
                            self._sources_match(entry.get("source"), normalized_source)
                            for entry in candidate_entries
                        ):
                            continue
                    entries = candidate_entries
                    owner_token = candidate_token
                    break
            if entries:
                removed_any = False
                if requested_streams:
                    for stream_token in requested_streams:
                        for index in range(len(entries) - 1, -1, -1):
                            candidate = entries[index]
                            candidate_stream = (candidate.get("stream") or "").lower()
                            if candidate_stream != stream_token:
                                continue
                            candidate_source = candidate.get("source")
                            if normalized_source and not self._sources_match(
                                candidate_source, normalized_source
                            ):
                                continue
                            entries.pop(index)
                            removed_any = True
                            break
                    if not removed_any:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                else:
                    removed_index: int | None = None
                    if source:
                        normalized_source = source.strip()
                        for index in range(len(entries) - 1, -1, -1):
                            candidate = entries[index]
                            candidate_source = candidate.get("source")
                            if candidate_source == normalized_source:
                                removed_index = index
                                break
                    else:
                        removed_index = len(entries) - 1
                    if removed_index is None or removed_index < 0:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                    entries.pop(removed_index)
                if not entries:
                    owner_states.pop(owner_token, None)
        if owner_states:
            self._owner_attachments[subscription_id] = owner_states
            config = self.configs.get(subscription_id)
            if config is not None:
                enable_dom = False
                enable_ticker = False
                enable_bars = False
                for attachments in owner_states.values():
                    for attachment in attachments:
                        features = attachment.get("features", {})
                        enable_dom = enable_dom or bool(features.get("dom"))
                        enable_ticker = enable_ticker or bool(features.get("ticker"))
                        enable_bars = enable_bars or bool(features.get("bars"))
                config.enable_dom = enable_dom
                config.enable_ticker = enable_ticker
                config.enable_bars = enable_bars
        else:
            self._owner_attachments.pop(subscription_id, None)
        if subscription_id not in self.configs:
            raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
        if not owner_states:
            self.configs.pop(subscription_id, None)
            self.historical.pop(subscription_id, None)
            self.latest_bar.pop(subscription_id, None)
            self.latest_dom.pop(subscription_id, None)
            self.latest_ticker.pop(subscription_id, None)
            self._owner_attachments.pop(subscription_id, None)

    async def list_active(self) -> list[ActiveSubscriptionSnapshot]:
        snapshots: list[ActiveSubscriptionSnapshot] = []
        for config in self.configs.values():
            owner_states = self._owner_attachments.get(config.subscription_id, {})
            owner_payloads: dict[str, dict[str, Any]] = {}
            streams_summary: dict[str, dict[str, Any]] = {
                "dom": {"request_id": None, "enabled": bool(config.enable_dom), "subscribers": []},
                "ticker": {
                    "request_id": None,
                    "enabled": bool(config.enable_ticker),
                    "subscribers": [],
                },
                "bars": {"request_id": None, "enabled": bool(config.enable_bars), "subscribers": []},
            }
            for owner_token, attachments in owner_states.items():
                feature_totals = {"dom": 0, "ticker": 0, "bars": 0}
                attachment_payloads: list[dict[str, Any]] = []
                latest_source: str | None = None
                for attachment in attachments:
                    features = attachment["features"]
                    attachment_payload = {
                        "owner_id": attachment["owner_id"],
                        "name": attachment["name"],
                        "source": attachment["source"],
                        "subscribed_at": attachment["subscribed_at"],
                        "pushed_at": attachment.get("pushed_at"),
                        "features": features,
                        "metadata": dict(attachment["metadata"]),
                    }
                    attachment_payloads.append(attachment_payload)
                    latest_source = attachment["source"]
                    for key, enabled in features.items():
                        if enabled:
                            feature_totals[key] += 1
                reference_count = sum(feature_totals.values())
                owner_payloads[owner_token] = {
                    "dom": feature_totals["dom"],
                    "ticker": feature_totals["ticker"],
                    "bars": feature_totals["bars"],
                    "reference_count": reference_count,
                    "features": {
                        "dom": feature_totals["dom"] > 0,
                        "ticker": feature_totals["ticker"] > 0,
                        "bars": feature_totals["bars"] > 0,
                    },
                    "attachments": [dict(item) for item in attachment_payloads],
                }
                for stream_key in ("dom", "ticker", "bars"):
                    total = feature_totals[stream_key]
                    if total == 0:
                        continue
                    stream_block = streams_summary[stream_key]
                    stream_block.setdefault("total_references", 0)
                    stream_block["total_references"] += total
                    stream_block["subscribers"].append(
                        {
                            "owner_id": owner_token,
                            "name": attachment_payloads[-1]["name"]
                            if attachment_payloads
                            else owner_token,
                            "source": latest_source or owner_token,
                            "reference_count": total,
                            "subscribed_at": attachment_payloads[-1][
                                "subscribed_at"
                            ]
                            if attachment_payloads
                            else None,
                            "pushed_at": attachment_payloads[-1].get("pushed_at")
                            if attachment_payloads
                            else None,
                            "features": {
                                "dom": feature_totals["dom"] > 0,
                                "ticker": feature_totals["ticker"] > 0,
                                "bars": feature_totals["bars"] > 0,
                            },
                            "metadata": {"source": latest_source or owner_token},
                            "attachments": [dict(item) for item in attachment_payloads],
                        }
                    )
            snapshots.append(
                ActiveSubscriptionSnapshot(
                    config=config, owners=owner_payloads, streams=streams_summary
                )
            )
        return snapshots

    async def start_subscription(
        self,
        *,
        symbol: str,
        sec_type: str,
        exchange: str | None,
        enable_dom: bool,
        enable_ticker: bool,
        enable_bars: bool,
        owner_id: str | None = None,
        source: str | None = None,
    ) -> SubscriptionUpsertResult:
        enabled_streams = []
        if enable_dom:
            enabled_streams.append("dom")
        if enable_ticker:
            enabled_streams.append("ticker")
        if enable_bars:
            enabled_streams.append("bars")
        result: SubscriptionUpsertResult | None = None
        for index, stream in enumerate(enabled_streams):
            config = MarketDataSubscription(
                symbol=symbol,
                sec_type=sec_type,
                exchange=exchange,
                enable_dom=stream == "dom",
                enable_ticker=stream == "ticker",
                enable_bars=stream == "bars",
            )
            result = await self.upsert_subscription(
                config,
                replace_subscription_id=None if index else None,
                owner_id=f"{owner_id or '__default__'}::{stream}::{source or 'default'}",
            )
        if result is None:
            raise AssertionError("No streams were requested")
        return result

    async def stop_subscription(
        self,
        subscription_id: str,
        *,
        owner_id: str | None = None,
        source: str | None = None,
    ) -> None:
        await self.remove_subscription(subscription_id, owner_id=owner_id, source=source)

    async def list_subscriptions(self) -> list[ActiveSubscriptionSnapshot]:
        return await self.list_active()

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
                "enable_ticker": True,
                "enable_bars": True,
                "owner_id": "test-owner",
            },
        )
        assert response.status_code == 200
        payload = response.json()
        subscription_id = payload["subscription_id"]
        assert subscription_id in stub_service.configs
        assert payload["symbol"] == "ES"
        assert payload["enable_dom"] is False
        assert payload["enable_ticker"] is True
        assert payload["enable_bars"] is True
        assert payload.get("historical_bars") is None
        bar_subscribers = payload.get("bar_subscribers")
        assert isinstance(bar_subscribers, list) and bar_subscribers
        assert bar_subscribers[0]["owner_id"] == "test-owner"
        assert bar_subscribers[0]["source"] == "test-owner"
        ticker_subscribers = payload.get("ticker_subscribers")
        assert isinstance(ticker_subscribers, list) and ticker_subscribers
        assert ticker_subscribers[0]["owner_id"] == "test-owner"
        assert ticker_subscribers[0]["source"] == "test-owner"
        assert payload["status"] == "created"
        assert len(stub_service.upsert_invocations) == 2
        streams = [entry["stream"] for entry in stub_service.upsert_invocations]
        assert streams == ["ticker", "bars"]
        for entry in stub_service.upsert_invocations:
            metadata = entry["metadata"] or {}
            assert metadata.get("source") == "test-owner"
            assert metadata.get("owner_id") == "test-owner"
            assert entry["owner_id"].endswith(f"::{entry['stream']}::test-owner")

        listing = client.get("/market/subscription")
        assert listing.status_code == 200
        body = listing.json()
        assert len(body) == 1
        state = body[0]
        assert state["symbol"] == "ES"
        assert state["subscription_id"] == subscription_id
        assert state["enable_bars"] is True
        assert state["enable_ticker"] is True
        assert state["enable_dom"] is False
        assert [item["owner_id"] for item in state["bar_subscribers"]] == ["test-owner"]
        assert state["bar_subscribers"][0]["source"] == "test-owner"
        assert [item["owner_id"] for item in state["ticker_subscribers"]] == ["test-owner"]
        assert state["ticker_subscribers"][0]["source"] == "test-owner"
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

        stop_ticker_payload = {
            "subscription_id": subscription_id,
            "symbol": "ES",
            "sec_type": "FUT",
            "exchange": "CME",
            "enable_dom": True,
            "enable_bars": True,
            "enable_ticker": False,
            "owner_id": "test-owner",
            "source": "test-owner",
        }

        stop_ticker = client.post(
            "/market/subscription/stop",
            json=stop_ticker_payload,
        )
        assert stop_ticker.status_code == 202
        ticker_stop_payload = stop_ticker.json()
        assert ticker_stop_payload["subscription_id"] == subscription_id
        assert ticker_stop_payload["enable_ticker"] is False
        assert ticker_stop_payload["enable_bars"] is True
        assert ticker_stop_payload["enable_dom"] is False
        assert ticker_stop_payload["status"] == "updated"
        assert ticker_stop_payload["bar_subscribers"]
        assert ticker_stop_payload["subscribers"]

        stop_bars_payload = dict(stop_ticker_payload)
        stop_bars_payload.update(enable_bars=False)

        stop_bars = client.post(
            "/market/subscription/stop",
            json=stop_bars_payload,
        )
        assert stop_bars.status_code == 202
        stop_payload = stop_bars.json()
        assert stop_payload["subscription_id"] == subscription_id
        assert stop_payload["enable_bars"] is False
        assert stop_payload["enable_ticker"] is False
        assert stop_payload["enable_dom"] is False
        assert stop_payload["status"] == "stopped"
        assert stop_payload["subscribers"] == []
        assert stop_payload["bar_subscribers"] == []
        assert stop_payload["ticker_subscribers"] == []
        assert stop_payload["dom_subscribers"] == []
        assert set(stop_payload) == {
            "subscription_id",
            "symbol",
            "enable_dom",
            "enable_ticker",
            "enable_bars",
            "status",
            "subscribers",
            "dom_subscribers",
            "ticker_subscribers",
            "bar_subscribers",
            "historical_bars",
        }

        repeat_stop = client.post(
            "/market/subscription/stop",
            json=stop_bars_payload,
        )
        assert repeat_stop.status_code == 202
        repeat_payload = repeat_stop.json()
        assert repeat_payload["subscription_id"] == subscription_id
        assert repeat_payload["status"] == "stopped"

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


def test_subscription_start_single_stream_uses_single_upsert(
    tmp_path, market_data_api_settings_factory
) -> None:
    stub_service = StubMarketDataService()
    settings = market_data_api_settings_factory({"MARKET_DATA_APP_DEBUG": True})
    client, _ = _create_application(tmp_path, service=stub_service, settings=settings)

    with client:
        response = client.post(
            "/market/subscription/start",
            json={
                "symbol": "NQ",
                "sec_type": "FUT",
                "exchange": "CME",
                "enable_dom": False,
                "enable_ticker": True,
                "enable_bars": False,
                "owner_id": "solo-owner",
            },
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["enable_ticker"] is True
        assert payload["enable_bars"] is False
        assert payload["enable_dom"] is False
        assert payload["ticker_subscribers"][0]["owner_id"] == "solo-owner"
        assert len(stub_service.upsert_invocations) == 1
        call = stub_service.upsert_invocations[0]
        assert call["stream"] == "ticker"
        assert call["metadata"]["source"] == "solo-owner"
        assert call["owner_id"].endswith("::ticker::solo-owner")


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
                "enable_ticker": True,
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
                "enable_ticker": True,
                "enable_bars": True,
                "owner_id": "test-owner",
            },
        )
        assert updated.status_code == 200
        updated_payload = updated.json()
        updated_id = updated_payload["subscription_id"]
        assert updated_id == "ES"
        assert updated_payload["status"] == "created"
        assert updated_payload["enable_bars"] is True
        assert updated_payload["enable_ticker"] is True
        assert updated_payload["bar_subscribers"][0]["owner_id"] == "test-owner"
        assert updated_payload.get("historical_bars") is None

        listing = client.get("/market/subscription")
        assert listing.status_code == 200
        payload = listing.json()
        assert [item["subscription_id"] for item in payload] == [updated_id]
        assert [item["owner_id"] for item in payload[0]["bar_subscribers"]] == ["test-owner"]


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
async def test_upsert_subscription_restarts_streams_on_identical_payload(
    monkeypatch, market_data_service_settings_factory
) -> None:
    settings = market_data_service_settings_factory()
    service = MarketDataService(settings)

    bootstrap_calls: list[str] = []
    start_calls: list[str] = []
    dom_calls: list[str] = []
    ticker_calls: list[str] = []
    bar_calls: list[str] = []

    async def fake_bootstrap(self: MarketDataService, handle: service_module._SubscriptionHandle) -> None:
        bootstrap_calls.append(handle.config.subscription_id)

    async def fake_start(self: service_module._SubscriptionHandle) -> None:
        start_calls.append(self.config.subscription_id)

    async def fake_resolve_contract(self: MarketDataService, config: MarketDataSubscription) -> object:
        return object()

    def fake_dom_start(self: service_module._SubscriptionHandle) -> None:
        dom_calls.append(self.config.subscription_id)

    def fake_ticker_start(self: service_module._SubscriptionHandle) -> None:
        ticker_calls.append(self.config.subscription_id)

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
    monkeypatch.setattr(
        service_module._SubscriptionHandle,
        "ensure_dom_stream_started",
        fake_dom_start,
        raising=False,
    )
    monkeypatch.setattr(
        service_module._SubscriptionHandle,
        "ensure_ticker_stream_started",
        fake_ticker_start,
        raising=False,
    )
    monkeypatch.setattr(
        service_module._SubscriptionHandle,
        "ensure_bar_stream_started",
        fake_bar_start,
        raising=False,
    )

    config = MarketDataSubscription(
        symbol="ES",
        enable_dom=True,
        enable_ticker=True,
        enable_bars=True,
    )

    first = await service.upsert_subscription(config, owner_id="alpha")
    assert first.created_new_stream is True
    assert start_calls == ["ES"]
    assert bootstrap_calls == ["ES"]
    assert dom_calls == []
    assert ticker_calls == []
    assert bar_calls == []

    second = await service.upsert_subscription(config, owner_id="alpha")
    assert second.created_new_stream is False
    assert start_calls == ["ES"]
    assert bootstrap_calls == ["ES"]
    assert dom_calls == ["ES"]
    assert ticker_calls == ["ES"]
    assert bar_calls == ["ES"]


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
