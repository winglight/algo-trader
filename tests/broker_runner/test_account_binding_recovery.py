import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from algo_trader_broker_sdk import AccountSummaryItem
from src.broker_runner.account_binding_recovery import recover_account_binding
from src.broker_runner.account_service import BrokerAccountProfileService, BrokerAccountManagementError
from tests.broker_runner.test_database_account_profiles import _Repository, _catalog


@pytest.mark.asyncio
async def test_recovery_retries_connection_and_database_failures_without_restarting_adapter():
    rows = [AccountSummaryItem("CURRENT", "NetLiquidation", "100", "USD")]
    adapter = SimpleNamespace(adapter_id="ibkr_paper", start=AsyncMock(),
                              get_account_summary=AsyncMock(side_effect=[ConnectionError(), rows, rows]))
    profile = SimpleNamespace(adapter_type="ibkr_paper", revision=2)
    service = SimpleNamespace(repository=SimpleNamespace(get_profile=AsyncMock(return_value=profile)),
                              ensure_account_binding=AsyncMock(side_effect=[ConnectionError(), "new-account"]))
    ready = False
    delays = []

    async def recovered(observed):
        nonlocal ready
        assert observed == rows
        ready = True

    async def sleep(delay):
        delays.append(delay)

    await recover_account_binding(service, startup=asyncio.create_task(asyncio.sleep(0)),
        active_adapter=lambda: adapter, active_profile=lambda: "paper", binding_available=lambda: ready,
        recovered=recovered, sleep=sleep)
    assert delays == [1.0, 2.0]
    adapter.start.assert_not_awaited()
    service.ensure_account_binding.assert_awaited_with("paper", rows, expected_revision=2)


@pytest.mark.asyncio
async def test_snapshot_from_replaced_adapter_cannot_register_an_account():
    current = None
    old_rows = [AccountSummaryItem("OLD", "NetLiquidation", "100", "USD")]
    new_rows = [AccountSummaryItem("NEW", "NetLiquidation", "100", "USD")]
    new = SimpleNamespace(adapter_id="ibkr_paper", get_account_summary=AsyncMock(return_value=new_rows))

    async def old_read(_):
        nonlocal current
        current = new
        return old_rows

    current = SimpleNamespace(adapter_id="ibkr_paper", get_account_summary=old_read)
    profile = SimpleNamespace(adapter_type="ibkr_paper", revision=2)
    service = SimpleNamespace(repository=SimpleNamespace(get_profile=AsyncMock(return_value=profile)),
                              ensure_account_binding=AsyncMock(return_value="new-account"))
    ready = False

    async def recovered(rows):
        nonlocal ready
        assert rows == new_rows
        ready = True

    await recover_account_binding(service, startup=asyncio.create_task(asyncio.sleep(0)),
        active_adapter=lambda: current, active_profile=lambda: "paper", binding_available=lambda: ready,
        recovered=recovered, sleep=AsyncMock())
    service.ensure_account_binding.assert_awaited_once_with("paper", new_rows, expected_revision=2)


@pytest.mark.asyncio
async def test_profile_credentials_changed_during_native_read_cannot_bind_old_account():
    repository = _Repository(_catalog())
    service = BrokerAccountProfileService(repository)
    await service.create_profile({"profile_id": "paper", "adapter_type": "alpaca_paper",
        "config": {"data_feed": "iex"}, "secrets": {"api_key": "a", "secret": "b"}}, actor="test")
    repository.profiles["paper"] = replace(repository.profiles["paper"], revision=2)
    repository.bind_broker_account = AsyncMock()
    with pytest.raises(BrokerAccountManagementError) as raised:
        await service.ensure_account_binding("paper", [AccountSummaryItem("OLD", "NetLiquidation", "1", "USD")],
                                             expected_revision=1)
    assert raised.value.code == "BROKER_PROFILE_REVISION_CONFLICT"
    repository.bind_broker_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_shutdown_cancels_a_slow_initial_read_without_registering_partial_identity():
    reading = asyncio.Event()
    cancelled = asyncio.Event()

    async def read(_):
        reading.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    adapter = SimpleNamespace(adapter_id="ibkr_paper", get_account_summary=read)
    service = SimpleNamespace(repository=SimpleNamespace(get_profile=AsyncMock(
        return_value=SimpleNamespace(adapter_type="ibkr_paper", revision=2))), ensure_account_binding=AsyncMock())
    task = asyncio.create_task(recover_account_binding(service,
        startup=asyncio.create_task(asyncio.sleep(0)), active_adapter=lambda: adapter,
        active_profile=lambda: "paper", binding_available=lambda: False, recovered=AsyncMock()))
    await asyncio.wait_for(reading.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    service.ensure_account_binding.assert_not_awaited()



@pytest.mark.asyncio
async def test_existing_persisted_binding_is_rechecked_after_external_script_restart():
    rows=[AccountSummaryItem('CURRENT','NetLiquidation','100','USD')]
    adapter=SimpleNamespace(adapter_id='ibkr_paper',get_account_summary=AsyncMock(return_value=rows))
    profile=SimpleNamespace(adapter_type='ibkr_paper',revision=7)
    service=SimpleNamespace(repository=SimpleNamespace(get_profile=AsyncMock(return_value=profile)),
                            ensure_account_binding=AsyncMock(),observe_connected_account=AsyncMock(return_value='current-logical'))
    recovered=AsyncMock()
    await recover_account_binding(service,startup=asyncio.create_task(asyncio.sleep(0)),
        active_adapter=lambda:adapter,active_profile=lambda:'ib',binding_available=lambda:True,recovered=recovered)
    service.observe_connected_account.assert_awaited_once_with('ib',rows,expected_revision=7)
    service.ensure_account_binding.assert_not_awaited()
    recovered.assert_awaited_once_with(rows)
