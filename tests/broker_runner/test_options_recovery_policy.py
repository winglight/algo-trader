"""Recovery depends on adapter protocols; account environment adds no gate."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options_backfill import OptionRecoveryPolicy
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
from src.broker_runner.options_context import RunnerOptionContext
from src.broker_runner.options_recovery import recovery_policy


@pytest.mark.asyncio
@pytest.mark.parametrize('environment',['PAPER','LIVE'])
async def test_custom_provider_activity_pages_run_in_each_environment(environment):
    target=ExecutionTarget(broker='provider-v3',environment=environment,account_id='test',profile_id='test',expected_generation=1)
    policy=OptionRecoveryPolicy('ACTIVITY_PAGES','opaque.pages','opaque.execution','opaque.order','EXECUTED')
    adapter=N(manifest=lambda:N(provider_id=target.broker,environment=environment),
              option_recovery_policy=lambda:policy,bind_option_account=lambda _:None)
    context=N(current_target=AsyncMock(return_value=target),scope=RunnerOptionContext.scope,
              verified_account=AsyncMock(return_value=(adapter,object())),guard=AsyncMock(),normalizer=None)
    backfill=N(collect=AsyncMock(return_value='collected'))
    interpreter=N(replay=AsyncMock(return_value='replayed'))
    worker=RunnerOptionActivityWorker(context,backfill,interpreter,None)
    request=object()
    worker._activity_request=AsyncMock(return_value=request)
    assert await worker.run_once()==dict(backfill='collected',interpretation='replayed')
    backfill.collect.assert_awaited_once_with(request,context)
    interpreter.replay.assert_awaited_once()


@pytest.mark.parametrize('change',[dict(provider_id='other'),dict(environment='LIVE')])
def test_recovery_cannot_change_provider_or_selected_environment(change):
    target=ExecutionTarget(broker='provider-v3',environment='PAPER',account_id='test',profile_id='test',expected_generation=1)
    adapter=N(manifest=lambda:N(**{**dict(provider_id=target.broker,environment=target.environment),**change}),
              option_recovery_policy=lambda:OptionRecoveryPolicy('CALLBACK_RECONCILIATION'))
    with pytest.raises(OptionDomainError):recovery_policy(adapter,target)


@pytest.mark.parametrize('values',[('ACTIVITY_PAGES',),('NONE','opaque'),('CALLBACK_RECONCILIATION',None,'opaque')])
def test_partial_recovery_declaration_is_invalid(values):
    with pytest.raises(BrokerContractError):OptionRecoveryPolicy(*values)
