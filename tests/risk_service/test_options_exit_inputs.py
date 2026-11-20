import asyncio
from types import SimpleNamespace as N
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.risk_service.options_guardian import OptionGuardian
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget


@pytest.fixture
def exit_scope():
    target = ExecutionTarget(account_id='paper', broker='IBKR', environment='PAPER', profile_id='paper',
        expected_generation=1)
    now = datetime.now(timezone.utc)
    return N(session=N(execution_target=target, protection_session_id='session', round_id='round',
        plan_hash='0'*64, guardian_owner='guardian', guardian_epoch=2,
        lease_expires_at=utc_string(now+timedelta(seconds=30))),
        spec=N(basket_id='basket', legs=[], bindings=[], entry_policy=N(max_leg_skew_ms=1000, max_quote_age_ms=3000)),
        selected_leg_ids=None, managed_leg_exits=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'market', 'orders'])
async def test_exit_reads_quote_and_round_concurrently_without_account(exit_scope, failure):
    started = {name: asyncio.Event() for name in ('market', 'orders')}
    now = datetime.now(timezone.utc)
    orders = N(ownership=N(as_of=utc_string(now), quality_reasons=['ORDER_EVENTS_UNRESOLVED']))
    quote = N(executable=True, expires_at=utc_string(now+timedelta(seconds=3)))

    async def read(name, result):
        started[name].set()
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started.values())), timeout=1)
        if name == failure:
            raise OptionDomainError('SOURCE_UNAVAILABLE', name)
        return result

    async def read_orders(_):
        return await read('orders', orders)

    async def read_market(_):
        return await read('market', quote)

    account = N(snapshot=AsyncMock(side_effect=AssertionError('Whole account access')))
    guardian = OptionGuardian(N(), orders=N(protection_snapshot=read_orders),
        market=N(snapshot=read_market), account=account, instance_id='guardian')
    with patch('src.risk_service.options_guardian.OptionMarketQuery'):
        if failure:
            with pytest.raises(OptionDomainError, match='SOURCE_UNAVAILABLE'):
                await guardian.exit_inputs(exit_scope)
        else:
            assert await guardian.exit_inputs(exit_scope) == ((orders, None), quote)
    assert all(event.is_set() for event in started.values())
    account.snapshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'BROKER_JOURNAL_LAG', 'stale_round', 'expired_quote', 'unavailable_quote'])
async def test_exit_refreshes_expired_quote_and_old_round_once(exit_scope, failure):
    now = datetime.now(timezone.utc)
    old_quote = N(executable=True, expires_at=utc_string(now-timedelta(seconds=1)))
    new_quote = N(executable=failure != 'unavailable_quote',
        expires_at=old_quote.expires_at if failure == 'expired_quote' else utc_string(now+timedelta(seconds=3)))
    old_orders = N(ownership=N(as_of=utc_string(now-timedelta(seconds=6)), quality_reasons=[]))
    new_orders = N(ownership=N(as_of=old_orders.ownership.as_of if failure == 'stale_round' else utc_string(now),
        quality_reasons=[failure] if failure == 'BROKER_JOURNAL_LAG' else []))
    client = N(protection_snapshot=AsyncMock(side_effect=[old_orders, new_orders]))
    market = N(snapshot=AsyncMock(side_effect=[old_quote, new_quote]))
    guardian = OptionGuardian(N(), orders=client, market=market, instance_id='guardian')
    with patch('src.risk_service.options_guardian.OptionMarketQuery'):
        if failure:
            code = {'BROKER_JOURNAL_LAG': 'ORDER_SOURCE_UNAVAILABLE', 'stale_round': 'ORDERS_EVIDENCE_STALE',
                'expired_quote': 'EXIT_BLOCKED_PRICE', 'unavailable_quote': 'EXIT_BLOCKED_PRICE'}[failure]
            with pytest.raises(OptionDomainError, match=code):
                await guardian.exit_inputs(exit_scope)
        else:
            assert await guardian.exit_inputs(exit_scope) == ((new_orders, None), new_quote)
    assert (client.protection_snapshot.await_count, market.snapshot.await_count) == (2, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['WRITER_EPOCH_CONFLICT', 'WRITER_LEASE_BUSY'])
async def test_guardian_reacquires_with_orders_epoch_after_a_lost_claim_receipt(failure):
    target = ExecutionTarget(account_id='paper', broker='ALPACA', environment='PAPER', profile_id='paper', expected_generation=1)
    details = N(session=N(execution_target=target, protection_session_id='session', guardian_epoch=2,
                          guardian_owner='previous', lease_expires_at=None))
    receipt = N(guardian_epoch=4)
    orders = N(emergency_status=AsyncMock(return_value=None), writer_lease=AsyncMock(return_value=N(guardian_epoch=3)),
               claim_writer=AsyncMock(side_effect=[OptionDomainError(failure, 'Claim rejected'), receipt]))
    repository = N(record_lease=AsyncMock(return_value=details))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')

    if failure == 'WRITER_LEASE_BUSY':
        with pytest.raises(OptionDomainError, match=failure):
            await guardian.heartbeat(details)
        orders.writer_lease.assert_not_awaited()
        repository.record_lease.assert_not_awaited()
        return
    assert await guardian.heartbeat(details) is details
    orders.writer_lease.assert_awaited_once_with('session', target)
    first, second = (call.args[1] for call in orders.claim_writer.await_args_list)
    assert (first.expected_epoch, second.expected_epoch) == (2, 3)
    assert first.context == second.context == target
    assert first.command_id != second.command_id
    repository.record_lease.assert_awaited_once_with(receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_close_freezes_the_captured_quote_once_and_never_reprices_an_ambiguous_retained_command(retained):
    command, market = object(), object()
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    details = N(close_authorization=object() if retained else None,
                session=N(protection_session_id='session', execution_target=target, guardian_epoch=2))
    authority = N(command=command)
    repository = N(get=AsyncMock(return_value=details), authorize_close=AsyncMock(return_value=authority))
    orders = N(submit_group=AsyncMock(return_value='accepted'))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(return_value=(details, market))
    assert await guardian.close(details) == 'accepted'
    repository.authorize_close.assert_awaited_once_with('session', target, owner='guardian', epoch=2,
                                                      market=None if retained else market, inputs=None if retained else details)
    orders.submit_group.assert_awaited_once_with(command)
    if retained:
        guardian.exit_inputs.assert_not_awaited()
    else:
        guardian.exit_inputs.assert_awaited_once_with(details)


@pytest.mark.asyncio
@pytest.mark.parametrize('same_scope,closing', [(False, False), (True, False), (True, True)])
async def test_observation_keeps_owned_fills_when_cached_account_head_is_another_generation(same_scope, closing):
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    other = target if same_scope else target.model_copy(update=dict(expected_generation=2))
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
        plan_hash='hash', guardian_epoch=1), active_close_intent_id='close' if closing else None,
        spec=N(basket_id='basket', exit_policy=N(overnight='REVIEW_DAILY')))
    orders = N(groups=[], ownership=N(quality_reasons=[]))
    account = N(observation=N(execution_target=other, as_of='unchanged-original-source-time'))
    repository = N(record_inputs=AsyncMock(return_value='observed-owned-fills'))
    client = N(sync_events=AsyncMock(), protection_snapshot=AsyncMock(return_value=orders))
    guardian = OptionGuardian(repository, orders=client, account=N(snapshot=AsyncMock(return_value=account)),
        instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'):
        assert await guardian.observe(details, refresh_account=False) == 'observed-owned-fills'
    observed_orders, observed_account = repository.record_inputs.await_args.args
    assert observed_orders is orders
    assert observed_account is (account if same_scope and not closing else None)
    if closing:
        guardian.account.snapshot.assert_not_awaited()
    assert account.observation.execution_target == other
    assert account.observation.as_of == 'unchanged-original-source-time'
