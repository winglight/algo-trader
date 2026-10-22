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
