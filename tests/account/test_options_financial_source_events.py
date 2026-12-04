import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.account_evidence import account_key
from src.account.options_service import OptionAccountEvidenceService, owned_lifecycle_activity
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until


def test_flex_report_only_projects_changes_to_owned_contracts():
    expired=N(kind='EXPIRATION',contract_id='owned',revision_ref='expiry',correction_of_revision=None,signed_option_contracts_delta=-1)
    external=N(kind='EXPIRATION',contract_id='external',revision_ref='outside',correction_of_revision=None,signed_option_contracts_delta=-1)
    ownership=N(allocated_lifecycle_refs=[],lots=[N(contract_id='owned',signed_remaining_contracts=1)])
    inventory=N(positions_complete=True,unresolved_positions=[],positions=[])
    assert list(owned_lifecycle_activity([expired,external],inventory,ownership))==[expired]
    inventory.positions=[N(contract=N(contract_id='owned'),signed_contracts=1)]
    assert list(owned_lifecycle_activity([expired,external],inventory,ownership))==[]


@pytest.mark.asyncio
async def test_late_financial_source_refreshes_account_even_without_any_open_guardian_session():
    target=ExecutionTarget(broker='opaque-provider',environment='LIVE',account_id='account',profile_id='profile',expected_generation=1)
    signals=MemoryChangeSignals()
    broker=N(current_target=AsyncMock(return_value=target))
    service=OptionAccountEvidenceService(N(),broker=broker,orders=None)
    async def capture(*args,**kwargs):
        signals.notify('options.account',account_key(target))
        return {}
    service.snapshot=AsyncMock(side_effect=capture)
    task=asyncio.create_task(service.run_source_updates(signals))
    try:
        await until(lambda:service.snapshot.await_count==1)
        for _ in range(20):await asyncio.sleep(0)
        assert service.snapshot.await_count==1
        signals.notify('runner.options.financial',account_key(target))
        await until(lambda:service.snapshot.await_count==2)
        service.snapshot.assert_awaited_with(target,refresh=True)
        signals.notify('runner.options.journal',account_key(target))
        signals.notify('runner.options.financial','another-account')
        await until(lambda:broker.current_target.await_count==3)
        assert service.snapshot.await_count==2
        signals.notify('runner.options.context')
        await until(lambda:service.snapshot.await_count==3)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_broker_lifecycle_subscription_reloads_on_a_scoped_native_change():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='account',profile_id='profile',expected_generation=1)
    key=account_key(target)
    signals=MemoryChangeSignals()
    event=N(revision_ref='expiry-1',contract_id='fixture')
    broker=N(current_target=AsyncMock(return_value=target),guard_target=AsyncMock(),
             option_lifecycle_activity=AsyncMock(side_effect=[([],False),([event],False),([event],False)]))
    service=OptionAccountEvidenceService(N(),broker=broker,orders=None)

    async def capture(keys):
        assert keys == {key} and service._lifecycle_source == (target,[event])
        service._lifecycle_source=None

    service.collect_source=AsyncMock(side_effect=capture)
    task=asyncio.create_task(service.run_lifecycle_updates(signals))
    try:
        await until(lambda:broker.option_lifecycle_activity.await_count==1)
        signals.notify('runner.options.native','other-account')
        signals.notify('runner.options.deadline',key)
        await until(lambda:service.collect_source.await_count==1)
        signals.notify('runner.options.native',key)
        await until(lambda:broker.option_lifecycle_activity.await_count==3)
        assert service.collect_source.await_count==1
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
