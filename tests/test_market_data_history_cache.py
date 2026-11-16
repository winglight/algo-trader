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
from ati_shared_sdk.redis_client.serialization import deserialize_message, serialize_message


class _FakePipeline:
    def __init__(self, redis: "_FakeRedis") -> None:
        self.redis = redis
        self.commands: list[tuple[Any, ...]] = []

    def delete(self, key: str) -> "_FakePipeline":
        self.commands.append(("delete", key))
        return self

    def rpush(self, key: str, *values: Any) -> "_FakePipeline":
        self.commands.append(("rpush", key, *values))
        return self

    def lset(self, key: str, index: int, value: Any) -> "_FakePipeline":
        self.commands.append(("lset", key, index, value))
        return self

    def linsert(
        self, key: str, where: str, pivot: Any, value: Any
    ) -> "_FakePipeline":
        self.commands.append(("linsert", key, where, pivot, value))
        return self

    def ltrim(self, key: str, start: int, end: int) -> "_FakePipeline":
        self.commands.append(("ltrim", key, start, end))
        return self

    def expire(self, key: str, seconds: int) -> "_FakePipeline":
        self.commands.append(("expire", key, seconds))
        return self

    async def execute(self) -> None:
        self.redis.executed_operations.append([item[0] for item in self.commands])
        for command in self.commands:
            operation, key, *args = command
            values = self.redis.lists.setdefault(key, [])
            if operation == "delete":
                self.redis.lists.pop(key, None)
            elif operation == "rpush":
                values.extend(args)
            elif operation == "lset":
                values[int(args[0])] = args[1]
            elif operation == "linsert":
                where, pivot, value = args
                pivot_index = values.index(pivot)
                values.insert(pivot_index if where == "BEFORE" else pivot_index + 1, value)
            elif operation == "ltrim":
                start, end = int(args[0]), int(args[1])
                normalized_start = start if start >= 0 else max(0, len(values) + start)
                normalized_end = end if end >= 0 else len(values) + end
                self.redis.lists[key] = values[normalized_start : normalized_end + 1]
            elif operation == "expire":
                self.redis.expirations.append((key, int(args[0])))


class _FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, Any]] = {}
        self.lists: dict[str, list[Any]] = {}
        self.expirations: list[tuple[str, int]] = []
        self.executed_operations: list[list[str]] = []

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

    async def exists(self, key: str) -> bool:
        return key in self.lists

    async def expire(self, key: str, seconds: int) -> None:
        self.expirations.append((key, seconds))

    async def lrange(self, key: str, start: int, end: int) -> list[Any]:
        values = self.lists.get(key, [])
        start = start if start >= 0 else max(0, len(values) + start)
        end = end if end >= 0 else len(values) + end
        return list(values[start : end + 1])

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)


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


def test_history_cache_keeps_registered_runtime_data_without_ttl() -> None:
    manager = HistoryCacheManager(redis_manager=None, ttl_seconds=1)

    assert manager._ttl_for_timeframe("bar_5m") is None
    assert manager._ttl_for_timeframe("bar_1d") is None
    assert manager._ttl_for_timeframe("bar_1w") is None
    assert manager._ttl_for_timeframe("bar_1mo") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("timeframe", ["bar_1m", "bar_1d"])
async def test_bounded_history_read_preserves_clocks_and_skips_excluded_prices(
    monkeypatch, timeframe: str,
) -> None:
    from datetime import UTC, datetime, timedelta
    from src.market_data import history_cache as module

    redis = _FakeRedis()
    key = redis_bar_key("MNQ", timeframe)
    first = datetime(2026, 11, 12, 12, tzinfo=UTC)
    records = [
        {"timestamp": (first + timedelta(minutes=i)).isoformat(),
         "open": 10, "high": 12, "low": 9, "close": 11, "volume": 3}
        for i in range(1000)
    ]
    # Offset and naive clocks, explicit live boundaries, invalid selected OHLC,
    # and unordered source rows retain the existing read contract.
    records[498]["timestamp"] = "2026-11-13T04:18:00+08:00"
    records[499]["timestamp"] = "2026-11-12T20:19:00"
    records[500].update(start="explicit-open", end="explicit-close", is_closed=False)
    records[501]["open"] = "invalid"
    redis.lists[key] = [serialize_message(row) for row in reversed(records)]
    redis.lists[key].extend([b"not-json", serialize_message({"timestamp": "bad"})])
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
    full = await manager.read_bars(symbol="MNQ", timeframe=timeframe)
    start, end = first + timedelta(minutes=498), first + timedelta(minutes=502)
    expected = [row for row in full if start.isoformat() <= row["timestamp"] <= end.isoformat()]

    normalized = []
    native_normalize, native_interval = module._normalise_bar, module._timeframe_interval
    intervals = []

    def normalize(record, *, symbol):
        normalized.append(record["timestamp"])
        return native_normalize(record, symbol=symbol)

    def interval(value):
        intervals.append(value)
        return native_interval(value)

    monkeypatch.setattr(module, "_normalise_bar", normalize)
    monkeypatch.setattr(module, "_timeframe_interval", interval)
    actual = await manager.read_bars(symbol="MNQ", timeframe=timeframe, start=start, end=end)
    assert actual == expected
    assert len(actual) == 4 and len(normalized) == 5
    assert intervals == [timeframe]
    assert actual[2]["is_closed"] is False
    assert actual[2]["start"] == "explicit-open" and actual[2]["end"] == "explicit-close"
    assert ("start" in actual[0]) == (timeframe == "bar_1m")
    # Every read still takes fresh Redis evidence, including corrections.
    corrected = dict(records[500], close=10.5)
    redis.lists[key][499] = serialize_message(corrected)
    actual = await manager.read_bars(symbol="MNQ", timeframe=timeframe, start=start, end=end)
    assert actual[2]["close"] == 10.5


@pytest.mark.asyncio
async def test_history_cache_upserts_individual_bars_without_expiring_runtime_data() -> None:
    redis = _FakeRedis()
    key = redis_bar_key("AAPL", "bar_5m")

    def bar(timestamp: str, close: float) -> dict[str, Any]:
        return {
            "symbol": "AAPL",
            "timestamp": timestamp,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 100,
        }

    redis.lists[key] = [
        serialize_message(bar("2026-08-26T10:00:00+00:00", 10)),
        serialize_message(bar("2026-08-26T10:10:00+00:00", 12)),
    ]
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))

    await manager.store_bars(
        symbol="AAPL",
        timeframe="bar_5m",
        bars=[
            bar("2026-08-26T10:00:00+00:00", 11),
            bar("2026-08-26T10:05:00+00:00", 11.5),
        ],
    )

    cached = [deserialize_message(item) for item in redis.lists[key]]
    assert [item["timestamp"] for item in cached] == [
        "2026-08-26T10:00:00+00:00",
        "2026-08-26T10:05:00+00:00",
        "2026-08-26T10:10:00+00:00",
    ]
    assert cached[0]["close"] == 11
    assert "delete" not in redis.executed_operations[-1]
    assert redis.expirations == []

    await manager.read_bars(symbol="AAPL", timeframe="bar_5m")
    assert redis.expirations == []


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
async def test_history_cache_sync_reuses_existing_dataset_without_warm() -> None:
    redis = _FakeRedis()
    redis.lists[redis_bar_key("NVDA", "bar_5m")] = [
        serialize_message(
            {
                "symbol": "NVDA",
                "timestamp": "2026-09-18T20:35:00+00:00",
                "open": 1,
                "high": 2,
                "low": 1,
                "close": 2,
                "volume": 1,
            }
        )
    ]
    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis),
        fetcher=None,
    )
    calls: list[tuple[str, str]] = []

    async def _warm(symbol: str, timeframe: str) -> None:
        calls.append((symbol, timeframe))

    manager._warm_target = _warm  # type: ignore[method-assign]

    await manager.sync_targets(
        [HistoryCacheTarget(symbol="NVDA", timeframe="bar_5m")],
        owner_id="spec-deployment:15",
    )
    await asyncio.gather(*list(manager._tasks))

    assert calls == []


@pytest.mark.asyncio
async def test_history_cache_sync_does_not_rewarm_existing_target_without_status() -> None:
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

    assert calls == []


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
async def test_history_cache_sync_does_not_retry_degraded_direct_query() -> None:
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

    assert calls == []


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


def test_history_cache_uses_one_key_for_timeframe_aliases() -> None:
    assert redis_bar_key("mnq", "5m") == redis_bar_key("MNQ", "bar_5m")


@pytest.mark.asyncio
async def test_existing_history_target_backfills_expanded_range_asynchronously():
    redis = _FakeRedis()
    key = "NVDA:bar_5m"
    redis.hashes["market:history_cache:targets"] = {
        key: json.dumps({"symbol": "NVDA", "timeframe": "bar_5m", "owners": {}})
    }
    redis.hashes["market:history_cache:status"] = {key: json.dumps({
        "status": "ready", "updated_at": "2026-09-20T00:00:00+00:00",
        "covered_start": "2026-07-21T00:00:00+00:00", "covered_end": "2026-09-20T00:00:00+00:00"
    })}
    release = asyncio.Event()
    calls = []
    async def fetch(*args, **kwargs):
        calls.append(kwargs)
        await release.wait()
        return []
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis), fetcher=fetch)
    target = HistoryCacheTarget(symbol="NVDA", timeframe="bar_5m", metadata={
        "startTime": "2026-07-24T00:00:00+00:00", "endTime": "2026-09-23T00:00:00+00:00"
    })
    try:
        result = await asyncio.wait_for(manager.sync_targets([target], owner_id="spec:15"), timeout=0.2)
        assert result["status"] == "accepted"
        assert (await manager.status())[0]["status"] == "warming"
        await manager.sync_targets([target], owner_id="spec:15")
        release.set()
        await asyncio.gather(*list(manager._tasks))
        assert len(calls) == 1
        await manager.sync_targets([target], owner_id="spec:15")
        assert not manager._tasks
    finally:
        release.set()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_ready_history_status_cannot_claim_missing_bars_are_ready():
    redis = _FakeRedis()
    redis.hashes["market:history_cache:targets"] = {"NVDA:bar_5m": json.dumps({"symbol": "NVDA", "timeframe": "bar_5m"})}
    redis.hashes["market:history_cache:status"] = {"NVDA:bar_5m": json.dumps({"status": "ready", "bars": 500})}
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
    status = (await manager.status())[0]
    assert status["status"] == "empty"
    assert status["bar_count"] == 0


@pytest.mark.asyncio
async def test_cache_change_hints_preserve_idle_and_announce_completed_warm():
    redis = _FakeRedis()
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis))
    class Signals:
        def __init__(self):
            self.hints = []
        def notify(self, topic, subject):
            self.hints.append((topic, subject))
    signals = Signals()
    manager.signals = signals
    bar = {'timestamp': '2026-10-15T12:00:00+00:00', 'open': 1, 'high': 2, 'low': 1, 'close': 2, 'volume': 10}
    await manager.store_bars(symbol='MNQ', timeframe='5m', bars=[bar])
    assert signals.hints == [('market.history', 'MNQ:bar_5m')]
    await manager.store_bars(symbol='MNQ', timeframe='5m', bars=[bar])
    assert len(signals.hints) == 1
    observed = []
    async def warm(symbol, timeframe):
        assert manager._warm_tasks_by_key
    manager._warm_target = warm
    original_notify = signals.notify
    def notify(topic, subject):
        observed.append(dict(manager._warm_tasks_by_key))
        original_notify(topic, subject)
    signals.notify = notify
    manager.ensure_warm('MNQ', 'bar_5m')
    await asyncio.gather(*manager._tasks)
    assert observed == [{}]
    assert len(signals.hints) == 2
    await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity,expected_status", [(1000, "degraded"), (50000, "ready")])
async def test_calendar_history_cannot_report_ready_after_retention_discards_sessions(
    capacity: int, expected_status: str,
) -> None:
    from datetime import datetime, timedelta, timezone

    redis = _FakeRedis()
    start = datetime(2026, 9, 1, 13, 30, tzinfo=timezone.utc)
    bars = [
        {
            "timestamp": (start + timedelta(days=day, minutes=5 * index)).isoformat(),
            "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10,
        }
        for day in range(20)
        for index in range(120)
    ]

    async def fetch(*_args, **_kwargs):
        return bars

    manager = HistoryCacheManager(
        redis_manager=_FakeRedisManager(redis), max_bars=capacity, fetcher=fetch,
    )
    target = HistoryCacheTarget(symbol="MNQ", timeframe="bar_5m", metadata={
        "startTime": start.isoformat(), "endTime": bars[-1]["timestamp"],
        "historyRequirement": {
            "barWarmup": 14,
            "calendarWindows": [{
                "type": "session_time", "sessions": 14,
                "sessionTimezone": "America/New_York", "bucketMinutes": 5,
                "includeCurrent": False, "minimumComparableSessions": 14,
            }],
        },
    })
    await manager.sync_targets([target], owner_id="spec-deployment:44")
    await asyncio.gather(*list(manager._tasks))
    status = (await manager.status())[0]
    assert status["status"] == expected_status
    assert status["bar_count"] == min(capacity, len(bars))
    if capacity == 1000:
        assert "history_cache_capacity_insufficient" in status["reason"]
        assert status["covered_start"] == bars[-1000]["timestamp"]
    else:
        assert status["reason"] is None


@pytest.mark.asyncio
async def test_history_cache_status_never_transfers_full_history() -> None:
    redis = _FakeRedis()
    calls = []
    original = redis.lrange

    async def bounded_range(key, start, end):
        assert (start, end) in {(0, 0), (-1, -1)}
        calls.append((start, end))
        return await original(key, start, end)

    redis.lrange = bounded_range
    manager = HistoryCacheManager(redis_manager=_FakeRedisManager(redis), provider=_FakeProvider(), fetcher=None)
    assert await manager._bar_time_bounds(redis, key=redis_bar_key("MNQ", "1m"), symbol="MNQ") == (None, None)
    assert calls == [(0, 0), (-1, -1)]


@pytest.mark.asyncio
async def test_legacy_ib_cache_bars_keep_open_timestamps_while_live_boundaries_are_preserved():
    redis=_FakeRedis()
    manager=HistoryCacheManager(redis_manager=_FakeRedisManager(redis),fetcher=None)
    raw={"timestamp":"2026-10-20T13:30:00+00:00","open":10,"high":11,"low":9,"close":10,"volume":100}
    live={**raw,"timestamp":"2026-10-20T13:40:00+00:00","start":"2026-10-20T13:35:00+00:00","end":"2026-10-20T13:40:00+00:00","is_closed":True}
    redis.lists[redis_bar_key("ABC","bar_5m")]=[serialize_message(raw),serialize_message(live)]
    rows=await manager.read_bars(symbol="ABC",timeframe="bar_5m")
    assert rows[0]["start"]=="2026-10-20T13:30:00+00:00"
    assert rows[0]["end"]=="2026-10-20T13:35:00+00:00"
    assert rows[1]["start"]==live["start"] and rows[1]["end"]==live["end"]
    # Read-time normalization never rewrites existing cache payloads.
    assert "start" not in deserialize_message(redis.lists[redis_bar_key("ABC","bar_5m")][0])
