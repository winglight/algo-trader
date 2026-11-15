"""Actual Redis cache/query contracts for ownerless and recovered chart history."""
import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from src.market_data.history_cache import HistoryCacheManager, redis_bar_key, target_key
from src.market_data.query import MarketDataQueryService
from ..test_market_data_history_cache import _FakeRedis, _FakeRedisManager
from .test_reconnect_cold_history import make_owner, drain


def bar():
    return dict(timestamp="2026-11-13T20:50:00+00:00", open=160.0, high=162.0,
                low=159.0, close=161.0, volume=37.0)


@pytest.mark.parametrize("symbol", ["NVDA", "TSLA"])
@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_anonymous_chart_history_is_visible_without_registering_a_strategy(symbol, timeframe):
    async def run():
        redis = _FakeRedis()
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        await manager.store_bars(symbol=symbol, timeframe=timeframe, bars=[bar()])
        assert await manager.read_bars(symbol=symbol, timeframe=timeframe)
        before = json.dumps(redis.hashes, sort_keys=True)
        result = await MarketDataQueryService(manager).availability(symbol, timeframe=timeframe)
        assert result["file_count"] == 1
        assert result["status"] == "ready"
        assert result["start"] == result["end"] == bar()["timestamp"]
        assert json.dumps(redis.hashes, sort_keys=True) == before
        assert not redis.hashes.get("market:history_cache:targets")
    asyncio.run(run())


@pytest.mark.parametrize("old_status,expected", [("empty", "ready"), ("degraded", "unknown")])
def test_actual_bars_override_stale_empty_status_but_preserve_degradation(old_status, expected):
    async def run():
        redis = _FakeRedis()
        key = target_key("NVDA", "bar_5m")
        redis.hashes["market:history_cache:targets"] = {key: json.dumps({
            "symbol": "NVDA", "timeframe": "bar_5m", "owners": {"strategy": {}}})}
        redis.hashes["market:history_cache:status"] = {key: json.dumps({"status": old_status})}
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        await manager.store_bars(symbol="NVDA", timeframe="bar_5m", bars=[bar()])
        result = await MarketDataQueryService(manager).availability("NVDA", timeframe="bar_5m")
        assert result["file_count"] == 1
        assert result["status"] == expected
    asyncio.run(run())


def test_anonymous_availability_reads_only_count_and_endpoints():
    class CountingRedis(_FakeRedis):
        def __init__(self):
            super().__init__()
            self.reads = []
        async def lrange(self, key, start, end):
            self.reads.append((key, start, end))
            return await super().lrange(key, start, end)
    async def run():
        redis = CountingRedis()
        fetcher = AsyncMock(side_effect=AssertionError("availability cannot request broker data"))
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis), fetcher=fetcher)
        await manager.store_bars(symbol="NVDA", timeframe="bar_5m", bars=[bar()])
        redis.reads.clear()
        result = await MarketDataQueryService(manager).availability("NVDA", timeframe="bar_5m")
        assert result["file_count"] == 1
        assert redis.reads == [(redis_bar_key("NVDA", "bar_5m"), 0, 0),
                               (redis_bar_key("NVDA", "bar_5m"), -1, -1)]
        fetcher.assert_not_awaited()
    asyncio.run(run())


def test_missing_history_remains_missing_without_creating_a_target():
    async def run():
        redis = _FakeRedis()
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        result = await MarketDataQueryService(manager).availability("NVDA", timeframe="bar_5m")
        assert result["file_count"] == 0 and result["status"] == "missing"
        assert result["start"] is None and result["end"] is None
        assert result["suggested_start"] is not None
        assert not redis.hashes and not redis.lists
    asyncio.run(run())


@pytest.mark.parametrize("symbol", ["NVDA", "TSLA"])
@pytest.mark.parametrize("timeframe", ["bar_5m", "bar_1d"])
def test_reconnect_fills_actual_shared_cache_and_queries_it(symbol, timeframe):
    async def run():
        owner, handle, client, _, record = make_owner(symbol, timeframe)
        redis = _FakeRedis()
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        owner._history_cache_manager = manager
        query = MarketDataQueryService(manager)
        owner._ensure_bootstrap_task(handle, reason="subscription_start")
        await drain(owner)
        assert (await query.availability(symbol, timeframe=timeframe))["file_count"] == 0
        client.connected = True
        await owner._resubscribe_active_streams()
        await drain(owner)
        rows = await query.fetch_range(symbol, timeframe=timeframe,
                                       start=datetime(2026, 11, 13, tzinfo=UTC),
                                       end=datetime(2026, 11, 14, tzinfo=UTC))
        assert len(rows) == 1
        for key in ("timestamp", "open", "high", "low", "close", "volume"):
            assert rows[0][key] == record[key]
        assert (await query.availability(symbol, timeframe=timeframe))["file_count"] == 1
        assert await owner.get_latest_bar(handle.config.subscription_id) == record
        client.get_historical_data.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("registered,requested", [
    ("5m", "bar_5m"), ("bar_5m", "5m"),
    ("1d", "bar_1d"), ("bar_1d", "1d"),
])
def test_registered_timeframe_alias_preserves_degraded_status(registered, requested):
    async def run():
        redis = _FakeRedis()
        key = target_key("NVDA", registered)
        redis.hashes["market:history_cache:targets"] = {key: json.dumps({
            "symbol": "NVDA", "timeframe": registered, "owners": {"strategy": {}}})}
        redis.hashes["market:history_cache:status"] = {key: json.dumps({"status": "degraded"})}
        manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
        await manager.store_bars(symbol="NVDA", timeframe=registered, bars=[bar()])
        manager.bar_summary = AsyncMock(side_effect=AssertionError("registered status must be retained"))
        result = await MarketDataQueryService(manager).availability("NVDA", timeframe=requested)
        assert result["file_count"] == 1
        assert result["status"] == "unknown"
        manager.bar_summary.assert_not_awaited()
    asyncio.run(run())
