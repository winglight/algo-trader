import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fakeredis.aioredis import FakeRedis
from src.market_data.history_cache import HistoryCacheManager, redis_bar_key
from src.market_data.history_repair import schedule_history_repair
from src.strategy_spec_service.volume_profile_inputs import inspect_inputs
from tests.strategy_spec_service.test_volume_profile_inputs import fixture


@pytest.mark.asyncio
async def test_missing_and_mismatched_buckets_are_replaced_only_with_original_broker_rows():
    wf, inputs, bar = fixture()
    client = FakeRedis()
    manager = HistoryCacheManager(
        redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=client))
    )
    manager.signals = SimpleNamespace(notify=lambda *args: None)
    inputs["lower"].pop()
    inputs["anchor"][0]["volume"] = 499
    await manager.store_bars(symbol="MNQ", timeframe="1m", bars=inputs["lower"])
    await manager.store_bars(symbol="MNQ", timeframe="5m", bars=inputs["anchor"])
    wf, original, _ = fixture()
    manager._fetcher = AsyncMock(
        side_effect=lambda symbol, **kw: original[
            "lower" if kw["timeframe"] == "bar_1m" else "anchor"
        ]
    )
    start = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    kwargs = dict(symbol="MNQ", timeframes=["1m", "5m"], start=start, end=end)
    response = await schedule_history_repair(manager, **kwargs)
    assert response["status"] == "queued"
    await asyncio.gather(*manager._tasks)
    ready = {
        "anchor": await manager.read_bars(symbol="MNQ", timeframe="5m"),
        "lower": await manager.read_bars(symbol="MNQ", timeframe="1m"),
    }
    assert inspect_inputs(wf, ready) is None
    assert ready["lower"] == original["lower"]
    assert ready["anchor"] == original["anchor"]
    assert all(
        c.kwargs["require_complete"] and not c.kwargs["use_rth"]
        for c in manager._fetcher.await_args_list
    )
    assert (await schedule_history_repair(manager, **kwargs))["status"] == "cooldown"
    # A newly constructed service must respect the persisted budget as well.
    other = HistoryCacheManager(redis_manager=manager._redis_manager, fetcher=manager._fetcher)
    assert (await schedule_history_repair(other, **kwargs))["status"] == "cooldown"
    receipts = await client.keys("market:history_cache:repair:receipt:*")
    assert json.loads(await client.get(receipts[0]))["status"] == "committed"
    await client.aclose()


@pytest.mark.asyncio
async def test_partial_provider_failure_cannot_commit_half_a_repair():
    client = FakeRedis()
    manager = HistoryCacheManager(
        redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=client))
    )
    wf, original, _ = fixture()
    manager._fetcher = AsyncMock(
        side_effect=[original["lower"], RuntimeError("provider unavailable")]
    )
    start = datetime(2026, 11, 12, 15, tzinfo=timezone.utc)
    await schedule_history_repair(
        manager,
        symbol="MNQ",
        timeframes=["1m", "5m"],
        start=start,
        end=start + timedelta(minutes=5),
    )
    await asyncio.gather(*manager._tasks)
    assert await client.llen(redis_bar_key("MNQ", "1m")) == 0
    assert await client.llen(redis_bar_key("MNQ", "5m")) == 0
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("end_offset,span", [(1, 5), (-1, 61)])
async def test_repair_rejects_open_or_unbounded_ranges(end_offset, span):
    manager = HistoryCacheManager(redis_manager=None)
    end = datetime.now(timezone.utc) + timedelta(minutes=end_offset)
    with pytest.raises(ValueError):
        await schedule_history_repair(
            manager,
            symbol="MNQ",
            timeframes=["1m", "5m"],
            start=end - timedelta(minutes=span),
            end=end,
        )
