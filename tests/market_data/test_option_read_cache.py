"""Repeated readers reuse observations; expiry and connection changes do not."""

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk.options import OptionScope
from src.market_data.options_service import OptionMarketService
from ati_shared_sdk.common.options.canonical import utc_string


@pytest.mark.asyncio
async def test_capability_reads_coalesce_and_separate_connection_generations():
    scope = OptionScope("options/1.0", "a" * 64, "profile", 1, "account", "paper")
    now = datetime.now(timezone.utc)
    observed = N(observed_at=utc_string(now), expires_at=utc_string(now + timedelta(seconds=30)))
    runner = N(option_capabilities=AsyncMock(return_value=observed))
    service = OptionMarketService(runner)
    replies = await asyncio.gather(*(service._native_cached("option_capabilities", scope) for _ in range(8)))
    assert all(value is observed for value in replies)
    assert runner.option_capabilities.await_count == 1
    await service._native_cached("option_capabilities", replace(scope, expected_generation=2))
    assert runner.option_capabilities.await_count == 2
    observed.expires_at = utc_string(now - timedelta(seconds=1))
    await service._native_cached("option_capabilities", scope)
    assert runner.option_capabilities.await_count == 3


@dataclass(frozen=True)
class SnapshotKey:
    account: str = "account"
    expected_generation: int = 1
    feed: str = "OPRA"
    purpose: str = "ENTRY"
    max_age_ms: int = 3000


@pytest.mark.asyncio
async def test_quotes_retain_source_time_and_stale_quotes_are_never_cached():
    at = utc_string(datetime.now(timezone.utc))
    fresh = N(complete=True, quotes=[N(quote_at=at)], observed_at=at)
    runner = N(option_snapshot=AsyncMock(return_value=fresh))
    service, request = OptionMarketService(runner), SnapshotKey()
    assert await service._native_cached("option_snapshot", request) is fresh
    assert await service._native_cached("option_snapshot", request) is fresh
    assert runner.option_snapshot.await_count == 1
    assert fresh.observed_at == at and fresh.quotes[0].quote_at == at
    fresh.quotes[0].quote_at = utc_string(datetime.now(timezone.utc) - timedelta(seconds=4))
    await service._native_cached("option_snapshot", request)
    await service._native_cached("option_snapshot", request)
    assert runner.option_snapshot.await_count == 3
    await service._native_cached("option_snapshot", replace(request, feed="INDICATIVE"))
    assert runner.option_snapshot.await_count == 4


@pytest.mark.asyncio
async def test_failed_load_does_not_poison_later_read():
    from src.market_data.option_read_cache import OptionReadCache
    cache = OptionReadCache()
    load = AsyncMock(side_effect=[RuntimeError("native unavailable"), "recovered"])
    with pytest.raises(RuntimeError):
        await cache.read("key", load, ttl=1, valid=lambda value: True)
    assert await cache.read("key", load, ttl=1, valid=lambda value: True) == "recovered"
