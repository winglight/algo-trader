"""BUG-345: concurrent subscription requests must not multiply broker work."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.service import MarketDataService, ContractQualificationServiceUnavailableError


def config(symbol="MNQ"):
    return MarketDataSubscription(symbol=symbol)


def service_with(qualifier):
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(qualify_contract=qualifier)
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper"}
    return service


@pytest.mark.asyncio
async def test_parallel_requests_do_not_queue_duplicate_native_discovery():
    # A serial broker read queue reproduces the duplicate-work amplification.
    # Short budgets keep the test fast; production request budget stays 8 s.
    lock = asyncio.Lock()
    calls = 0

    async def qualify(contract):
        nonlocal calls
        calls += 1
        async with lock:
            await asyncio.sleep(.04)
            return dict(symbol=contract.symbol, secType="FUT", conId=123, localSymbol="MNQZ6")

    service = service_with(qualify)
    requests = [config() for _ in range(6)]
    results = await asyncio.gather(*(
        asyncio.wait_for(service._prepare_adapter_qualified_contract(item), .12)
        for item in requests
    ), return_exceptions=True)
    assert not any(isinstance(result, BaseException) for result in results), results
    assert calls == 1
    assert all(item.contract.conId == 123 for item in requests)
    assert len({id(item.contract) for item in requests}) == len(requests)


@pytest.mark.asyncio
async def test_cancel_one_waiter_keeps_other_waiter_alive():
    started, release = asyncio.Event(), asyncio.Event()
    async def qualify(contract):
        started.set()
        await release.wait()
        return dict(symbol=contract.symbol, conId=123)
    qualifier = AsyncMock(side_effect=qualify)
    service = service_with(qualifier)
    first = asyncio.create_task(service._prepare_adapter_qualified_contract(config()))
    await started.wait()
    second = asyncio.create_task(service._prepare_adapter_qualified_contract(config()))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await second
    assert qualifier.await_count == 1


@pytest.mark.asyncio
async def test_no_completed_cache_and_distinct_clients_and_symbols_are_isolated():
    qualifier = AsyncMock(side_effect=lambda c: dict(symbol=c.symbol, conId=123))
    service = service_with(qualifier)
    await service._prepare_adapter_qualified_contract(config())
    await service._prepare_adapter_qualified_contract(config())
    assert qualifier.await_count == 2  # no stale front-month or reconnect cache
    await asyncio.gather(service._prepare_adapter_qualified_contract(config("MNQ")),
                         service._prepare_adapter_qualified_contract(config("MES")))
    assert qualifier.await_count == 4


@pytest.mark.asyncio
async def test_last_waiter_cancels_underlying_work_and_allows_retry():
    cancelled = asyncio.Event()
    async def qualify(contract):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    service = service_with(qualify)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(service._prepare_adapter_qualified_contract(config()), .02)
    assert cancelled.is_set()
    qualifier = AsyncMock(return_value=dict(symbol="MNQ", conId=456))
    service._ib_client = SimpleNamespace(qualify_contract=qualifier)
    item = config()
    await service._prepare_adapter_qualified_contract(item)
    assert item.contract.conId == 456


@pytest.mark.asyncio
async def test_errors_are_not_cached():
    qualifier = AsyncMock(side_effect=[RuntimeError("broker unavailable"), dict(symbol="MNQ", conId=456)])
    service = service_with(qualifier)
    first = config()
    await service._prepare_adapter_qualified_contract(first)
    assert first.contract is None
    second = config()
    await service._prepare_adapter_qualified_contract(second)
    assert second.contract.conId == 456
    assert qualifier.await_count == 2
    assert not service._contract_qualification_tasks
    assert not service._contract_qualification_waiters


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["client", "epoch"])
async def test_connection_change_never_applies_old_identity(change):
    started, release = asyncio.Event(), asyncio.Event()
    async def qualify(contract):
        started.set()
        await release.wait()
        return dict(symbol="MNQ", conId=123)
    service = service_with(qualify)
    old = config()
    pending = asyncio.create_task(service._prepare_adapter_qualified_contract(old))
    await started.wait()
    if change == "client":
        service._ib_client = SimpleNamespace(qualify_contract=AsyncMock(return_value=dict(symbol="MNQ", conId=456)))
    else:
        service._contract_qualification_epoch += 1
    release.set()
    with pytest.raises(ContractQualificationServiceUnavailableError, match="connection changed"):
        await pending
    assert old.contract is None
    assert not service._contract_qualification_tasks


@pytest.mark.asyncio
async def test_account_and_explicit_contract_hints_do_not_share_work():
    qualifier = AsyncMock(side_effect=lambda c: dict(symbol=c.symbol, conId=123))
    service = service_with(qualifier)
    requests = [config() for _ in range(4)]
    requests[0].metadata = {"account_context": "first"}
    requests[1].metadata = {"account_context": "second"}
    requests[2].local_symbol = "MNQZ6"
    requests[3].local_symbol = "MNQH7"
    await asyncio.gather(*(service._prepare_adapter_qualified_contract(item) for item in requests))
    assert qualifier.await_count == 4


@pytest.mark.asyncio
async def test_connection_change_during_manifest_never_mutates_config_or_cache():
    started, release = asyncio.Event(), asyncio.Event()
    async def manifest():
        started.set()
        await release.wait()
        return {"adapter_id": "old_adapter"}
    service = service_with(AsyncMock(return_value=dict(symbol="MNQ", conId=123)))
    service._broker_manifest_cache = None
    service._ib_client.get_manifest = manifest
    item = config()
    pending = asyncio.create_task(service._prepare_adapter_qualified_contract(item))
    await started.wait()
    service._contract_qualification_epoch += 1
    release.set()
    with pytest.raises(ContractQualificationServiceUnavailableError, match="connection changed"):
        await pending
    assert item.contract is None
    assert service._broker_manifest_cache is None


@pytest.mark.asyncio
async def test_unresponsive_broker_still_has_bounded_503_not_fallback(monkeypatch, caplog):
    from src.market_data import service as module
    async def qualify(contract):
        await asyncio.Event().wait()
    service = service_with(qualify)
    monkeypatch.setattr(module, "_bounded_timeout", lambda *args, **kwargs: .02)
    with pytest.raises(ContractQualificationServiceUnavailableError, match="qualification timed out for MNQ"):
        await service.upsert_subscription(config())
    assert not service._subscriptions
    assert not service._contract_qualification_tasks
    records = [r for r in caplog.records if r.getMessage() == "market.contract.qualification.timeout"]
    assert records[0].stage == "adapter_contract_qualification"
