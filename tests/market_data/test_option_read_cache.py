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


@pytest.mark.asyncio
async def test_nearly_expired_capability_is_reloaded_without_renewing_its_source_clock():
    scope=OptionScope('options/1.0','a'*64,'profile',1,'account','paper')
    now=datetime.now(timezone.utc)
    old=N(observed_at=utc_string(now-timedelta(seconds=25)),expires_at=utc_string(now+timedelta(seconds=5)))
    fresh=N(observed_at=utc_string(now),expires_at=utc_string(now+timedelta(seconds=30)))
    runner=N(option_capabilities=AsyncMock(side_effect=[old,fresh]))
    service=OptionMarketService(runner)
    assert await service._native_cached('option_capabilities',scope) is old
    assert await service._native_cached('option_capabilities',scope) is fresh
    assert runner.option_capabilities.await_count==2
    assert old.observed_at==utc_string(now-timedelta(seconds=25))


@pytest.mark.asyncio
async def test_qualification_cache_survives_collection_but_keeps_native_binding_clock():
    scope=OptionScope('options/1.0','a'*64,'profile',1,'account','paper')
    at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=26))
    reply=N(results=[N(status='EXACT',binding=N(qualified_at=at))])
    runner=N(qualify_option_contracts=AsyncMock(return_value=reply))
    service=OptionMarketService(runner)
    await service._native_cached('qualify_option_contracts',scope)
    await service._native_cached('qualify_option_contracts',scope)
    assert runner.qualify_option_contracts.await_count==1
    assert reply.results[0].binding.qualified_at==at
    reply.results[0].binding.qualified_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=29))
    await service._native_cached('qualify_option_contracts',scope)
    assert runner.qualify_option_contracts.await_count==2


@pytest.mark.asyncio
async def test_alpaca_static_metadata_survives_slow_account_without_renewing_qualification():
    scope=OptionScope('options/1.0','a'*64,'profile',1,'account','paper')
    at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=120))
    reply=N(results=[N(status='EXACT',binding=N(adapter_id='alpaca_paper',qualified_at=at))])
    runner=N(qualify_option_contracts=AsyncMock(return_value=reply))
    service=OptionMarketService(runner)
    await service._native_cached('qualify_option_contracts',scope)
    await service._native_cached('qualify_option_contracts',scope)
    assert runner.qualify_option_contracts.await_count==1
    assert reply.results[0].binding.qualified_at==at
    reply.results[0].binding.qualified_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=241))
    await service._native_cached('qualify_option_contracts',scope)
    assert runner.qualify_option_contracts.await_count==2


@pytest.mark.asyncio
async def test_retained_qualification_does_not_wait_for_a_native_catalog_write(monkeypatch):
    scope=OptionScope('options/1.0','a'*64,'profile',1,'account','paper')
    from algo_trader_broker_sdk import dataclass_to_payload
    from algo_trader_broker_sdk.options import QualificationRequest,OptionContract,OptionContractKey
    from tests.market_data.test_model_catalog_concurrency import model_query
    contract=model_query(0).legs[0].contract
    scope=QualificationRequest(**dataclass_to_payload(scope),contracts=(OptionContract(contract.contract_id,
        OptionContractKey(**contract.model_dump(exclude={'contract_id'})),None,None,None,'UNKNOWN'),))
    reply=N(results=[N(status='EXACT',binding=N(qualified_at=utc_string(datetime.now(timezone.utc))))])
    runner=N(qualify_option_contracts=AsyncMock(return_value=reply),guard_option_context=AsyncMock())
    service=OptionMarketService(runner)
    await service._native_cached('qualify_option_contracts',scope)
    def contended(*args,**kwargs):
        raise AssertionError('An immutable cache hit must not request the native catalog write lock')
    monkeypatch.setattr('ati_shared_sdk.common.broker.option_catalog_lock.option_catalog_lock',contended)
    assert await service.native_read(scope,'qualify_option_contracts') is reply
    assert runner.qualify_option_contracts.await_count==1
    assert runner.guard_option_context.await_count==2
    reply.results[0].binding.qualified_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=29))
    with pytest.raises(AssertionError,match='immutable cache hit'):
        await service.native_read(scope,'qualify_option_contracts')
