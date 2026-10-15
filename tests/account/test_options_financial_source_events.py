import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.account_evidence import account_key
from src.account.options_service import OptionAccountEvidenceService
from tests.options_change_fixture import MemoryChangeSignals
from tests.orders.test_options_journal_push import until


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
