import asyncio
from types import SimpleNamespace as N
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.risk_service.options_guardian import OptionGuardian
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget


@pytest.mark.asyncio
@pytest.mark.parametrize('funds_expire_during_quote', [False, True])
async def test_recording_latency_recaptures_actual_quote_and_rechecks_original_funds(monkeypatch,funds_expire_during_quote):
    import src.risk_service.options_guardian as module
    original=datetime.now(timezone.utc)
    clock=[original]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock[0]
    monkeypatch.setattr(module,'datetime',Clock)
    def fresh(*a, contract_ids):
        assert contract_ids == {leg.contract.contract_id for leg in details.spec.legs}
        if (clock[0]-original).total_seconds()>=5:
            raise OptionDomainError('ACCOUNT_SNAPSHOT_STALE','Original funds expired')
    account=N(complete=True,blocking_reasons=[],observation=N(as_of=utc_string(original)),require_fresh=fresh)
    old=N(executable=True,quality_reasons=[],expires_at=utc_string(original+timedelta(seconds=3)))
    captured=[]
    async def quote(*a):
        if not captured:
            captured.append(old)
            return old
        if funds_expire_during_quote and len(captured)==1:
            clock[0]+=timedelta(seconds=3)
        value=N(executable=True,quality_reasons=[],expires_at=utc_string(clock[0]+timedelta(seconds=3)))
        captured.append(value)
        return value
    details=N(session=N(execution_target=object(),protection_session_id='session',round_id='round',
        plan_hash='hash',guardian_epoch=2),spec=N(basket_id='basket',legs=[],bindings=[],
        entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    async def record(*a,**kw):
        clock[0]+=timedelta(seconds=3)
        return details
    repository=N(record_inputs=AsyncMock(side_effect=record))
    guardian=OptionGuardian(repository,orders=N(protection_snapshot=AsyncMock(return_value=N(
        ownership=N(as_of=utc_string(original))))),account=N(snapshot=AsyncMock(return_value=account)),
        market=N(snapshot=AsyncMock(side_effect=quote)),instance_id='guardian')
    with patch.object(module,'ProtectionOrdersQuery'),patch.object(module,'OptionMarketQuery'):
        if funds_expire_during_quote:
            with pytest.raises(OptionDomainError,match='ACCOUNT_SNAPSHOT_STALE'):
                await guardian.exit_inputs(details)
        else:
            observed,market=await guardian.exit_inputs(details)
            assert observed is details and market is captured[1] and market is not old
    repository.record_inputs.assert_awaited_once()
    assert account.observation.as_of==utc_string(original)
    assert old.expires_at==utc_string(original+timedelta(seconds=3))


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
@pytest.mark.parametrize('failure', [None, 'account', 'market', 'orders'])
async def test_exit_collects_independent_sources_concurrently_and_joins_failed_reads(failure):
    started = {source: asyncio.Event() for source in ('account', 'market', 'orders')}
    finished = []
    original_account_clock = utc_string(datetime.now(timezone.utc))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=original_account_clock), require_fresh=Mock())
    original_expiry = utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))
    market = N(executable=True,quality_reasons=[],expires_at=original_expiry)

    async def read(source, result):
        started[source].set()
        await asyncio.gather(*(event.wait() for event in started.values()))
        await asyncio.sleep(0)
        finished.append(source)
        if failure == source:
            raise RuntimeError(source + ' failed')
        return result

    target = object()
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    orders_snapshot = N(ownership=N(as_of=original_account_clock))
    async def orders_read(*a):
        return await read('orders', orders_snapshot)
    orders = N(protection_snapshot=AsyncMock(side_effect=orders_read))
    async def account_read(*a, **kw):
        return await read('account', account)
    async def market_read(*a):
        return await read('market', market)
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian',
        account=N(snapshot=AsyncMock(side_effect=account_read)),
        market=N(snapshot=AsyncMock(side_effect=market_read)))
    guardian.underlying_input = AsyncMock(return_value=None)
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery') as market_query:
        async with asyncio.timeout(2):
            if failure:
                with pytest.raises(RuntimeError, match=failure + ' failed'):
                    await guardian.exit_inputs(details)
            else:
                assert await guardian.exit_inputs(details) == (details, market)
    assert market_query.call_args.kwargs['max_age_ms'] == 3000
    assert set(finished) == {'account', 'market', 'orders'}
    if failure:
        repository.record_inputs.assert_not_awaited()
        repository.evaluate.assert_not_awaited()
    else:
        guardian.account.snapshot.assert_awaited_once_with(target, refresh=True)
        repository.record_inputs.assert_awaited_once_with(orders_snapshot, account,
                                                       owner='guardian', epoch=2)
        repository.evaluate.assert_not_awaited()
        assert account.observation.as_of == original_account_clock
        assert market.expires_at == original_expiry


@pytest.mark.asyncio
async def test_slow_exit_inputs_recollect_sources_once_without_changing_original_clocks():
    now = datetime.now(timezone.utc)
    old_quote = N(executable=True,quality_reasons=[],expires_at=utc_string(now - timedelta(seconds=1)))
    new_quote = N(executable=True,quality_reasons=[],expires_at=utc_string(now + timedelta(seconds=5)))
    old_account = N(require_fresh=Mock(side_effect=OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'slow quote')))
    new_account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    target = object()
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    orders = N(ownership=N(as_of=utc_string(now)))
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(return_value=orders)),
        account=N(snapshot=AsyncMock(side_effect=[old_account, new_account])),
        market=N(snapshot=AsyncMock(side_effect=[old_quote, new_quote])), instance_id='guardian')
    guardian.underlying_input = AsyncMock(return_value=None)
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == (details, new_quote)
    assert guardian.account.snapshot.await_count == guardian.market.snapshot.await_count == 2
    assert repository.record_inputs.await_args.args[1] is new_account
    repository.evaluate.assert_not_awaited()
    assert old_quote.expires_at == utc_string(now - timedelta(seconds=1))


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
        guardian.exit_inputs.assert_awaited_once_with(details, persist=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds_remaining', [-1, 1])
@pytest.mark.parametrize('receipt_state', ['missing', 'fresh', 'stale'])
async def test_exit_recaptures_short_quotes_and_reuses_fresh_replacement_funds(seconds_remaining, receipt_state):
    now = datetime.now(timezone.utc)
    short = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=seconds_remaining)))
    fresh = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=5)))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    details = N(session=N(execution_target=object(), protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(return_value=details), evaluate=AsyncMock())
    orders = N(ownership=N(as_of=utc_string(now)))
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(return_value=orders)),
        account=N(snapshot=AsyncMock(return_value=account)),
        market=N(snapshot=AsyncMock(side_effect=[short, fresh])), instance_id='guardian')
    reconciled = {'missing': None, 'fresh': account, 'stale': N(require_fresh=Mock(
        side_effect=OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Receipt expired')))}[receipt_state]
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details, reconciled_account=reconciled) == (details, fresh)
    assert guardian.market.snapshot.await_count == 2
    assert guardian.account.snapshot.await_count == (0 if receipt_state == 'fresh' else 1)
    guardian.orders.protection_snapshot.assert_awaited_once()
    assert short.expires_at == utc_string(now+timedelta(seconds=seconds_remaining))
    repository.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_exit_does_not_hand_off_account_evidence_that_expired_during_recording():
    now = datetime.now(timezone.utc)
    expired = OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Expired during recording')
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)),
                require_fresh=Mock(side_effect=[None, None, expired]))
    replacement = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    quote = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=10)))
    orders = N(ownership=N(as_of=utc_string(now)))
    details = N(session=N(execution_target=object(), protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(side_effect=['expired', 'fresh']))
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(return_value=orders)),
        account=N(snapshot=AsyncMock(side_effect=[account, replacement])),
        market=N(snapshot=AsyncMock(return_value=quote)), instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == ('fresh', quote)
    assert repository.record_inputs.await_args.args[1] is replacement


@pytest.mark.asyncio
@pytest.mark.parametrize('short_quote', [False, True])
async def test_exit_refreshes_nearly_expired_ownership_before_freezing_close_permit(short_quote):
    now = datetime.now(timezone.utc)
    old_orders = N(ownership=N(as_of=utc_string(now-timedelta(seconds=4))))
    new_orders = N(ownership=N(as_of=utc_string(now)))
    quote = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=1 if short_quote else 10)))
    fresh_quote = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=10)))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    details = N(session=N(execution_target=object(), protection_session_id='session', round_id='round',
                          plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
                          entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(return_value=details))
    guardian = OptionGuardian(repository,
        orders=N(protection_snapshot=AsyncMock(side_effect=[old_orders, new_orders])),
        account=N(snapshot=AsyncMock(return_value=account)),
        market=N(snapshot=AsyncMock(side_effect=[quote, fresh_quote])), instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == (details, fresh_quote if short_quote else quote)
    repository.record_inputs.assert_awaited_once_with(new_orders, account, owner='guardian', epoch=2)
    assert guardian.orders.protection_snapshot.await_count == 2
    assert guardian.market.snapshot.await_count == (2 if short_quote else 1)
    guardian.account.snapshot.assert_awaited_once()
    assert old_orders.ownership.as_of == utc_string(now-timedelta(seconds=4))


@pytest.mark.asyncio
@pytest.mark.parametrize('same_scope', [False, True])
async def test_observation_keeps_owned_fills_when_cached_account_head_is_another_generation(same_scope):
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    other = target if same_scope else target.model_copy(update=dict(expected_generation=2))
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
        plan_hash='hash', guardian_epoch=1), spec=N(basket_id='basket'))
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
    assert observed_account is (account if same_scope else None)
    assert account.observation.execution_target == other
    assert account.observation.as_of == 'unchanged-original-source-time'


@pytest.mark.asyncio
async def test_exit_reacquires_ownership_before_its_remaining_window_is_spent_on_authority():
    now = datetime.now(timezone.utc)
    original = utc_string(now-timedelta(seconds=2.5))
    old = N(ownership=N(as_of=original))
    fresh = N(ownership=N(as_of=utc_string(now)))
    account = N(complete=True, blocking_reasons=[], observation=N(as_of=utc_string(now)), require_fresh=Mock())
    market = N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=3)))
    details = N(session=N(execution_target=object(), protection_session_id='session', round_id='round',
        plan_hash='hash', guardian_epoch=2), spec=N(basket_id='basket', legs=[], bindings=[],
        entry_policy=N(max_leg_skew_ms=1000,max_quote_age_ms=3000)))
    repository = N(record_inputs=AsyncMock(return_value=details))
    guardian = OptionGuardian(repository, orders=N(protection_snapshot=AsyncMock(side_effect=[old,fresh])),
        account=N(snapshot=AsyncMock(return_value=account)), market=N(snapshot=AsyncMock(return_value=market)),
        instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'), patch('src.risk_service.options_guardian.OptionMarketQuery'):
        assert await guardian.exit_inputs(details) == (details, market)
    assert repository.record_inputs.await_args.args[0] is fresh
    assert old.ownership.as_of == original
    guardian.market.snapshot.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('executable',[False,True])
async def test_slow_quote_wait_is_not_repeated_in_front_of_new_funds(monkeypatch,executable):
    import src.risk_service.options_guardian as module
    original=datetime.now(timezone.utc)
    clock=[original]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock[0]
    monkeypatch.setattr(module,'datetime',Clock)
    accounts=[]
    async def account_read(*args,**kwargs):
        source=clock[0]
        def fresh(*args, contract_ids):
            assert contract_ids == {leg.contract.contract_id for leg in details.spec.legs}
            if (clock[0]-source).total_seconds()>5:
                raise OptionDomainError('ACCOUNT_SNAPSHOT_STALE','Synthetic actual funds expired')
        value=N(complete=True,blocking_reasons=[],observation=N(as_of=utc_string(source)),require_fresh=fresh)
        accounts.append(value)
        return value
    markets=[]
    async def quote(*args):
        if not markets:clock[0]+=timedelta(seconds=6)
        value=N(executable=executable,quality_reasons=[] if executable else ['SYNTHETIC_SESSION_CLOSED'],
            expires_at=utc_string(clock[0]+timedelta(seconds=3)))
        markets.append(value)
        return value
    async def ownership(*args):return N(ownership=N(as_of=utc_string(clock[0])))
    details=N(session=N(execution_target=object(),protection_session_id='synthetic-session',round_id='round',
        plan_hash='hash',guardian_epoch=1),spec=N(basket_id='basket',legs=[],bindings=[],
        entry_policy=N(max_age_ms=3000,max_quote_age_ms=3000,max_leg_skew_ms=1000)))
    repository=N(record_inputs=AsyncMock())
    guardian=OptionGuardian(repository,account=N(snapshot=AsyncMock(side_effect=account_read)),
        orders=N(protection_snapshot=AsyncMock(side_effect=ownership)),market=N(snapshot=AsyncMock(side_effect=quote)))
    with patch.object(module,'ProtectionOrdersQuery'),patch.object(module,'OptionMarketQuery'):
        if not executable:
            with pytest.raises(OptionDomainError,match='EXIT_BLOCKED_PRICE.*SYNTHETIC_SESSION_CLOSED'):
                await guardian.exit_inputs(details,persist=False)
            assert len(accounts)==1
        else:
            (orders,account),market=await guardian.exit_inputs(details,persist=False)
            assert account is accounts[1] and market is markets[1]
            assert len(accounts)==len(markets)==2
            assert account.observation.as_of==utc_string(original+timedelta(seconds=6))
    assert accounts[0].observation.as_of==utc_string(original)
    repository.record_inputs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('renew_quote', [False, True])
async def test_retry_requires_an_unexpired_quote_and_only_legacy_dispatch_needs_handoff_headroom(renew_quote):
    now=datetime.now(timezone.utc)
    target=N(broker='IBKR' if renew_quote else 'ALPACA',environment='PAPER')
    details=N(session=N(execution_target=target,protection_session_id='synthetic-session',round_id='round',
        plan_hash='hash',guardian_epoch=1),spec=N(basket_id='basket',legs=[],bindings=[],
        entry_policy=N(max_quote_age_ms=3000,max_leg_skew_ms=1000)))
    quote=N(executable=True,quality_reasons=[],expires_at=utc_string(now+timedelta(seconds=1)))
    account=N(complete=True,blocking_reasons=[],observation=N(as_of=utc_string(now)),require_fresh=Mock())
    repository=N(record_inputs=AsyncMock())
    guardian=OptionGuardian(repository,account=N(snapshot=AsyncMock(return_value=account)),
        orders=N(protection_snapshot=AsyncMock(return_value=N(ownership=N(as_of=utc_string(now))))),
        market=N(snapshot=AsyncMock(return_value=quote)))
    guardian._renew_exit_writer = AsyncMock()
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery'),patch('src.risk_service.options_guardian.OptionMarketQuery'):
        if renew_quote:
            (_, observed), accepted = await guardian.exit_inputs(details,persist=False)
            assert observed is account and accepted is quote
            assert guardian.account.snapshot.await_count==1
            guardian._renew_exit_writer.assert_awaited_once_with(details.session)
        else:
            with pytest.raises(OptionDomainError,match='QUOTE_EXPIRED'):
                await guardian.exit_inputs(details,persist=False)
            assert guardian.account.snapshot.await_count==2
    assert quote.expires_at==utc_string(now+timedelta(seconds=1))
    repository.record_inputs.assert_not_awaited()
