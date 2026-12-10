"""Wait before collecting short-lived evidence, across recovery generations."""
import asyncio
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_protection import OptionProtectionRepository


def details(account='synthetic', generation=1):
    return N(session=N(protection_session_id=f'synthetic-{account}-{generation}',execution_target=ExecutionTarget(account_id=account, broker='IBKR',
        environment='PAPER', profile_id='paper', expected_generation=generation)))


@pytest.mark.asyncio
@pytest.mark.parametrize('own_scope', [True, False])
async def test_register_confirmed_open_from_its_retained_order_when_the_live_journal_is_unavailable(own_scope):
    target = details().session.execution_target
    scope = N(protection_session_id='protection', context=target)
    original = N(order_group_id='order_open', guardian_epoch=1)
    filled = N(order_group_id='order_open', guardian_epoch=1, model_copy=lambda *, update: original)
    opening = N(order_id='order', scope=lambda: scope, command=lambda epoch: N(order_group=original))
    retained = N(query=scope if own_scope else N(), groups=[N(order_group=filled)], ownership=N(complete=False))
    lease, session = object(), object()
    orders = N(research_snapshot=AsyncMock(return_value=N(protection=retained)),
        protection_snapshot=AsyncMock(side_effect=TimeoutError), claim_writer=AsyncMock(return_value=lease))
    repository = N(get=AsyncMock(side_effect=OptionDomainError('PROTECTION_NOT_FOUND', 'missing', status=404)),
        track_confirmed_open=AsyncMock(return_value=session))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')

    if own_scope:
        assert await guardian.track_confirmed_open(opening) is session
        repository.track_confirmed_open.assert_awaited_once_with(opening, retained, lease)
    else:
        with pytest.raises(OptionDomainError, match='PROTECTION_SCOPE_CONFLICT'):
            await guardian.track_confirmed_open(opening)
        orders.claim_writer.assert_not_awaited()
        repository.track_confirmed_open.assert_not_awaited()
    orders.research_snapshot.assert_awaited_once_with(scope)
    orders.protection_snapshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
async def test_initial_trail_stop_is_retained_before_first_fill(enabled):
    from ati_shared_sdk.common.options.confirmed_open import ConfirmedOptionOpen
    from tests.orders.test_options_groups_mariadb import inputs

    target = details().session.execution_target
    spec, _ = inputs(target)
    raw = spec.model_dump(mode='json')
    raw['entry_policy'].update(mode='MANUAL_START',trigger='IMMEDIATE_WHEN_ELIGIBLE',schedule=None)
    raw['confirmation']['manual_override_reason'] = 'USER_FIXED_PER_LEG_LIMIT_PRICES'
    opening = ConfirmedOptionOpen(order_id='opening-trail',spec=raw,trail_stop_enabled=enabled)
    # The optional setting cannot change the accepted order or native identity.
    original = ConfirmedOptionOpen(order_id=opening.order_id,spec=opening.spec)
    assert opening.command(1) == original.command(1)
    assert ('trail_stop_enabled' in opening.model_dump(mode='json')) is enabled
    scope = opening.scope()
    now = datetime.now(timezone.utc)
    lease = N(execution_target=target,protection_session_id=scope.protection_session_id,
        guardian_instance_id='guardian',guardian_epoch=1,expires_at=utc_string(now+timedelta(seconds=30)))

    @asynccontextmanager
    async def sessions():
        yield N(execute=AsyncMock(),after_commit=lambda _: None)

    repository = OptionProtectionRepository(N(sessions=sessions,_lock=AsyncMock()))
    repository._read = AsyncMock(side_effect=OptionDomainError('PROTECTION_NOT_FOUND','missing',status=404))
    repository._now = AsyncMock(return_value=now)
    async def save(_session, value, *_args, **_kwargs):
        return value
    repository._save = AsyncMock(side_effect=save)
    result = await repository.track_confirmed_open(opening,N(query=scope,checkpoint='a'*64),lease)
    assert result.trail_activation_pending is enabled
    assert result.session.actual_legs == []
    assert result.trail_mode is None


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds_remaining', [6, 14])
async def test_close_renews_only_a_short_writer_lease_without_transferring_ownership(seconds_remaining):
    receipt = object()
    guardian = OptionGuardian(N(record_lease=AsyncMock()),
        orders=N(renew_writer=AsyncMock(return_value=receipt)), instance_id='guardian')
    state = details().session
    state.guardian_owner, state.guardian_epoch = 'guardian', 3
    state.lease_expires_at = utc_string(datetime.now(timezone.utc) + timedelta(seconds=seconds_remaining))
    await guardian._renew_exit_writer(state)
    if seconds_remaining == 6:
        request = guardian.orders.renew_writer.await_args.args[1]
        assert request.context == state.execution_target and request.guardian_epoch == 3
        guardian.repository.record_lease.assert_awaited_once_with(receipt)
    else:
        guardian.orders.renew_writer.assert_not_awaited()
        guardian.repository.record_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_account_recovery_generations_wait_before_new_exit_source_capture():
    guardian = OptionGuardian(N())
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def close(value):
        calls.append(value)
        started.set()
        await release.wait()
        return value
    guardian._close_current = AsyncMock(side_effect=close)
    guardian._replace_close_current = AsyncMock(side_effect=close)
    first, other = details(generation=1), details(generation=2)
    task = asyncio.create_task(guardian.close(first))
    await started.wait()
    waiting = asyncio.create_task(guardian.replace_close(other))
    try:
        await asyncio.sleep(.01)
        assert calls == [first]
        release.set()
        assert await task is first and await waiting is other
        assert calls == [first, other]
    finally:
        release.set()
        await asyncio.gather(task, waiting, return_exceptions=True)


@pytest.mark.asyncio
async def test_different_accounts_remain_independent_and_cancellation_releases_slot():
    guardian = OptionGuardian(N())
    started = {name:asyncio.Event() for name in ('first','other')}
    async def close(value):
        started[value.session.execution_target.account_id].set()
        await asyncio.gather(*(event.wait() for event in started.values()))
        await asyncio.Event().wait()
    guardian._close_current = AsyncMock(side_effect=close)
    tasks = [asyncio.create_task(guardian.close(details(name))) for name in started]
    try:
        async with asyncio.timeout(1):
            await asyncio.gather(*(event.wait() for event in started.values()))
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        guardian._close_current = AsyncMock(return_value='fresh-source-retry')
        assert await guardian.close(details('first')) == 'fresh-source-retry'
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_other_round_cannot_rewrite_observations_during_current_exit_handoff():
    guardian = OptionGuardian(N())
    started, release = asyncio.Event(), asyncio.Event()
    captured = []
    first, other = details(generation=1), details(generation=2)
    for value in (first, other):
        value.active_close_intent_id = 'synthetic-close'
        value.session.actual_legs = [N(signed_contracts=1)]
    async def observe_and_send(value, **kwargs):
        captured.append(value)
        started.set()
        await release.wait()
    guardian._advance_current = AsyncMock(side_effect=observe_and_send)
    refreshed = {v.session.protection_session_id:v for v in (first,other)}
    renewed = N(session=other.session,active_close_intent_id=other.active_close_intent_id)
    refreshed[other.session.protection_session_id] = renewed
    guardian.repository.get = AsyncMock(side_effect=lambda identity,target:refreshed[identity])
    task = asyncio.create_task(guardian.advance(first))
    await started.wait()
    waiting = asyncio.create_task(guardian.advance(other))
    try:
        await asyncio.sleep(.01)
        assert captured == [first]
        release.set()
        await asyncio.gather(task, waiting)
        assert captured == [first, renewed]
    finally:
        release.set()
        await asyncio.gather(task, waiting, return_exceptions=True)
