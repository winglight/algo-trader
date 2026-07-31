from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.market_data.history_cache import (
    HistoryCacheManager,
    HistoryCacheTarget,
    _normalise_bar,
    redis_bar_key,
)
from ati_shared_sdk.redis_client.serialization import serialize_message


class _FakePipeline:
    def delete(self, key: str) -> "_FakePipeline":
        return self

    def rpush(self, key: str, *values: Any) -> "_FakePipeline":
        return self

    def ltrim(self, key: str, start: int, end: int) -> "_FakePipeline":
        return self

    def expire(self, key: str, seconds: int) -> "_FakePipeline":
        return self

    async def execute(self) -> None:
        return None


class _FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, Any]] = {}
        self.lists: dict[str, list[Any]] = {}

    async def hgetall(self, key: str) -> dict[str, Any]:
        return dict(self.hashes.get(key, {}))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: Any | None = None,
        mapping: dict[str, Any] | None = None,
    ) -> None:
        bucket = self.hashes.setdefault(key, {})
        if mapping is not None:
            bucket.update(mapping)
        elif field is not None:
            bucket[field] = value

    async def hkeys(self, key: str) -> list[str]:
        return list(self.hashes.get(key, {}))

    async def hdel(self, key: str, *fields: str) -> None:
        bucket = self.hashes.setdefault(key, {})
        for field in fields:
            bucket.pop(field, None)

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.hashes.get(key, {})

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def lrange(self, key: str, start: int, end: int) -> list[Any]:
        return list(self.lists.get(key, []))

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline()


class _FakeRedisManager:
    def __init__(self, client: _FakeRedis) -> None:
        self.client = client

    async def get_client(self) -> _FakeRedis:
        return self.client


class _FakeProvider:
    async def fetch_bars(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []


def test_history_cache_normalise_preserves_bar_close_metadata() -> None:
    normalised = _normalise_bar(
        {
            "symbol": "MNQ",
            "timestamp": "2026-05-19T01:10:00+00:00",
            "time": "2026-05-19T01:10:00+00:00",
            "open": 1,
            "high": 2,
            "low": 1,
            "close": 2,
            "volume": 3,
            "timeframe": "bar_5m",
            "interval": "5m",
            "start": "2026-05-19T01:05:00+00:00",
            "end": "2026-05-19T01:10:00+00:00",
            "is_closed": False,
        },
        symbol="MNQ",
    )

    assert normalised is not None
    assert normalised["is_closed"] is False
    assert normalised["end"] == "2026-05-19T01:10:00+00:00"


def test_history_cache_ttl_is_bounded_by_strategy_window_policy() -> None:
    manager = HistoryCacheManager(redis_manager=None, ttl_seconds=1)

    assert manager._ttl_for_timeframe("bar_5m") == 30 * 24 * 60 * 60
    assert manager._ttl_for_timeframe("bar_1d") == 30 * 24 * 60 * 60
    assert manager._ttl_for_timeframe("bar_1w") == 30 * 24 * 60 * 60
    assert manager._ttl_for_timeframe("bar_1mo") == 30 * 24 * 60 * 60


@pytest.mark.asyncio
async def test_history_cache_sync_warms_new_target_only_once() -> None:
    redis = _FakeRedis()
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        provider=_FakeProvider(),
        fetcher=None,
    )
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))
        redis.hashes.setdefault("market:history_cache:status", {})[
            f"{symbol}:{timeframe}"
        ] = "{}"

    manager._warm_target = _warm  # type: ignore[method-assign]

    target = HistoryCacheTarget(symbol="MNQ", timeframe="bar_5m", owner_id="spec:1")
    await manager.sync_targets([target], owner_id="spec:1")
    await asyncio.gather(*list(manager._tasks))
    await manager.sync_targets([target], owner_id="spec:1")
    await asyncio.gather(*list(manager._tasks))

    assert calls == [("MNQ", "bar_5m")]


@pytest.mark.asyncio
async def test_history_cache_sync_warms_existing_target_without_status_once() -> None:
    redis = _FakeRedis()
    redis.hashes["market:history_cache:targets"] = {
        "MNQ:bar_5m": json.dumps({"symbol": "MNQ", "timeframe": "bar_5m", "owners": {}})
    }
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        provider=_FakeProvider(),
        fetcher=None,
    )
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))
        redis.hashes.setdefault("market:history_cache:status", {})[
            f"{symbol}:{timeframe}"
        ] = "{}"

    manager._warm_target = _warm  # type: ignore[method-assign]

    target = HistoryCacheTarget(symbol="MNQ", timeframe="bar_5m", owner_id="spec:1")
    await manager.sync_targets([target], owner_id="spec:1")
    await asyncio.gather(*list(manager._tasks))
    await manager.sync_targets([target], owner_id="spec:1")
    await asyncio.gather(*list(manager._tasks))

    assert calls == [("MNQ", "bar_5m")]


@pytest.mark.asyncio
async def test_history_cache_sync_queries_direct_bars_and_records_ready_status() -> None:
    redis = _FakeRedis()
    calls: list[tuple[str, str]] = []

    async def _fetcher(
        symbol: str,
        *,
        timeframe: str,
        start: Any,
        end: Any,
    ) -> list[dict[str, Any]]:
        calls.append((symbol, timeframe))
        return [
            {
                "symbol": symbol,
                "timestamp": "2026-07-30T00:00:00+00:00",
                "open": 28000,
                "high": 28100,
                "low": 27900,
                "close": 28050,
                "volume": 100,
            }
        ]

    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        fetcher=_fetcher,
    )

    await manager.sync_targets(
        [HistoryCacheTarget(symbol="MNQ", timeframe="bar_1d")],
        owner_id="spec-deployment:2",
    )
    await asyncio.gather(*list(manager._tasks))

    assert calls == [("MNQ", "bar_1d")]
    status = json.loads(
        redis.hashes["market:history_cache:status"]["MNQ:bar_1d"]
    )
    assert status["status"] == "ready"
    assert status["source"] == "broker"
    assert status["bars"] == 1


@pytest.mark.asyncio
async def test_history_cache_sync_can_skip_warm_probe() -> None:
    redis = _FakeRedis()
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        provider=_FakeProvider(),
        fetcher=None,
    )
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))

    manager._warm_target = _warm  # type: ignore[method-assign]

    target = HistoryCacheTarget(symbol="MNQ", timeframe="bar_5m", owner_id="spec:1")
    result = await manager.sync_targets([target], owner_id="spec:1", wait_for_warm=False)

    assert result == {"status": "accepted", "targets": 1}
    assert calls == []
    assert manager._tasks == set()
    assert redis_bar_key("MNQ", "bar_5m") not in redis.lists


@pytest.mark.asyncio
async def test_history_cache_sync_retries_degraded_direct_query() -> None:
    redis = _FakeRedis()
    redis.hashes["market:history_cache:targets"] = {
        "MNQ:bar_1d": json.dumps(
            {"symbol": "MNQ", "timeframe": "bar_1d", "owners": {}}
        )
    }
    redis.hashes["market:history_cache:status"] = {
        "MNQ:bar_1d": json.dumps(
            {"status": "degraded", "reason": "temporary broker timeout"}
        )
    }
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        fetcher=None,
    )
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))

    manager._warm_target = _warm  # type: ignore[method-assign]

    await manager.sync_targets(
        [HistoryCacheTarget(symbol="MNQ", timeframe="bar_1d")],
        owner_id="spec-deployment:2",
    )
    await asyncio.gather(*list(manager._tasks))

    assert calls == [("MNQ", "bar_1d")]


@pytest.mark.asyncio
async def test_overlapping_range_targets_share_active_warm_task() -> None:
    redis = _FakeRedis()
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis), fetcher=None)
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))
        started.set()
        await release.wait()

    manager._warm_target = _warm  # type: ignore[method-assign]
    first = HistoryCacheTarget(
        symbol="MNQ",
        timeframe="bar_5m",
        metadata={
            "startTime": "2026-01-01T00:00:00+00:00",
            "endTime": "2026-01-10T00:00:00+00:00",
        },
    )
    second = HistoryCacheTarget(
        symbol="MNQ",
        timeframe="bar_5m",
        metadata={
            "startTime": "2026-01-05T00:00:00+00:00",
            "endTime": "2026-01-20T00:00:00+00:00",
        },
    )

    await manager.sync_targets([first], owner_id="run:1")
    await started.wait()
    await manager.sync_targets([second], owner_id="run:2")
    release.set()
    await asyncio.gather(*list(manager._tasks))

    assert calls == [("MNQ", "bar_5m")]
    start, end = await manager._desired_range(
        redis, symbol="MNQ", timeframe="bar_5m"
    )
    assert start is not None and start.isoformat() == "2026-01-01T00:00:00+00:00"
    assert end is not None and end.isoformat() == "2026-01-20T00:00:00+00:00"


@pytest.mark.asyncio
async def test_history_cache_status_exposes_actual_bar_time_bounds() -> None:
    redis = _FakeRedis()
    redis.hashes["market:history_cache:targets"] = {
        "MNQ:bar_1h": json.dumps(
            {"symbol": "MNQ", "timeframe": "bar_1h", "owners": {}}
        )
    }
    redis.lists[redis_bar_key("MNQ", "bar_1h")] = [
        serialize_message(
            {
                "symbol": "MNQ",
                "timestamp": "2026-06-30T08:00:00+00:00",
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 2,
                "volume": 1,
            }
        ),
        serialize_message(
            {
                "symbol": "MNQ",
                "timestamp": "2026-06-30T09:00:00+00:00",
                "open": 2,
                "high": 3,
                "low": 2,
                "close": 3,
                "volume": 1,
            }
        ),
    ]
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        provider=_FakeProvider(),
        fetcher=None,
    )

    status = await manager.status()

    assert status[0]["bar_count"] == 2
    assert status[0]["first_bar_at"] == "2026-06-30T08:00:00+00:00"
    assert status[0]["last_bar_at"] == "2026-06-30T09:00:00+00:00"
