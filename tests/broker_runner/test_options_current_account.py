"""Current option reads reuse the main page's already selected broker account."""
from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.broker_runner.test_options_context_mariadb import runtime


@pytest.mark.asyncio
async def test_current_account_does_not_require_an_extra_options_setup_step():
    target=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='acct_'+'1'*64,profile_id='profile-a',expected_generation=1)
    repository=SimpleNamespace(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,_,adapter,_,_,_=runtime(repository,'f'*64)
    assert await context.current_target()==target
    assert await context.current_target()==target
    assert adapter.summary_calls==1
    repository.activate.assert_awaited_once()


@pytest.mark.asyncio
async def test_current_account_refreshes_after_reconnection_without_changing_selection():
    first=ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='acct_'+'1'*64,profile_id='profile-a',expected_generation=1)
    second=first.model_copy(update={'expected_generation':2})
    repository=SimpleNamespace(activate=AsyncMock(side_effect=[first,second]),guard=AsyncMock())
    context,_,adapter,_,_,_=runtime(repository,'f'*64)
    assert await context.current_target()==first
    context.connection_changed()
    assert await context.current_target()==second
    assert await context.current_target()==second
    assert adapter.summary_calls==2
    assert repository.activate.await_count==2


@pytest.mark.asyncio
async def test_ib_current_account_uses_handshake_identity_without_waiting_for_balances():
    target=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='acct_'+'1'*64,
        profile_id='profile-a',expected_generation=1)
    repository=SimpleNamespace(activate=AsyncMock(return_value=target),guard=AsyncMock())
    context,_,adapter,_,_,_=runtime(repository,'f'*64,broker='IBKR')
    adapter.option_account_identities=AsyncMock(return_value=('wrong-first-account',adapter.native))
    adapter.get_account_summary=AsyncMock(side_effect=AssertionError('Balance subscription must not block identity'))
    assert await context.current_target()==target
    assert await context.current_target()==target
    adapter.option_account_identities.assert_awaited_once()
    adapter.get_account_summary.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('broker,environment', [('IBKR','PAPER'),('IBKR','LIVE'),('provider-v3','PAPER'),('provider-v3','LIVE')])
async def test_declared_recovery_download_runs_once_per_connection_then_uses_callbacks(broker,environment):
    from src.broker_runner.options_activity_worker import RunnerOptionActivityWorker
    from src.broker_runner.options_context import RunnerOptionContext
    from algo_trader_broker_sdk.options_backfill import OptionRecoveryPolicy
    first = ExecutionTarget(broker=broker, environment=environment, account_id='test-account',
        profile_id='adapter-profile', expected_generation=1)
    adapter = SimpleNamespace(bind_option_account=lambda _: None, reconcile_options=AsyncMock(),
        manifest=lambda: SimpleNamespace(provider_id=broker,environment=environment),
        option_recovery_policy=lambda: OptionRecoveryPolicy('CALLBACK_RECONCILIATION'))
    context = SimpleNamespace(current_target=AsyncMock(return_value=first),
        scope=RunnerOptionContext.scope, verified_account=AsyncMock(return_value=(adapter, object())),
        guard=AsyncMock(), normalizer=None)
    worker = RunnerOptionActivityWorker(context, None, None, SimpleNamespace(native_request=AsyncMock()))
    await worker.run_once()
    await worker.run_once()
    adapter.reconcile_options.assert_awaited_once()
    second = first.model_copy(update={'expected_generation':2})
    context.current_target.return_value = second
    await worker.run_once()
    assert adapter.reconcile_options.await_count == 2
