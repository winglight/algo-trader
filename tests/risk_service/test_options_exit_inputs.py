import asyncio
from types import SimpleNamespace as N
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.risk_service.options_guardian import OptionGuardian
from src.risk_service.options_runtime import GuardianRuntime
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from tests.orders.test_options_groups_mariadb import closing, inputs


def close_command(target):
    _, opening = inputs(target)
    command, _ = closing(opening, target)
    return command


@pytest.fixture
def exit_scope():
    target = ExecutionTarget(account_id='paper', broker='IBKR', environment='PAPER', profile_id='paper',
        expected_generation=1)
    now = datetime.now(timezone.utc)
    return N(session=N(execution_target=target, protection_session_id='session', round_id='round',
        plan_hash='0'*64, guardian_owner='guardian', guardian_epoch=2,
        lease_expires_at=utc_string(now+timedelta(seconds=30))),
        spec=N(basket_id='basket', legs=[], bindings=[], entry_policy=N(max_leg_skew_ms=1000, max_quote_age_ms=3000),
            exit_policy=N(overnight='DENY', due_at=utc_string(now))),
        exit_policy_override=None, effective_due_at=None, intraday_close_requested_at=None, entry_authorization=None,
        selected_leg_ids=None, managed_leg_exits=False, active_close_intent_id='user-close')


@pytest.mark.asyncio
@pytest.mark.parametrize('discovered_after_construction', [False, True])
async def test_confirmed_closed_session_retains_exit_without_preparing_or_resending(exit_scope, discovered_after_construction):
    before_open = datetime(2026, 12, 3, 13, 21, tzinfo=timezone.utc)
    opening = before_open.replace(hour=14, minute=30)
    clock = [before_open]
    exit_scope.spec.exit_policy.due_at = '2026-12-03T20:50:00Z'
    exit_scope.spec.legs = [N(leg_id='L1', contract=N(contract_id='call', expiry='2026-12-04'))]
    exit_scope.close_authorization = None
    exit_scope.health_reasons = []
    async def calendar(_):
        return N(expires_at=utc_string(clock[0]+timedelta(minutes=5)), calendar={
            'observed_at':utc_string(clock[0]),'sessions':[
                {'is_trading_day':True,'session_open_at':utc_string(opening),
                 'session_close_at':'2026-12-03T21:15:00Z','broker_close_cutoff_at':'2026-12-03T21:15:00Z'}]})
    market = N(calendar=AsyncMock(side_effect=calendar), snapshot=AsyncMock(side_effect=lambda _: N(
        executable=True,expires_at=utc_string(clock[0]+timedelta(seconds=3)))))
    orders = N(protection_snapshot=AsyncMock(side_effect=lambda _: N(ownership=N(
        as_of=utc_string(clock[0]),quality_reasons=[]))), submit_group=AsyncMock(return_value='accepted'))
    command = close_command(exit_scope.session.execution_target)
    repository = N(get=AsyncMock(return_value=exit_scope), authorize_close=AsyncMock(return_value=N(command=command)),
                   clear_exit_session_wait=AsyncMock())
    guardian = OptionGuardian(repository,orders=orders,market=None if discovered_after_construction else market,
        instance_id='guardian')
    if discovered_after_construction:
        guardian.market = market
    guardian._runtime = N(schedule=Mock())
    with patch('src.risk_service.options_exit_session.OptionMarketCalendarQuery',
               return_value=N(close_buffer_seconds=900, broker_buffer_seconds=900)), \
         patch('src.risk_service.options_guardian.OptionMarketQuery'), \
         patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as calendar_clock, \
         patch('src.risk_service.options_guardian.datetime', wraps=datetime) as guardian_clock:
        calendar_clock.now.side_effect = guardian_clock.now.side_effect = lambda _: clock[0]
        for elapsed in (0, 600):
            clock[0] = before_open + timedelta(seconds=elapsed)
            with pytest.raises(OptionDomainError,match='EXIT_SESSION_CLOSED'):
                await guardian.close(exit_scope)
            assert guardian.exit_calendar.market_boundary(exit_scope, exit_scope.spec.legs,
                now=clock[0]) == (True, opening)
        market.calendar.assert_awaited_once()
        market.snapshot.assert_not_awaited()
        repository.authorize_close.assert_not_awaited()
        orders.submit_group.assert_not_awaited()
        guardian._runtime.schedule.assert_called_with('session','exit_session',opening)
        clock[0] = opening
        assert guardian.exit_calendar.market_boundary(exit_scope, exit_scope.spec.legs, now=clock[0]) == (
            False, datetime(2026, 12, 3, 21, 15, tzinfo=timezone.utc))
        exit_scope.session.lease_expires_at = utc_string(opening+timedelta(seconds=30))
        exit_scope.health_reasons = ['EXIT_SESSION_CLOSED']
        assert await guardian.close(exit_scope) == 'accepted'
        repository.clear_exit_session_wait.assert_awaited_once()
        market.snapshot.assert_awaited_once()
        orders.submit_group.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('combo', [False, True])
async def test_early_option_protection_pauses_during_the_gap_and_keeps_the_regular_close(exit_scope, combo):
    from src.risk_service.options_exit_session import ExitCalendar

    opens = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
    early_end = opens + timedelta(hours=1, minutes=55)
    regular_open = early_end + timedelta(minutes=5)
    regular_close = regular_open + timedelta(hours=6, minutes=45)
    legs = [N(leg_id='L1', contract=N(contract_id='call', expiry='2026-12-11'))]
    exit_scope.spec.exit_policy.due_at = utc_string(regular_close - timedelta(minutes=15))
    session = {
        'is_trading_day': True, 'session_open_at': utc_string(regular_open),
        'session_close_at': utc_string(regular_close), 'broker_close_cutoff_at': utc_string(regular_close),
        'early_session': {'open_at': utc_string(opens), 'close_at': utc_string(early_end)},
    }
    sessions = [session]
    combo_end = early_end
    if combo:
        legs.append(N(leg_id='L2', contract=N(contract_id='short-call', expiry='2026-12-11')))
        combo_end = early_end - timedelta(minutes=5)
        sessions.append({**session, 'early_session': {'open_at': utc_string(opens + timedelta(minutes=10)),
            'close_at': utc_string(combo_end)}})
    source = N(expires_at=utc_string(regular_open + timedelta(minutes=10)), calendar={
        'observed_at': utc_string(opens), 'sessions': sessions,
    })
    calendar = ExitCalendar(N(calendar=AsyncMock(return_value=source)))
    with patch('src.risk_service.options_exit_session.OptionMarketCalendarQuery',
               return_value=N(close_buffer_seconds=900, broker_buffer_seconds=900)), \
         patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as clock:
        clock.now.return_value = opens + timedelta(minutes=72)
        assert await calendar.dispatch_wait(exit_scope, legs, now=clock.now.return_value) is None
        assert calendar.market_boundary(exit_scope, legs, now=clock.now.return_value) == (False, combo_end)
        clock.now.return_value = combo_end
        assert await calendar.dispatch_wait(exit_scope, legs, now=combo_end) == ('EXIT_SESSION_CLOSED', regular_open)
        assert calendar.market_boundary(exit_scope, legs, now=combo_end) == (True, regular_open)
        assert await calendar.expiry_deadline(exit_scope, legs, now=combo_end, cached_only=True) == (
            regular_close - timedelta(minutes=15), regular_close)
        clock.now.return_value = regular_open
        assert await calendar.dispatch_wait(exit_scope, legs, now=regular_open) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('after_midnight', [False, True])
async def test_intraday_exit_cannot_resume_in_the_next_broker_session(exit_scope, after_midnight):
    from src.risk_service.options_exit_session import CloseWindow, ExitCalendar

    after_close = datetime(2026, 12, 3, 21, 1, tzinfo=timezone.utc)
    now = after_close + timedelta(days=1) if after_midnight else after_close
    legs = [N(leg_id='L1', contract=N(contract_id='call', expiry='2026-12-11'))]
    exit_scope.spec.exit_policy.due_at = '2026-12-03T20:45:00Z'
    calendar = ExitCalendar(None)
    calendar._window = AsyncMock(return_value=CloseWindow(now+timedelta(minutes=1),
        opens_at=after_close.replace(hour=14, minute=30), closes_at=after_close.replace(minute=0)))
    with patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        with pytest.raises(OptionDomainError, match='EXIT_SESSION_EXPIRED'):
            await calendar.dispatch_wait(exit_scope, legs, now=now)
        if after_midnight:
            calendar._window.assert_not_awaited()
            # A newly confirmed user exit is eligible on its own trading day.
            exit_scope.intraday_close_requested_at = '2026-12-04T14:31:00Z'
            current = now.replace(hour=14, minute=40)
            clock.now.return_value = current
            calendar._window.return_value = CloseWindow(current+timedelta(minutes=1),
                opens_at=current.replace(minute=30), closes_at=current.replace(hour=21, minute=0))
            assert await calendar.dispatch_wait(exit_scope, legs, now=current) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('expiry, intent, expected', [
    ('2026-12-03', 'old-exit', 'EXIT_EXPIRY_SETTLEMENT_PENDING'),
    ('2026-12-03', None, 'EXIT_EXPIRY_SETTLEMENT_PENDING'),
    ('2026-12-11', 'old-exit', 'EXIT_SESSION_EXPIRED'),
])
async def test_paused_guardian_marks_exit_at_verified_close_without_dispatch(exit_scope, expiry, intent, expected):
    from src.risk_service.options_exit_session import CloseWindow

    now = datetime(2026, 12, 3, 21, 1, tzinfo=timezone.utc)
    exit_scope.session.lease_expires_at = utc_string(now+timedelta(minutes=1))
    exit_scope.session.actual_legs = [N(leg_id='L1', signed_contracts=1)]
    exit_scope.spec.exit_policy.due_at = '2026-12-03T20:45:00Z'
    legs = exit_scope.spec.legs = [N(leg_id='L1', contract=N(contract_id='call', expiry=expiry))]
    exit_scope.active_close_intent_id = intent
    exit_scope.orders_evidence = None
    exit_scope.health_reasons = ['EXIT_SESSION_CLOSED']
    updated = N(**{**vars(exit_scope), 'health_reasons':[expected]})
    repository = N(get=AsyncMock(return_value=exit_scope), input_failure=AsyncMock(return_value=updated))
    orders, market = N(submit_group=AsyncMock()), N(snapshot=AsyncMock(), calendar=AsyncMock())
    guardian = OptionGuardian(repository, orders=orders, market=market, instance_id='guardian')
    calendar = guardian.exit_calendar
    calendar.windows[calendar._key(exit_scope, legs, now)] = CloseWindow(now+timedelta(minutes=1),
        market_opens_at=now-timedelta(hours=6), market_closes_at=now-timedelta(minutes=1))
    with patch('src.risk_service.options_guardian.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        assert await guardian.advance(exit_scope, market_closed=True, observe=False) is updated
    repository.input_failure.assert_awaited_once_with('session', exit_scope.session.execution_target,
        owner='guardian', epoch=2, reason=expected)
    orders.submit_group.assert_not_awaited()
    market.snapshot.assert_not_awaited()
    market.calendar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('at_cutoff', [False, True])
async def test_paused_guardian_keeps_the_verified_cutoff_for_a_partially_filled_plan(exit_scope, at_cutoff):
    from src.risk_service.options_exit_session import CloseWindow

    cutoff = datetime(2026, 11, 27, 17, 58, tzinfo=timezone.utc)
    now = cutoff if at_cutoff else cutoff - timedelta(seconds=1)
    exit_scope.session.lease_expires_at = utc_string(now + timedelta(minutes=1))
    held = N(leg_id='long', contract=N(contract_id='held-call', expiry='2026-11-27'))
    unfilled = N(leg_id='short', contract=N(contract_id='unfilled-call', expiry='2026-11-27'))
    exit_scope.spec.legs = [held, unfilled]
    exit_scope.session.actual_legs = [N(leg_id='long', signed_contracts=1), N(leg_id='short', signed_contracts=0)]
    exit_scope.active_close_intent_id = None
    exit_scope.orders_evidence = None
    exit_scope.health_reasons = []
    updated = N(**{**vars(exit_scope), 'health_reasons': ['EXIT_EXPIRY_SETTLEMENT_PENDING']})
    repository = N(input_failure=AsyncMock(return_value=updated))
    orders = N(submit_group=AsyncMock())
    market = N(snapshot=AsyncMock(), calendar=AsyncMock())
    guardian = OptionGuardian(repository, orders=orders, market=market, instance_id='guardian')
    calendar = guardian.exit_calendar
    calendar.windows[calendar._key(exit_scope, [held], now)] = CloseWindow(
        cutoff - timedelta(minutes=1), closes_at=cutoff, market_closes_at=cutoff + timedelta(minutes=2))
    with patch('src.risk_service.options_guardian.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        result = await guardian.advance(exit_scope, market_closed=True, observe=False)
    if at_cutoff:
        assert result is updated
        repository.input_failure.assert_awaited_once_with('session', exit_scope.session.execution_target,
            owner='guardian', epoch=2, reason='EXIT_EXPIRY_SETTLEMENT_PENDING')
    else:
        assert result is exit_scope
        repository.input_failure.assert_not_awaited()
    orders.submit_group.assert_not_awaited()
    market.snapshot.assert_not_awaited()
    market.calendar.assert_not_awaited()


@pytest.mark.asyncio
async def test_half_day_preserves_expiry_cutoff_through_a_calendar_outage(exit_scope):
    from src.risk_service.options_exit_session import ExitCalendar

    observed = datetime(2026, 11, 27, 16, 45, tzinfo=timezone.utc)
    envelope_expiry = observed + timedelta(seconds=5)
    close = observed.replace(hour=18, minute=0)
    cutoff = close - timedelta(minutes=2)
    due = cutoff - timedelta(minutes=15)
    legs = [N(leg_id='L1', contract=N(contract_id='call', expiry='2026-11-27'))]
    exit_scope.spec.exit_policy.due_at = utc_string(close)
    response = N(expires_at=utc_string(envelope_expiry), reason_codes=['ENTRY_WINDOW_CLOSED'], calendar={
        'expires_at': utc_string(close), 'observed_at': utc_string(observed), 'sessions': [{
            'is_trading_day': True, 'session_open_at': '2026-11-27T14:30:00Z',
            'session_close_at': utc_string(close), 'broker_close_cutoff_at': utc_string(cutoff),
        }],
    })
    calendar = ExitCalendar(N(calendar=AsyncMock(side_effect=[response, TimeoutError()])))
    with patch('src.risk_service.options_exit_session.OptionMarketCalendarQuery',
               return_value=N(close_buffer_seconds=900, broker_buffer_seconds=900)), \
         patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as clock:
        clock.now.return_value = observed
        assert await calendar.dispatch_wait(exit_scope, legs, now=observed) is None
        assert await calendar.expiry_deadline(exit_scope, legs, now=observed, cached_only=True) == (due, cutoff)

        clock.now.return_value = envelope_expiry
        waiting = await calendar.dispatch_wait(exit_scope, legs, now=envelope_expiry, cached_only=True)
        assert waiting[0] == 'EXIT_SESSION_UNAVAILABLE'
        assert (await calendar.dispatch_wait(exit_scope, legs, now=envelope_expiry))[0] == 'EXIT_SESSION_UNAVAILABLE'
        assert await calendar.expiry_deadline(exit_scope, legs, now=envelope_expiry, cached_only=True) == (due, cutoff)

        clock.now.return_value = cutoff
        with pytest.raises(OptionDomainError, match='EXIT_EXPIRY_SETTLEMENT_PENDING'):
            await calendar.dispatch_wait(exit_scope, legs, now=cutoff, cached_only=True)


@pytest.mark.asyncio
async def test_partial_fill_requests_calendar_for_owned_expiring_leg(exit_scope):
    now = datetime(2026, 11, 27, 16, 45, tzinfo=timezone.utc)
    held = N(leg_id='long', contract=N(contract_id='long-call', expiry='2026-11-27'))
    unfilled = N(leg_id='short', contract=N(contract_id='short-call', expiry='2026-11-27'))
    exit_scope.spec.legs = [held, unfilled]
    exit_scope.session.actual_legs = [N(leg_id='long', signed_contracts=1), N(leg_id='short', signed_contracts=0)]
    exit_scope.active_close_intent_id = None
    repository = N(evaluate=AsyncMock(), input_failure=AsyncMock())
    market = N(calendar=AsyncMock())
    guardian = OptionGuardian(repository, market=market, instance_id='guardian')
    guardian._runtime = N(schedule_calendar=Mock(), schedule=Mock())
    with patch('src.risk_service.options_guardian.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        assert await guardian.enforce_expiry_deadline(exit_scope) is exit_scope
    guardian._runtime.schedule_calendar.assert_called_once_with(exit_scope, [held], now=now)
    market.calendar.assert_not_awaited()
    repository.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_uses_preloaded_contract_window_without_waiting_for_market(exit_scope):
    from src.risk_service.options_exit_session import CloseWindow, ExitCalendar

    now = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    legs = [N(leg_id='L1', contract=N(contract_id='call', expiry='2026-12-11'))]
    exit_scope.spec.exit_policy.due_at = '2026-12-03T20:45:00Z'
    market = N(calendar=AsyncMock(side_effect=AssertionError('close path queried Market')))
    calendar = ExitCalendar(market)
    window = CloseWindow(now+timedelta(minutes=2), now-timedelta(minutes=30), now+timedelta(hours=6))
    calendar.windows[calendar._key(exit_scope, legs, now)] = window
    with patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as clock:
        clock.now.return_value = now
        assert await calendar.dispatch_wait(exit_scope, legs, now=now, cached_only=True) is None
        assert calendar.refresh_at(exit_scope, legs, now=now) == window.checked_until-timedelta(seconds=15)
        calendar.windows.clear()
        code, retry = await calendar.dispatch_wait(exit_scope, legs, now=now, cached_only=True)
        assert code == 'EXIT_SESSION_UNAVAILABLE' and retry == now+timedelta(seconds=1)
    market.calendar.assert_not_awaited()


@pytest.mark.asyncio
async def test_unverified_close_window_defers_original_permit_without_order_io(exit_scope):
    now = datetime.now(timezone.utc)
    exit_scope.spec.legs = [N(leg_id='L1', contract=N(contract_id='call',
        expiry=(now+timedelta(days=3)).date().isoformat()))]
    exit_scope.close_authorization = N(command='original')
    market = N(calendar=AsyncMock(side_effect=TimeoutError()), snapshot=AsyncMock())
    orders = N(protection_snapshot=AsyncMock(), submit_group=AsyncMock())
    repository = N(get=AsyncMock(return_value=exit_scope), authorize_close=AsyncMock())
    guardian = OptionGuardian(repository,orders=orders,market=market,instance_id='guardian')
    guardian._runtime = N(schedule=Mock())
    with patch('src.risk_service.options_exit_session.OptionMarketCalendarQuery'):
        for _ in range(3):
            with pytest.raises(OptionDomainError,match='EXIT_SESSION_UNAVAILABLE'):
                await guardian.close(exit_scope)
    market.calendar.assert_awaited_once()
    assert len({call.args[2] for call in guardian._runtime.schedule.call_args_list}) == 1
    market.snapshot.assert_not_awaited()
    orders.protection_snapshot.assert_not_awaited()
    repository.authorize_close.assert_not_awaited()
    orders.submit_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_expiration_uses_native_cutoff_to_schedule_an_automatic_exit(exit_scope):
    expiry_date = '2026-12-03'
    exit_scope.spec.legs = [N(leg_id='L1', contract=N(contract_id='call', expiry=expiry_date))]
    exit_scope.session.actual_legs = [N(leg_id='L1', signed_contracts=1)]
    exit_scope.active_close_intent_id = None
    cutoff = datetime.fromisoformat(expiry_date+'T20:45:00Z')
    clock = [cutoff-timedelta(minutes=20)]

    async def calendar(_):
        return N(expires_at=utc_string(clock[0]+timedelta(seconds=25)), calendar={
            'observed_at':utc_string(clock[0]), 'sessions':[{'is_trading_day':True,
            'session_open_at':expiry_date+'T12:30:00Z', 'session_close_at':expiry_date+'T21:15:00Z',
            'broker_close_cutoff_at':utc_string(cutoff)}]})

    market = N(calendar=AsyncMock(side_effect=calendar))
    opened_exit = N(active_close_intent_id='automatic')
    waiting = N(health_reasons=['EXIT_EXPIRY_SETTLEMENT_PENDING'])
    repository = N(evaluate=AsyncMock(return_value=opened_exit), input_failure=AsyncMock(return_value=waiting))
    guardian = OptionGuardian(repository, market=market, instance_id='guardian')
    guardian._runtime = N(schedule=Mock())
    with patch('src.risk_service.options_exit_session.OptionMarketCalendarQuery',
               return_value=N(close_buffer_seconds=900, broker_buffer_seconds=900)), \
         patch('src.risk_service.options_exit_session.datetime', wraps=datetime) as calendar_clock, \
         patch('src.risk_service.options_guardian.datetime', wraps=datetime) as guardian_clock:
        calendar_clock.now.side_effect = guardian_clock.now.side_effect = lambda _: clock[0]
        assert await guardian.enforce_expiry_deadline(exit_scope) is exit_scope
        due = cutoff-timedelta(minutes=15)
        assert guardian._runtime.schedule.call_count == 2
        guardian._runtime.schedule.assert_any_call('session', 'expiry_cutoff', cutoff)
        guardian._runtime.schedule.assert_any_call('session', 'expiry_exit', due)
        clock[0] = due
        assert await guardian.enforce_expiry_deadline(exit_scope) is opened_exit
        repository.evaluate.assert_awaited_once_with('session', exit_scope.session.execution_target,
            owner='guardian', epoch=2, time_only=True, expiry_due_at=utc_string(due))
        clock[0] = cutoff
        assert await guardian.enforce_expiry_deadline(exit_scope) is waiting
        repository.input_failure.assert_awaited_once_with('session', exit_scope.session.execution_target,
            owner='guardian', epoch=2, reason='EXIT_EXPIRY_SETTLEMENT_PENDING')
        with pytest.raises(OptionDomainError, match='EXIT_EXPIRY_SETTLEMENT_PENDING'):
            await guardian.require_exit_window(exit_scope, exit_scope.spec.legs)
        clock[0] = cutoff+timedelta(days=1)
        market.calendar.reset_mock()
        with pytest.raises(OptionDomainError, match='EXIT_EXPIRY_SETTLEMENT_PENDING'):
            await guardian.require_exit_window(exit_scope, exit_scope.spec.legs)
        market.calendar.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['guardian', 'other-writer'])
async def test_fenced_renewal_only_restores_its_own_current_writer_receipt(exit_scope, owner):
    writer = N(guardian_instance_id=owner, guardian_epoch=3,
               expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=30)))
    orders = N(renew_writer=AsyncMock(side_effect=OptionDomainError('WRITER_FENCED','Epoch changed')),
        emergency_status=AsyncMock(return_value=None), writer_lease=AsyncMock(return_value=writer), claim_writer=AsyncMock())
    repository = N(record_lease=AsyncMock(return_value=exit_scope))
    guardian = OptionGuardian(repository,orders=orders,instance_id='guardian')
    if owner == 'guardian':
        assert await guardian.heartbeat(exit_scope) is exit_scope
        repository.record_lease.assert_awaited_once_with(writer)
    else:
        with pytest.raises(OptionDomainError,match='WRITER_FENCED'):
            await guardian.heartbeat(exit_scope)
        repository.record_lease.assert_not_awaited()
    orders.claim_writer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'market', 'orders', 'writer'])
async def test_exit_reads_quote_and_round_while_renewing_the_writer_without_account(exit_scope, failure):
    started = {name: asyncio.Event() for name in ('market', 'orders', 'writer')}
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
    async def renew_writer(_):
        await read('writer', None)
    guardian._renew_exit_writer = renew_writer
    with patch('src.risk_service.options_guardian.OptionMarketQuery'):
        if failure:
            with pytest.raises(OptionDomainError, match='SOURCE_UNAVAILABLE'):
                await guardian.exit_inputs(exit_scope)
        else:
            assert await guardian.exit_inputs(exit_scope) == ((orders, None), quote)
    assert all(event.is_set() for event in started.values())
    account.snapshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('cache', ['current', 'other-scope', 'older-source-time'])
async def test_exit_reuses_exact_executable_trigger_quote_with_time_to_send(exit_scope, cache):
    now = datetime.now(timezone.utc)
    query = N(scope='close')
    retained = N(query=N(scope='other') if cache == 'other-scope' else query, executable=True,
                 expires_at=utc_string(now+timedelta(seconds=3)), quotes=[N(contract_id='call', as_of=utc_string(now))])
    if cache == 'older-source-time':
        exit_scope.priced_quote_times = {'call': utc_string(now + timedelta(milliseconds=1))}
    replacement = N(executable=True, expires_at=retained.expires_at)
    ownership = N(as_of=utc_string(now), quality_reasons=[])
    exit_scope.market_evidence = retained
    market = N(snapshot=AsyncMock(return_value=replacement))
    guardian = OptionGuardian(N(), orders=N(protection_snapshot=AsyncMock(return_value=N(ownership=ownership))),
                             market=market, instance_id='guardian')
    with patch('src.risk_service.options_guardian.OptionMarketQuery', return_value=query):
        _, quote = await guardian.exit_inputs(exit_scope)
    assert quote is (retained if cache == 'current' else replacement)
    assert market.snapshot.await_count == (0 if cache == 'current' else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize('timing', ['before_orders_read', 'during_orders_read', 'snapshot_still_old'])
async def test_exit_refreshes_retained_price_when_bid_disappears(exit_scope, timing):
    now = datetime.now(timezone.utc)
    query = N(scope='close')
    quoted_at = utc_string(now - timedelta(milliseconds=50))
    afterwards = utc_string(now - timedelta(milliseconds=20))
    positive = N(contract_id='call', as_of=quoted_at, received_at=quoted_at, bid='1', ask='1.05',
                 bid_size=2, ask_size=2, quality='EXECUTABLE')
    empty = N(**{**vars(positive), 'bid':'0', 'bid_size':0, 'received_at':afterwards})
    streamed = N(**vars(empty), quote_at=quoted_at)
    prior = N(query=query, executable=True, expires_at=utc_string(now + timedelta(seconds=3)), quotes=[positive])
    snapshot = N(**{**vars(prior), 'quotes':[empty]})
    market = N(snapshot=AsyncMock(return_value=prior if timing == 'snapshot_still_old' else snapshot))
    exit_scope.market_evidence = prior

    async def read_orders(_):
        if timing == 'during_orders_read':
            await asyncio.sleep(0)
            runtime.latest_option_quotes['session'] = {'call': streamed}
        return N(ownership=N(as_of=utc_string(now), quality_reasons=[]))

    guardian = OptionGuardian(N(), orders=N(protection_snapshot=read_orders), market=market, instance_id='guardian')
    runtime = GuardianRuntime(guardian, None, None)
    guardian._runtime = runtime
    if timing != 'during_orders_read':
        runtime.latest_option_quotes['session'] = {'call': streamed}
    with patch('src.risk_service.options_guardian.OptionMarketQuery', return_value=query):
        if timing == 'snapshot_still_old':
            with pytest.raises(OptionDomainError, match='EXIT_BLOCKED_PRICE'):
                await guardian.exit_inputs(exit_scope)
            assert market.snapshot.await_count == 2
            return
        _, observed = await guardian.exit_inputs(exit_scope)
    assert observed is snapshot
    market.snapshot.assert_awaited_once()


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
async def test_slow_orders_refresh_cannot_expire_the_price_used_for_close(exit_scope):
    clock = [datetime.now(timezone.utc)]
    orders = lambda: N(ownership=N(as_of=utc_string(clock[0]), quality_reasons=[]))
    quote = lambda: N(executable=True, expires_at=utc_string(clock[0] + timedelta(seconds=3)))
    first_orders = orders()
    first_orders.ownership.as_of = utc_string(clock[0] - timedelta(seconds=6))
    early_quote = quote()
    async def read_orders(_):
        if read.await_count == 1:
            return first_orders
        clock[0] += timedelta(seconds=4)
        return orders()
    read = AsyncMock(side_effect=read_orders)
    market = AsyncMock(side_effect=lambda _: early_quote if market.await_count == 1 else quote())
    guardian = OptionGuardian(N(), orders=N(protection_snapshot=read), market=N(snapshot=market), instance_id='guardian')
    with patch('src.risk_service.options_guardian.OptionMarketQuery'), patch('src.risk_service.options_guardian.datetime') as dt:
        dt.now.side_effect = lambda _: clock[0]
        (_, _), result = await guardian.exit_inputs(exit_scope)
    assert result is not early_quote and market.await_count == 2 and read.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('matching,allow_reuse', [(False, True), (True, True), (True, False)])
async def test_reuse_only_fresh_scoped_native_orders_for_second_handoff(exit_scope, matching, allow_reuse):
    now = datetime.now(timezone.utc)
    query = N(context=exit_scope.session.execution_target, protection_session_id='session')
    observed = N(query=query if matching else N(protection_session_id='other'),
                 ownership=N(as_of=utc_string(now), quality_reasons=[]))
    exit_scope.orders_evidence = observed
    replacement = N(ownership=N(as_of=utc_string(now), quality_reasons=[]))
    read = AsyncMock(return_value=replacement)
    market = N(snapshot=AsyncMock(return_value=N(executable=True, expires_at=utc_string(now + timedelta(seconds=3)))))
    guardian = OptionGuardian(N(), orders=N(protection_snapshot=read), market=market, instance_id='guardian')
    with patch('src.risk_service.options_guardian.ProtectionOrdersQuery', return_value=query), patch('src.risk_service.options_guardian.OptionMarketQuery'):
        (actual, _), _ = await guardian.exit_inputs(exit_scope, reuse_observed_orders=allow_reuse)
    assert actual is (observed if matching and allow_reuse else replacement)
    assert read.await_count == (0 if matching and allow_reuse else 1)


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
    market = object()
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    command = close_command(target)
    details = N(close_authorization=object() if retained else None, spec=N(legs=[]),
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
@pytest.mark.parametrize('committed', [True, False])
async def test_failed_permit_freshness_rechecks_retained_authority_before_retry(exit_scope, committed):
    prior = N(close_authorization=None,session=exit_scope.session)
    current = N(close_authorization=object() if committed else None,session=exit_scope.session,spec=exit_scope.spec)
    exact = N(command=close_command(exit_scope.session.execution_target))
    repository = N(get=AsyncMock(side_effect=[prior,current]), authorize_close=AsyncMock(side_effect=[
        OptionDomainError('EXIT_BLOCKED_PRICE','Price expired at permit validation'), exact]))
    orders = N(submit_group=AsyncMock(return_value='receipt'))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(side_effect=[('first-orders','first-quote'),('second-orders','second-quote')])
    assert await guardian.close(prior) == 'receipt'
    assert guardian.exit_inputs.await_count == (1 if committed else 2)
    last = repository.authorize_close.await_args.kwargs
    assert (last['inputs'],last['market']) == ((None,None) if committed else ('second-orders','second-quote'))
    orders.submit_group.assert_awaited_once_with(exact.command)


@pytest.mark.asyncio
@pytest.mark.parametrize('same_scope,closing', [(False, False), (True, False), (True, True)])
async def test_observation_keeps_owned_fills_when_cached_account_head_is_another_generation(same_scope, closing):
    target = ExecutionTarget(account_id='synthetic', broker='IBKR', environment='PAPER',
        profile_id='paper', expected_generation=1)
    other = target if same_scope else target.model_copy(update=dict(expected_generation=2))
    details = N(session=N(execution_target=target, protection_session_id='session', round_id='round',
        plan_hash='hash', guardian_epoch=1), active_close_intent_id='close' if closing else None, exit_policy_override=None,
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
    client.sync_events.assert_not_awaited()
    assert client.protection_snapshot.await_count == (2 if same_scope and not closing else 1)
    assert account.observation.execution_target == other
    assert account.observation.as_of == 'unchanged-original-source-time'


@pytest.mark.asyncio
async def test_heartbeat_and_exit_renewal_persist_receipts_in_orders_sequence(exit_scope):
    state = exit_scope.session
    state.lease_expires_at = utc_string(datetime.now(timezone.utc) + timedelta(seconds=5))
    running, release = asyncio.Event(), asyncio.Event()
    receipts = []
    async def record(lease):
        receipts.append(lease)
        if lease == 'first':
            running.set()
            await release.wait()
        return exit_scope
    repository = N(record_lease=AsyncMock(side_effect=record))
    orders = N(renew_writer=AsyncMock(side_effect=['first','second']))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    heartbeat = asyncio.create_task(guardian.heartbeat(exit_scope))
    await asyncio.wait_for(running.wait(), 1)
    close_renewal = asyncio.create_task(guardian._renew_exit_writer(state))
    try:
        await asyncio.sleep(0)
        assert orders.renew_writer.await_count == 1
    finally:
        release.set()
        await asyncio.gather(heartbeat, close_renewal)
    assert receipts == ['first','second']


@pytest.fixture
def canceled_close(exit_scope):
    exit_scope.session.active_close_group_id = 'canceled'
    exit_scope.active_close_intent_id = 'user-close'
    exit_scope.close_authorization = N(replaces_group_id='older-group')
    return exit_scope


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['EXIT_BLOCKED_PRICE', 'ORDERS_EVIDENCE_STALE', 'QUOTE_EXPIRED'])
async def test_canceled_close_renews_before_reconciliation_and_reacquires_after_lock_wait(canceled_close, failure):
    scope, state = canceled_close, canceled_close.session
    state.lease_expires_at = utc_string(datetime.now(timezone.utc) + timedelta(seconds=2))
    renewed = N(**{**vars(scope), 'session': N(**{**vars(state),
        'lease_expires_at': utc_string(datetime.now(timezone.utc) + timedelta(seconds=30))})})
    receipt, lease, command = object(), object(), close_command(state.execution_target)
    repository = N(record_lease=AsyncMock(return_value=renewed), get=AsyncMock(return_value=renewed),
        authorize_replacement=AsyncMock(side_effect=[OptionDomainError(failure, 'expired in Risk'), N(command=command)]))
    async def reconcile(request):
        repository.record_lease.assert_awaited_once_with(lease)
        assert request.order_group_id == 'canceled' and request.guardian_epoch == 2
        return receipt
    orders = N(renew_writer=AsyncMock(return_value=lease), reconcile_replacement=AsyncMock(side_effect=reconcile),
        submit_group=AsyncMock(return_value='accepted'))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(side_effect=[('first-orders', 'first-bbo'), ('new-orders', 'new-bbo')])
    assert await guardian.replace_close(scope) == 'accepted'
    assert all(call.args == (renewed,) and call.kwargs == {'reuse_observed_orders': False}
               for call in guardian.exit_inputs.await_args_list)
    assert [call.args for call in repository.authorize_replacement.await_args_list] == [(receipt,), (receipt,)]
    assert repository.authorize_replacement.await_args.kwargs == dict(owner='guardian', epoch=2,
        market='new-bbo', inputs='new-orders')
    orders.reconcile_replacement.assert_awaited_once()
    orders.submit_group.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['committed', 'lease_moved', 'slot_moved', 'intent_moved', 'still_stale', 'lots_changed'])
async def test_canceled_close_rechecks_authority_and_stays_within_original_scope(canceled_close, outcome):
    before = canceled_close
    committed = N(replaces_group_id='canceled', permit=N(permit_id='retained'),
                  command=close_command(before.session.execution_target))
    state = N(**vars(before.session))
    if outcome == 'lease_moved':
        state.guardian_epoch += 1
    if outcome == 'slot_moved':
        state.active_close_group_id = 'other-group'
    latest = N(**{**vars(before), 'session': state,
        'active_close_intent_id': 'other-intent' if outcome == 'intent_moved' else before.active_close_intent_id,
        'close_authorization': committed if outcome == 'committed' else before.close_authorization})
    code = 'REPLACEMENT_EVIDENCE_CHANGED' if outcome == 'lots_changed' else 'EXIT_BLOCKED_PRICE'
    repository = N(get=AsyncMock(return_value=latest), close_permit=AsyncMock(),
        authorize_replacement=AsyncMock(side_effect=OptionDomainError(code, 'rejected')))
    orders = N(reconcile_replacement=AsyncMock(return_value=object()), submit_group=AsyncMock(return_value='accepted'))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(return_value=(object(), object()))
    if outcome == 'committed':
        assert await guardian.replace_close(before) == 'accepted'
        repository.close_permit.assert_awaited_once_with('user-close', 'retained', state.execution_target)
        orders.submit_group.assert_awaited_once_with(committed.command)
    else:
        expected = {'lease_moved': 'WRITER_FENCED', 'slot_moved': 'REPLACEMENT_SCOPE_CONFLICT',
                    'intent_moved': 'REPLACEMENT_SCOPE_CONFLICT'}.get(outcome, code)
        with pytest.raises(OptionDomainError, match=expected):
            await guardian.replace_close(before)
        orders.submit_group.assert_not_awaited()
    assert repository.get.await_count == (0 if outcome == 'lots_changed' else 1)
    assert repository.authorize_replacement.await_count == (2 if outcome == 'still_stale' else 1)
    orders.reconcile_replacement.assert_awaited_once()


@pytest.mark.asyncio
async def test_replacement_does_not_retry_a_failed_send_even_if_the_error_names_quote_expiry(canceled_close):
    command = close_command(canceled_close.session.execution_target)
    repository = N(get=AsyncMock(), authorize_replacement=AsyncMock(return_value=N(command=command)))
    orders = N(reconcile_replacement=AsyncMock(return_value=object()),
        submit_group=AsyncMock(side_effect=OptionDomainError('QUOTE_EXPIRED', 'send outcome uncertain')))
    guardian = OptionGuardian(repository, orders=orders, instance_id='guardian')
    guardian.exit_inputs = AsyncMock(return_value=(object(), object()))
    with pytest.raises(OptionDomainError, match='QUOTE_EXPIRED'):
        await guardian.replace_close(canceled_close)
    repository.get.assert_not_awaited()
    orders.reconcile_replacement.assert_awaited_once()
    orders.submit_group.assert_awaited_once_with(command)
