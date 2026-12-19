from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.connection_recovery import OptionConnectionRecovery
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.broker_runner.test_options_context_mariadb import runtime


@pytest.mark.asyncio
async def test_recovery_reads_old_scope_without_rolling_back_current_and_reconnect_fences_it():
    old = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='existing', profile_id='profile-a', expected_generation=1)
    current = old.model_copy(update={'expected_generation': 2})
    newer = old.model_copy(update={'expected_generation': 3})
    repo = N(activate=AsyncMock(side_effect=[current, newer]), guard=AsyncMock(), historical_context=AsyncMock())
    actor, _, adapter, _, _, _ = runtime(repo, 'f'*64)
    adapter.register_option_recovery = lambda original, current: None
    assert await actor.current_target() == current
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await actor.guard(actor.scope(old))
    receipt = await actor.recover(OptionConnectionRecovery(original=old, current=current))
    assert receipt.reduce_only and receipt.current == current and receipt.original == old
    assert (await actor.guard(actor.scope(old)))[0] is adapter
    assert await actor.current_target() == current
    assert await actor.recovery_context(actor.scope(old)) == receipt
    assert repo.guard.await_args.args[0] == current
    # OPEN fails before reaching an adapter or an authorization callback.
    with pytest.raises(OptionDomainError, match='RECOVERY_REDUCE_ONLY'):
        await actor.guarded_option_order(actor.scope(old), N(legs=[N(position_effect='OPEN')]),
            authorize=AsyncMock(), check_authority=lambda: None)
    # CLOSE reaches the existing adapter guard, rather than a context failure.
    with pytest.raises(OptionDomainError, match='BROKER_SUBMISSION_GUARD_UNAVAILABLE'):
        await actor.guarded_option_order(actor.scope(old), N(legs=[N(position_effect='CLOSE')]),
            authorize=AsyncMock(), check_authority=lambda: None)
    actor.connection_changed()
    assert await actor.current_target() == newer
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await actor.guard(actor.scope(old))


@pytest.mark.parametrize('change', [dict(account_id='foreign'), dict(profile_id='foreign'),
    dict(environment='LIVE'), dict(broker='IBKR'), dict(expected_generation=1)])
def test_recovery_rejects_foreign_or_noncurrent_account(change):
    old = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='existing', profile_id='profile-a', expected_generation=1)
    with pytest.raises(ValueError, match='RECOVERY_CONTEXT_INVALID'):
        OptionConnectionRecovery(original=old, current=old.model_copy(update={'expected_generation':2, **change}))


@pytest.mark.asyncio
@pytest.mark.parametrize('same_scope',[False,True])
async def test_ib_paper_historical_guard_recovers_only_exact_registered_current_scope(same_scope):
    old=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='existing',profile_id='profile-a',expected_generation=1)
    current=old.model_copy(update={'expected_generation':2})
    repo=N(guard=AsyncMock())
    actor=N(_bound=(N(connection_id='f'*64,connection_nonce='nonce'),current,'native'),_recoveries={},
        _nonce='nonce',_bound_adapter=object(),repository=repo)
    from src.broker_runner.options_context import RunnerOptionContext
    actor.scope=RunnerOptionContext.scope
    actor._guard_bound=RunnerOptionContext._guard_bound.__get__(actor)
    adapter=actor._bound_adapter
    actor.active_adapter=lambda:adapter
    actor._current=AsyncMock(return_value=(adapter,))
    actor._matches=lambda proof,current:True
    async def recover(request):
        assert request.original==old and request.current==current
        actor._recoveries[actor.scope(old)]=N(current=current,connection_id='f'*64)
    actor.recover=AsyncMock(side_effect=recover)
    scope=actor.scope(old if same_scope else old.model_copy(update={'account_id':'foreign'}))
    if same_scope:
        assert (await RunnerOptionContext.guard(actor,scope))[0] is adapter
        actor.recover.assert_awaited_once()
    else:
        with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
            await RunnerOptionContext.guard(actor,scope)
        actor.recover.assert_not_awaited()


@pytest.mark.asyncio
async def test_ib_native_recovery_requires_retained_history_and_never_reopens_old_scope():
    old=ExecutionTarget(broker='IBKR',environment='PAPER',account_id='existing',profile_id='profile-a',expected_generation=1)
    current=old.model_copy(update={'expected_generation':2})
    repo=N(activate=AsyncMock(return_value=current),guard=AsyncMock(),historical_context=AsyncMock())
    actor,_,adapter,_,_,_=runtime(repo,'f'*64,broker='IBKR')
    adapter.register_option_recovery=AsyncMock()  # Registration is synchronous, replaced below.
    from unittest.mock import Mock
    adapter.register_option_recovery=Mock()
    assert await actor.current_target()==current
    assert (await actor.guard(actor.scope(old)))[0] is adapter
    repo.historical_context.assert_awaited_once_with(old,current)
    adapter.register_option_recovery.assert_called_once()
    with pytest.raises(OptionDomainError,match='RECOVERY_REDUCE_ONLY'):
        await actor.guarded_option_order(actor.scope(old),N(legs=[N(position_effect='OPEN')]),
            authorize=AsyncMock(),check_authority=lambda:None)
@pytest.mark.asyncio
async def test_execution_resolves_the_current_transport_without_rejecting_the_old_generation():
    from src.broker_runner.options_context import RunnerOptionContext

    original = ExecutionTarget(broker='IBKR', environment='PAPER', account_id='account',
                               profile_id='profile', expected_generation=15)
    current = original.model_copy(update={'expected_generation': 18})
    runtime = N(current_target=AsyncMock(return_value=current), scope=RunnerOptionContext.scope)
    scope = await RunnerOptionContext.execution_scope(runtime, original)
    assert scope.expected_generation == 18
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        await RunnerOptionContext.execution_scope(runtime, original.model_copy(update={'profile_id': 'other'}))
