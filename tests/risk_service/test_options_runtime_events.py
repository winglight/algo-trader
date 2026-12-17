import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
from dataclasses import replace

import pytest

from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.quote_bindings import frozen_quote_bindings
from ati_shared_sdk.common.options.schedule import ny_date
from src.risk_service.options_exit_session import CloseWindow, ExitCalendar
from src.risk_service.options_runtime import GuardianRuntime
from tests.orders.test_options_journal_push import until
from tests.orders.test_options_groups_mariadb import inputs


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.reads = 0
    def notify(self, topic, subject='*'):
        self.queue.put_nowait([(topic, subject)])
    async def open(self):
        return self
    async def wait(self):
        self.reads += 1
        return await self.queue.get()


class Source:
    def __init__(self):
        self.queue, self.closed = asyncio.Queue(), False
    def __aiter__(self):
        return self
    async def __anext__(self):
        return await self.queue.get()
    async def aclose(self):
        self.closed = True


def runtime():
    guardian = N(instance_id='guardian', recover_once=AsyncMock(),
        repository=N(active=AsyncMock(return_value=[]), get=AsyncMock(), input_failure=AsyncMock(), evaluate=AsyncMock()),
        account=N(snapshot=AsyncMock()), market=N(snapshot=AsyncMock()), advance=AsyncMock(), heartbeat=AsyncMock())
    return GuardianRuntime(guardian, Signals(), object())


@pytest.mark.asyncio
@pytest.mark.parametrize('has_orders', [False, True])
async def test_committed_close_wakes_its_round_while_account_sync_is_busy(has_orders):
    actor = runtime()
    loaded = N(session=N(protection_session_id='requested-exit'), orders_evidence=object() if has_orders else None)

    async def track(details):
        actor.details[details.session.protection_session_id] = details

    actor.track = AsyncMock(side_effect=track)
    actor.enqueue = Mock()
    try:
        async with actor.sync_lock:
            actor.wake_exit(loaded)
            await until(lambda: actor.enqueue.call_count == 1)
        actor.track.assert_awaited_once_with(loaded)
        actor.enqueue.assert_called_once_with('requested-exit', observe=not has_orders)
        actor.guardian.repository.active.assert_not_awaited()
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_closed_exit_deadline_refreshes_calendar_only_until_window_opens():
    actor = runtime()
    target = object()
    details = N(session=N(execution_target=target, guardian_epoch=4))
    actor.details['session'] = details
    actor.guardian.exit_legs = Mock(return_value=['leg'])
    actor.guardian.require_exit_window = AsyncMock(side_effect=[
        OptionDomainError('EXIT_SESSION_UNAVAILABLE', 'No calendar yet'), None])
    actor.enqueue = Mock()
    await actor.deadline('session', 'exit_session')
    actor.enqueue.assert_not_called()
    actor.guardian.require_exit_window.assert_awaited_once_with(details, ['leg'], clear_wait=False)
    actor.guardian.repository.input_failure.assert_awaited_once_with('session', target,
        owner='guardian', epoch=4, reason='EXIT_SESSION_UNAVAILABLE')
    await actor.deadline('session', 'exit_session')
    actor.enqueue.assert_called_once_with('session', observe=True)
    await actor.close()


@pytest.mark.asyncio
async def test_owned_calendar_refresh_schedules_expiry_protection_before_any_exit_intent():
    actor = runtime()
    now = datetime.now(timezone.utc)
    due, cutoff = now + timedelta(minutes=12), now + timedelta(minutes=27)
    target = ExecutionTarget(account_id='account', broker='IBKR', environment='PAPER', profile_id='profile',
                             expected_generation=1)
    held = N(leg_id='long', contract=N(contract_id='held-call', expiry=ny_date(now)))
    unfilled = N(leg_id='short', contract=N(contract_id='unfilled-call', expiry=ny_date(now)))
    details = N(session=N(protection_session_id='session', execution_target=target,
        actual_legs=[N(leg_id='long', signed_contracts=1), N(leg_id='short', signed_contracts=0)]),
        spec=N(legs=[held, unfilled]), active_close_intent_id=None, health_reasons=[])
    actor.details['session'] = details
    actor.calendar_legs['session'] = [held]
    calendar = actor.guardian.exit_calendar = ExitCalendar(None)

    async def preload(scope, legs, *, now):
        assert legs == [held]
        calendar.windows[calendar._key(scope, legs, now)] = CloseWindow(
            now+timedelta(minutes=1), opens_at=now-timedelta(hours=1), closes_at=cutoff, protection_at=due)

    calendar.preload = AsyncMock(side_effect=preload)
    actor.schedule_calendar = Mock()
    actor.schedule = Mock()
    try:
        await actor.deadline('session', 'calendar_refresh')
        assert actor.schedule.call_args_list[0].args == ('session', 'expiry_exit', due)
        assert actor.schedule.call_args_list[1].args == ('session', 'expiry_cutoff', cutoff)
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_calendar_binding_refusal_waits_for_its_committed_source():
    actor = runtime()
    target = ExecutionTarget(account_id='account', broker='IBKR', environment='PAPER', profile_id='profile',
                             expected_generation=1)
    leg = N(leg_id='long', contract=N(contract_id='held-call', expiry=ny_date(datetime.now(timezone.utc))))
    details = N(session=N(protection_session_id='session', execution_target=target,
                          actual_legs=[N(leg_id='long', signed_contracts=1)]),
                spec=N(legs=[leg]), active_close_intent_id=None, health_reasons=[])
    actor.details['session'] = details
    actor.calendar_legs['session'] = [leg]
    calendar = actor.guardian.exit_calendar = ExitCalendar(None)
    stale = OptionDomainError('EXECUTION_TARGET_CHANGED', 'The native connection changed.')
    calendar.preload = AsyncMock(side_effect=[stale, None])
    actor.schedule = Mock()

    await actor.deadline('session', 'calendar_refresh')
    await actor.deadline('session', 'calendar_refresh')
    await actor.check_market_session('session')
    actor.market_source_changed({'another-account'})
    calendar.preload.assert_awaited_once()
    actor.schedule.assert_not_called()

    actor.market_source_changed({account_key(target)})
    assert 'session' not in actor.calendar_source_wait
    assert any(call.args[:2] == ('session', 'market_session') for call in actor.schedule.call_args_list)
    await actor.deadline('session', 'calendar_refresh')
    assert calendar.preload.await_count == 2
    assert calendar.preload.await_args.args[0].session.execution_target == target
    await actor.close()


@pytest.mark.asyncio
async def test_quote_binding_refusal_waits_for_the_same_account(monkeypatch):
    actor = runtime()
    target = ExecutionTarget(account_id='account', broker='IBKR', environment='PAPER', profile_id='profile',
                             expected_generation=1)
    spec = N(execution_target=target, entry_policy=N(underlying_trigger=None, closed_bar_trigger=None),
             exit_policy=N(rule=None))
    actor.details['session'] = N(session=N(execution_target=target, guardian_epoch=1), exit_policy_override=None)

    async def refused():
        await asyncio.sleep(0)
        raise OptionDomainError('EXECUTION_TARGET_CHANGED', 'The native connection changed.')
        yield

    market = Mock(side_effect=[refused(), Source()])
    monkeypatch.setattr('src.risk_service.options_runtime.plan_market_changes', market)
    try:
        actor.watch('session', spec)
        await until(lambda: 'session' in actor.quote_source_wait)
        actor.watch('session', spec)
        actor.market_source_changed({'another-account'})
        actor.watch('session', spec)
        assert market.call_count == 1

        actor.market_source_changed({account_key(target)})
        actor.watch('session', spec)
        await until(lambda: market.call_count == 2)
        assert market.call_args.args[1] is spec
    finally:
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('lane', ['price', 'renew'])
@pytest.mark.parametrize('epoch_changed', [True, False])
async def test_delayed_writer_failure_belongs_to_the_attempted_epoch(lane, epoch_changed):
    actor = runtime()
    target = object()
    entered, release = asyncio.Event(), asyncio.Event()
    def details(epoch):
        return N(active_close_intent_id=None, session=N(status='ARMED', execution_target=target,
            guardian_owner='guardian', guardian_epoch=epoch, lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15))))

    async def fail_after_update(attempted, **kwargs):
        assert attempted.session.guardian_epoch == 4
        entered.set()
        await release.wait()
        raise OptionDomainError('WRITER_FENCED', 'Observed by the original attempt.')

    actor.details['session'] = details(4)
    actor.enqueue = Mock()
    actor.has_quotes = Mock(return_value=True)
    if lane == 'price':
        actor.guardian.evaluate = fail_after_update
        actor.price_dirty.add('session')
        task = asyncio.create_task(actor.evaluate_prices('session'))
    else:
        actor.guardian.heartbeat = fail_after_update
        task = asyncio.create_task(actor.renew('session'))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        actor.details['session'] = details(5 if epoch_changed else 4)
    finally:
        release.set()
        await task
    if epoch_changed:
        actor.guardian.repository.input_failure.assert_not_awaited()
        actor.enqueue.assert_any_call('session', observe=True)
    else:
        actor.guardian.repository.input_failure.assert_awaited_once_with('session', target,
            owner='guardian', epoch=4, reason='WRITER_FENCED')
    await actor.close()


@pytest.mark.asyncio
async def test_reconciliation_failure_uses_writer_fetched_from_risk_repository():
    actor = runtime()
    target = object()
    actor.details['session'] = N(session=N(execution_target=target, guardian_epoch=4))
    current = N(session=N(execution_target=target, guardian_owner='guardian', guardian_epoch=5,
                         lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15))))
    actor.guardian.repository.get.return_value = current
    actor.guardian.advance.side_effect = OptionDomainError('ORDERS_EVIDENCE_STALE', 'Current evidence expired.')
    actor.pending['session'] = True
    await actor.process('session')
    actor.guardian.repository.input_failure.assert_awaited_once_with('session', target,
        owner='guardian', epoch=5, reason='ORDERS_EVIDENCE_STALE')
    await actor.close()


@pytest.mark.asyncio
async def test_reconnection_refreshes_writer_but_protection_commands_do_not_extend_healthy_leases():
    actor = runtime()
    actor.sync_notified = AsyncMock(return_value=True)
    task = asyncio.create_task(actor.changes())
    try:
        await until(lambda: actor.sync_notified.await_count == 1)
        assert actor.sync_notified.await_args.kwargs['renew_fences'] is True
        actor.signals.notify('runner.options.context', 'original-account')
        await until(lambda: actor.sync_notified.await_count == 2)
        call = actor.sync_notified.await_args
        assert call.args == ({'original-account'},)
        assert call.kwargs['renew_fences'] and call.kwargs['refresh']
        actor.signals.notify('risk.options.command', 'original-account')
        await until(lambda: actor.sync_notified.await_count == 3)
        assert actor.sync_notified.await_args.args == ({'original-account'},)
        assert actor.sync_notified.await_args.kwargs['renew_fences'] is False
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
async def test_idle_guardian_does_not_scan_and_ignores_its_own_state_output():
    actor = runtime()
    task = asyncio.create_task(actor.changes())
    try:
        await asyncio.wait_for(actor.ready.wait(), 1)
        for _ in range(20):
            await asyncio.sleep(0)
        actor.guardian.repository.active.assert_awaited_once_with(after='', account_keys=None)
        actor.guardian.account.snapshot.assert_not_awaited()
        actor.signals.notify('risk.options.state', 'account')
        await until(lambda: actor.signals.reads == 2)
        assert actor.guardian.repository.active.await_count == 1
        actor.signals.notify('orders.options.state', 'account')
        await until(lambda: actor.guardian.repository.active.await_count == 2)
        actor.guardian.repository.active.assert_awaited_with(after='', account_keys={'account'})
        actor.guardian.account.snapshot.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
async def test_guardian_recovers_after_startup_read_failure_without_a_new_trade_event():
    actor = runtime()
    actor.guardian.repository.active.side_effect = [ConnectionError('startup storage unavailable'), []]
    task = asyncio.create_task(actor.changes())
    try:
        await asyncio.wait_for(actor.ready.wait(), 2)
        assert actor.guardian.repository.active.await_count == 2
        assert actor.guardian.recover_once.await_count == 2
        assert actor.transport_ready
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
async def test_actual_account_source_notification_is_kept_separate_from_quote_omission():
    actor = runtime()
    actor.sync_notified = AsyncMock(return_value=True)
    task = asyncio.create_task(actor.changes())
    try:
        await until(lambda: actor.sync_notified.await_count == 1)
        actor.signals.notify('options.account', 'account-key')
        await until(lambda: actor.sync_notified.await_count == 2)
        assert actor.sync_notified.await_args.kwargs['account_changed'] is True
        actor.signals.notify('orders.options.state', 'account-key')
        await until(lambda: actor.sync_notified.await_count == 3)
        assert actor.sync_notified.await_args.kwargs['account_changed'] is False
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('age_ms,triggered', [(470, True), (3470, False)])
async def test_armed_price_trigger_does_not_wait_for_orders_or_use_expired_book(age_ms, triggered):
    from ati_shared_sdk.common.options.protection import evaluate_protection
    from tests.risk_service.test_options_trigger_authority import scenario
    at, details, market = scenario()
    details.active_close_intent_id = None
    details.exit_policy_override = details.spec.exit_policy.model_copy(update={
        'initial_stop_value':'-10','take_profit_value':'0.5','rule':None,'trailing_enabled':False,
    })
    details.session.status = 'ARMED'
    details.session.guardian_owner, details.session.guardian_epoch = 'guardian', 1
    details.session.lease_expires_at = utc_string(at + timedelta(seconds=30))
    details.session.resource_version = 1
    actor = runtime()
    actor.details['session'] = details
    actor.has_quotes = Mock(return_value=True)
    actor.guardian.repository.get.return_value = details
    observing, release, evaluated = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def observe(*args, **kwargs):
        observing.set()
        await release.wait()
    actor.guardian.advance.side_effect = observe
    async def evaluate(position, *, observation_only, armed_only):
        assert observation_only and armed_only and not release.is_set()
        decision, value, _, reasons = evaluate_protection(position, market,
            now=at + timedelta(milliseconds=age_ms), observation_only=observation_only)
        assert (decision.action == 'CLOSE') is triggered
        assert (value is not None) is triggered
        assert ('MARKET_DATA_UNAVAILABLE' in reasons) is (not triggered)
        evaluated.set()
        return N(session=N(resource_version=2), active_close_intent_id='native-intent' if triggered else None)
    actor.guardian.evaluate = AsyncMock(side_effect=evaluate)
    actor.pending['session'] = True
    observation = asyncio.create_task(actor.process('session'))
    actor.jobs['session'] = observation
    try:
        await asyncio.wait_for(observing.wait(), 1)
        actor.quote_changed('session')
        await asyncio.wait_for(evaluated.wait(), 1)
        await until(lambda: not actor.price_tasks)
        assert ('session' in actor.pending) is triggered
        assert actor.details['session'].active_close_intent_id == ('native-intent' if triggered else None)
        actor.guardian.heartbeat.assert_not_awaited()
    finally:
        observation.cancel()
        release.set()
        await asyncio.gather(observation, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
async def test_armed_quote_burst_coalesces_and_drop_cancels_its_reader():
    actor = runtime()
    details = N(session=N(status='ARMED',guardian_owner='guardian',
        lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=30))),active_close_intent_id=None)
    actor.details['session'] = details
    actor.has_quotes = Mock(return_value=True)
    first, second = asyncio.Event(), asyncio.Event()
    async def evaluate(*args, **kwargs):
        if actor.guardian.evaluate.await_count == 1:
            await first.wait()
            return details
        await second.wait()
    actor.guardian.evaluate = AsyncMock(side_effect=evaluate)
    try:
        actor.quote_changed('session')
        await until(lambda: actor.guardian.evaluate.await_count == 1)
        for _ in range(100):
            actor.quote_changed('session')
        assert len(actor.price_tasks)==1 and actor.price_dirty=={'session'}
        first.set()
        await until(lambda: actor.guardian.evaluate.await_count == 2)
        await actor.drop('session')
        assert not actor.price_tasks and not actor.price_dirty
        actor.guardian.advance.assert_not_awaited()
    finally:
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('status,intent', [('EXIT_WORKING','original-partial-close'), ('RECOVERING',None)])
async def test_trigger_checks_current_state_after_a_concurrent_reduction_or_recovery(status, intent):
    from contextlib import asynccontextmanager
    from src.risk_service.options_protection import OptionProtectionRepository
    from tests.risk_service.test_options_trigger_authority import scenario
    _, old, market = scenario()
    target = old.session.execution_target
    current = N(session=N(status=status), active_close_intent_id=intent, close_reason='USER', orders_evidence=None)
    @asynccontextmanager
    async def transaction():
        yield object()
    repository = OptionProtectionRepository(N(sessions=transaction,_lock=AsyncMock(return_value={})))
    repository._read = AsyncMock(return_value=current)
    repository._writer, repository._save = AsyncMock(), AsyncMock()
    assert await repository.evaluate('session', target, owner='guardian', epoch=1, market=market,
        observation_only=True, armed_only=True) is current
    repository._writer.assert_awaited_once()
    repository._save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('failed', [False, True])
async def test_independent_account_refresh_preserves_success_or_explicit_failure_in_the_input_queue(failed):
    actor = runtime()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='fixture', expected_generation=1)
    actor.details['session'] = N(session=N(execution_target=target))
    if failed:
        actor.guardian.account.snapshot.side_effect = OptionDomainError('ACCOUNT_SNAPSHOT_STALE', 'Synthetic failure')
    actor.refresh(target)
    async with asyncio.timeout(1):
        await until(lambda: not actor.refreshes)
    actor.guardian.account.snapshot.assert_awaited_once_with(target, refresh=True)
    assert actor.account_pending['session'] is (not failed)
    actor.enqueue('session', observe=False)
    assert actor.account_pending['session'] is (not failed), 'A later quote omission cannot erase the explicit Account outcome.'
    await actor.close()


@pytest.mark.asyncio
async def test_projection_failure_retries_with_backoff_and_resumes_event_driven_observation():
    actor = runtime()
    actor.guardian.repository.active.side_effect = ConnectionError('projection database unavailable')
    task = asyncio.create_task(actor.changes())
    try:
        await until(lambda: actor.guardian.repository.active.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert actor.guardian.repository.active.await_count == 1 and not actor.ready.is_set()
        actor.guardian.repository.active.side_effect = None
        await asyncio.wait_for(actor.ready.wait(), 2)
        await until(lambda: actor.signals.reads == 1)
        assert actor.guardian.repository.active.await_count == 2
        actor.signals.notify('orders.options.state', 'current-account')
        await until(lambda: actor.guardian.repository.active.await_count == 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await actor.close()


@pytest.mark.asyncio
async def test_ordinary_lease_keepalive_never_collects_orders_positions_or_market():
    actor = runtime()
    details = N(session=N(guardian_owner='guardian', guardian_epoch=1, lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15)),
                          execution_target=object()))
    actor.details['session'] = details
    actor.guardian.heartbeat.return_value = details
    actor.track = AsyncMock()
    actor.enqueue = Mock()
    await actor.renew('session')
    actor.guardian.heartbeat.assert_awaited_once_with(details)
    actor.guardian.repository.get.assert_not_awaited()
    actor.guardian.account.snapshot.assert_not_awaited()
    actor.guardian.market.snapshot.assert_not_awaited()
    actor.enqueue.assert_not_called()
    await actor.close()


@pytest.mark.asyncio
async def test_old_expiry_callback_does_not_renew_again_after_due_keepalive():
    actor = runtime()
    now = datetime.now(timezone.utc)
    entered, release = asyncio.Event(), asyncio.Event()
    original = N(session=N(guardian_owner='guardian', guardian_epoch=1,
        lease_expires_at=utc_string(now + timedelta(seconds=4))))
    renewed = N(session=N(guardian_owner='guardian', guardian_epoch=1,
        lease_expires_at=utc_string(now + timedelta(seconds=15))))
    actor.details['session'] = original

    async def heartbeat(details):
        assert details is original
        entered.set()
        await release.wait()
        return renewed

    async def track(details):
        actor.details['session'] = details

    actor.guardian.heartbeat.side_effect = heartbeat
    actor.track = AsyncMock(side_effect=track)
    keepalive = asyncio.create_task(actor.deadline('session', 'lease_renewal'))
    await asyncio.wait_for(entered.wait(), 1)
    expiry = asyncio.create_task(actor.deadline('session', 'lease_expiry'))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(keepalive, expiry)

    actor.guardian.heartbeat.assert_awaited_once_with(original)
    assert actor.details['session'] is renewed
    await actor.close()


@pytest.mark.asyncio
async def test_incomplete_quotes_do_not_enqueue_protection_and_expiry_is_reported_once():
    actor = runtime()
    actor.details['session'] = N(session=N(execution_target=object(), guardian_epoch=1),
        active_close_intent_id=None, managed_leg_exits=False)
    actor.has_quotes = Mock(return_value=False)
    actor.enqueue = Mock()

    for _ in range(20):
        actor.quote_changed('session')
        await actor.deadline('session', 'quote_expiry')

    actor.enqueue.assert_not_called()
    actor.guardian.repository.input_failure.assert_awaited_once()
    await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('close_intent,managed', [('close', False), (None, True)])
async def test_incomplete_plan_quotes_still_wake_exits_using_only_a_subset(close_intent, managed):
    actor = runtime()
    actor.details['session'] = N(session=N(), active_close_intent_id=close_intent, managed_leg_exits=managed)
    actor.has_quotes = Mock(return_value=False)
    actor.enqueue = Mock()
    actor.quote_changed('session')
    actor.enqueue.assert_called_once_with('session')
    await actor.close()


@pytest.mark.asyncio
async def test_replayed_and_older_quotes_do_not_wake_guardian_but_same_clock_changes_do(monkeypatch):
    actor = runtime()
    actor.details['session'] = N(overnight_approval=None)
    actor.quote_times['session'] = {}
    actor.has_quotes = Mock(return_value=True)
    actor.quote_changed = Mock()
    actor.schedule = Mock()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account',
        profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    source = Source()
    monkeypatch.setattr('src.risk_service.options_runtime.plan_market_changes', lambda *args, **kwargs: source)
    now = datetime.now(timezone.utc)
    quote = N(canonical_id=spec.legs[0].contract.contract_id, quote_at=utc_string(now),
              received_at=utc_string(now), bid='1')
    duplicate = N(**vars(quote))
    older = N(**{**vars(quote), 'quote_at': utc_string(now - timedelta(seconds=1))})
    updated = N(**{**vars(quote), 'bid': '2'})
    actor.spawn(actor._watch('session', spec, False))
    try:
        for value in (quote, duplicate, older, updated):
            source.queue.put_nowait(('OPTION', value))
        await until(lambda: source.queue.empty())
        assert actor.quote_changed.call_count == actor.schedule.call_count == 2
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_emergency_completion_recovers_writer_even_when_cached_lease_looks_unexpired():
    actor = runtime()
    original = N(session=N(guardian_owner='guardian', guardian_epoch=1,
        lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=10))))
    recovered = N(session=N(guardian_owner='guardian', guardian_epoch=3))
    actor.details['session'] = original
    actor.guardian.heartbeat.return_value = recovered
    actor.track, actor.enqueue = AsyncMock(), Mock()
    await actor.renew('session')
    actor.enqueue.assert_called_once_with('session', observe=True)
    await actor.close()


@pytest.mark.asyncio
async def test_actual_source_event_recovers_after_dependency_outlasts_both_lease_deadlines():
    actor=runtime()
    original=N(active_close_intent_id=None, session=N(guardian_owner='guardian',guardian_epoch=1,execution_target=object(),
        actual_legs=(), lease_expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1))))
    recovered=N(session=N(guardian_owner='guardian',guardian_epoch=2,
        execution_target=original.session.execution_target,
        lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15))))
    actor.details['session']=original
    actor.guardian.heartbeat.side_effect=[ConnectionError('Orders temporarily unavailable'),recovered]
    async def track(details):actor.details['session']=details
    actor.track=AsyncMock(side_effect=track)
    await actor.renew('session')
    assert actor.guardian.heartbeat.await_count==1
    # This unexposed session still waits for a committed source event.
    assert ('session', 'lease_recovery') not in actor.timers
    actor.guardian.repository.get.side_effect=[original,recovered,recovered]
    actor.pending['session']=True
    await actor.process('session')
    assert actor.guardian.heartbeat.await_count==2
    actor.guardian.advance.assert_awaited_once_with(recovered,refresh_account=False,
        observe=True,observation_only=True,account_observed=None)
    actor.guardian.account.snapshot.assert_not_awaited()
    actor.guardian.market.snapshot.assert_not_awaited()
    await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('orders_recovers', [True, False])
async def test_expired_exposed_writer_retries_without_a_new_quote(monkeypatch, orders_recovers):
    from src.risk_service import options_runtime

    monkeypatch.setattr(options_runtime, 'LEASE_RECOVERY_DELAYS', (.01, .02))
    actor = runtime()
    now = datetime.now(timezone.utc)
    target = object()
    original = N(active_close_intent_id=None, session=N(
        guardian_owner='guardian', guardian_epoch=1, execution_target=target,
        actual_legs=[N(signed_contracts=1)], lease_expires_at=utc_string(now - timedelta(seconds=1))))
    recovered = N(active_close_intent_id=None, session=N(
        guardian_owner='guardian', guardian_epoch=2, execution_target=target,
        actual_legs=original.session.actual_legs, lease_expires_at=utc_string(now + timedelta(seconds=15))))
    unavailable = OptionDomainError('ORDERS_CONTROL_TRANSPORT_UNAVAILABLE', 'Orders is temporarily unavailable.')
    actor.guardian.heartbeat.side_effect = [unavailable, recovered] if orders_recovers else [unavailable] * 3
    actor.details['session'] = original

    async def track(details):
        actor.details['session'] = details

    actor.track = AsyncMock(side_effect=track)
    actor.enqueue = Mock()
    try:
        await actor.deadline('session', 'lease_expiry')
        if orders_recovers:
            await until(lambda: actor.details['session'] is recovered)
            assert actor.guardian.heartbeat.await_count == 2
            actor.enqueue.assert_called_once_with('session', observe=True)
            assert 'session' not in actor.lease_retries
        else:
            await until(lambda: actor.guardian.heartbeat.await_count == 3 and not actor.tasks)
            actor.enqueue.assert_not_called()
        assert ('session', 'lease_recovery') not in actor.timers
        actor.guardian.repository.get.assert_not_awaited()
        actor.guardian.account.snapshot.assert_not_awaited()
        actor.guardian.market.snapshot.assert_not_awaited()
    finally:
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("new_version", [7, 8])
async def test_delayed_observation_preserves_next_writer_renewal(new_version):
    actor = runtime()
    actor.watch = Mock()
    actor.renew = AsyncMock()
    now = datetime.now(timezone.utc)
    state = N(protection_session_id="session", guardian_owner="guardian", guardian_epoch=5,
              resource_version=7, status="ARMED", lease_expires_at=utc_string(now + timedelta(seconds=4)))
    old = N(session=state, spec=N(exit_policy=N(due_at=utc_string(now + timedelta(minutes=5)))),
            effective_due_at=None, overnight_approval=None, entry_authorization=None, close_authorization=None)
    new = N(**{**vars(old), "session": N(**{**vars(state), "resource_version": new_version,
            "lease_expires_at": utc_string(now + timedelta(seconds=15))})})
    try:
        await actor.track(old)
        await until(lambda: actor.renew.await_count == 1)
        await actor.track(new)
        renewal = actor.timers["session", "lease_renewal"][1]
        expiry = actor.timers["session", "lease_expiry"][1]
        # A slower database observation had already read the previous lease.
        await actor.track(old)
        assert not renewal.cancelled() and not expiry.cancelled()
        assert actor.details["session"] is new
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_deadline_is_scheduled_once_and_never_polls_quote_or_account():
    actor = runtime()
    actor.details['session'] = N(session=N(execution_target=object(), guardian_epoch=1))
    actor.enqueue = Mock()
    due = datetime.now(timezone.utc)+timedelta(milliseconds=20)
    actor.schedule('session', 'due', due)
    await until(lambda: actor.guardian.repository.evaluate.await_count == 1)
    actor.schedule('session', 'due', due)
    await asyncio.sleep(0.03)
    assert actor.guardian.repository.evaluate.await_count == 1
    actor.guardian.repository.evaluate.assert_awaited_once_with('session', actor.details['session'].session.execution_target,
        owner='guardian', epoch=1, time_only=True)
    actor.guardian.account.snapshot.assert_not_awaited()
    actor.guardian.market.snapshot.assert_not_awaited()
    await actor.close()


@pytest.mark.asyncio
async def test_expired_quote_burst_cannot_flood_database_while_one_failure_is_waiting():
    actor = runtime()
    actor.details['session'] = N(session=N(execution_target=object(), guardian_epoch=1))
    actor.has_quotes = Mock(return_value=False)
    started, release = asyncio.Event(), asyncio.Event()
    async def blocked(*args, **kwargs):
        started.set()
        await release.wait()
    actor.guardian.repository.input_failure.side_effect = blocked
    try:
        now = datetime.now(timezone.utc)
        actor.schedule('session', 'quote_expiry', now-timedelta(seconds=1))
        await asyncio.wait_for(started.wait(), 1)
        for tick in range(200):
            actor.schedule('session', 'quote_expiry', now-timedelta(microseconds=tick))
            await asyncio.sleep(0)
        assert actor.guardian.repository.input_failure.await_count == 1
        assert len(actor.quote_deadlines) == 1
        assert len([t for t in actor.fired if t[:2] == ('session', 'quote_expiry')]) == 1
        release.set()
        await until(lambda: not actor.quote_deadlines)
        actor.has_quotes.return_value = True
        actor.schedule('session', 'quote_expiry', datetime.now(timezone.utc))
        await until(lambda: not actor.timers and not actor.quote_deadlines)
        assert actor.guardian.repository.input_failure.await_count == 1, 'New source quotes supersede the expired condition.'
        actor.guardian.account.snapshot.assert_not_awaited()
        actor.guardian.market.snapshot.assert_not_awaited()
    finally:
        release.set()
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('model', [False, True])
async def test_protection_subscribes_each_native_leg_and_waits_for_required_spot(model):
    actor = runtime()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    quotes, spot = Source(), Source()
    bindings = [BrokerOptionBinding(adapter_id='fixture', adapter_version='1', environment='paper', account_scope=target.account_id,
        canonical_id=leg.contract.contract_id, broker_contract_id=frozen.provider_contract_id, local_symbol=frozen.local_symbol,
        exchange=frozen.exchange, qualified_at=utc_string(datetime.now(timezone.utc)), metadata_version='1')
        for leg, frozen in zip(spec.legs, spec.bindings)]
    actor.guardian.market = N(resolve=AsyncMock(return_value=N(results=[N(canonical_id=b.canonical_id, binding=b, status='EXACT') for b in bindings])),
        capabilities=AsyncMock(return_value={'feeds':['INDICATIVE'], 'default_feed':'INDICATIVE'}),
        stream_quotes=AsyncMock(return_value=quotes), stream_underlying_quotes=AsyncMock(return_value=spot), snapshot=AsyncMock())
    actor.watch('session', spec, model=model)
    try:
        await until(lambda: actor.guardian.market.stream_quotes.await_count == 1)
        for leg in spec.legs:
            instant = utc_string(datetime.now(timezone.utc))
            quotes.queue.put_nowait(N(canonical_id=leg.contract.contract_id, quote_at=instant, received_at=instant))
        if model:
            await until(lambda: len(actor.quote_times['session']) == len(spec.legs))
            assert not actor.has_quotes('session')
            spot.queue.put_nowait(N(as_of=utc_string(datetime.now(timezone.utc))))
        await until(lambda: actor.has_quotes('session'))
        assert actor.has_quotes('session')
        actor.guardian.account.snapshot.assert_not_awaited()
        actor.guardian.market.snapshot.assert_not_awaited()
        await actor.drop('session')
        assert quotes.closed and (spot.closed if model else True)
        assert not actor.watchers and not actor.specs
    finally:
        await actor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', ['account_scope', 'environment', 'canonical_id', 'broker_contract_id', 'duplicate'])
async def test_quote_qualification_cannot_change_frozen_account_or_contract(changed):
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    spec, _ = inputs(target)
    bindings = [BrokerOptionBinding(adapter_id='fixture', adapter_version='1', environment='paper', account_scope=target.account_id,
        canonical_id=leg.contract.contract_id, broker_contract_id=frozen.provider_contract_id, local_symbol=frozen.local_symbol,
        exchange=frozen.exchange, qualified_at=utc_string(datetime.now(timezone.utc)), metadata_version='1')
        for leg, frozen in zip(spec.legs, spec.bindings)]
    values = [N(canonical_id=b.canonical_id, binding=b, status='EXACT') for b in bindings]
    replacement = {'account_scope': 'other', 'environment': 'live', 'canonical_id': bindings[-1].canonical_id,
                   'broker_contract_id': 'other'}
    if changed == 'duplicate':
        values[-1] = values[0]
    else:
        values[0].binding = replace(bindings[0], **{changed: replacement[changed]})
    market = N(resolve=AsyncMock(return_value=N(results=values)))
    with pytest.raises(OptionDomainError):
        await frozen_quote_bindings(market, spec)


@pytest.mark.asyncio
async def test_financial_events_coalesce_account_collection_and_never_refresh_on_its_own_result():
    actor = runtime()
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    actor.details['active'] = N(session=N(execution_target=target), health_reasons=[])
    started, release = asyncio.Event(), asyncio.Event()
    async def collect(*args, **kwargs):
        started.set()
        await release.wait()
    actor.guardian.account.snapshot.side_effect = collect
    try:
        actor.refresh(target)
        await asyncio.wait_for(started.wait(), 1)
        for _ in range(20):
            actor.refresh(target)
        assert actor.guardian.account.snapshot.await_count == 1
        release.set()
        await until(lambda: not actor.refreshes)
        assert actor.guardian.account.snapshot.await_count == 2
        for _ in range(20):
            await asyncio.sleep(0)
        assert actor.guardian.account.snapshot.await_count == 2
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_closed_market_pauses_guardian_and_native_facts_still_wake_it():
    actor = runtime()
    now = datetime.now(timezone.utc)
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account', profile_id='profile', expected_generation=1)
    from ati_shared_sdk.common.options.account_evidence import account_key
    identity = 'held'
    state = N(protection_session_id=identity, execution_target=target, guardian_epoch=4,
              guardian_owner='guardian', lease_expires_at=utc_string(now+timedelta(minutes=2)),
              status='EXIT_WORKING', resource_version=5, actual_legs=[])
    legs = [N(contract=N(contract_id='contract', expiry=ny_date(now+timedelta(days=7))))]
    policy = N(overnight='FORBID', due_at=utc_string(now+timedelta(hours=2)))
    spec = N(legs=legs, exit_policy=policy)
    details = N(session=state, spec=spec, health_reasons=[], entry_authorization=None, close_authorization=None,
                active_close_intent_id='original-close', overnight_approval=None, effective_due_at=None,
                exit_policy_override=None)
    calendar = ExitCalendar(None)
    actor.guardian.exit_calendar = calendar
    actor.guardian.repository.active.return_value = [details]
    actor.guardian.repository.get.return_value = details
    actor.watch = Mock()
    opening = now+timedelta(minutes=30)
    closing = now+timedelta(hours=7)
    key = calendar._key(details, legs, now)
    calendar.windows[key] = CloseWindow(now+timedelta(seconds=15),
                                       market_opens_at=opening, market_closes_at=closing)
    try:
        await actor.sync(renew_fences=True, refresh=True, review_changed=True)
        await until(lambda: identity in actor.market_paused)
        assert actor.timers[(identity, 'market_session')][0] == opening
        assert set(actor.timers) == {(identity, 'market_session')}
        await actor.sync(renew_fences=True, refresh=True, account_changed=True)
        actor.quote_changed(identity)
        await actor.deadline(identity, 'lease_renewal')
        await actor.process(identity)
        actor.watch.assert_not_called()
        actor.guardian.heartbeat.assert_not_awaited()
        actor.guardian.advance.assert_not_awaited()
        actor.guardian.account.snapshot.assert_not_awaited()

        await actor.sync(financial_keys={account_key(target)})
        await actor.process(identity)
        actor.guardian.advance.assert_awaited_once_with(details, refresh_account=False, observe=True,
            observation_only=True, account_observed=None, market_closed=True)
        actor.guardian.heartbeat.assert_not_awaited()

        calendar.windows[key] = CloseWindow(now+timedelta(seconds=15),
                                           market_opens_at=now-timedelta(seconds=1), market_closes_at=closing)
        await actor.check_market_session(identity)
        assert identity not in actor.market_paused
        actor.watch.assert_called_once_with(identity, spec, model=False)
        assert (identity, 'lease_renewal') in actor.timers
        assert actor.timers[(identity, 'market_session')][0] == closing
    finally:
        await actor.close()


@pytest.mark.asyncio
async def test_market_close_wakes_expiring_exit_while_market_work_is_paused():
    actor = runtime()
    now = datetime.now(timezone.utc)
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='account',
                             profile_id='profile', expected_generation=1)
    state = N(protection_session_id='held', execution_target=target, guardian_epoch=4, guardian_owner='guardian',
              resource_version=5, status='EXIT_REQUESTED', lease_expires_at=utc_string(now+timedelta(minutes=2)),
              actual_legs=[N(leg_id='L1', signed_contracts=1)])
    legs = [N(leg_id='L1', contract=N(contract_id='contract', expiry=ny_date(now+timedelta(days=7))))]
    details = N(session=state, spec=N(legs=legs, exit_policy=N(overnight='DENY', due_at=utc_string(now))),
                active_close_intent_id='old-exit', intraday_close_requested_at=None, exit_policy_override=None,
                effective_due_at=None, health_reasons=[], entry_authorization=None, close_authorization=None)
    calendar = actor.guardian.exit_calendar = ExitCalendar(None)
    calendar.windows[calendar._key(details, legs, now)] = CloseWindow(now+timedelta(minutes=1),
        market_closes_at=now-timedelta(seconds=1))
    actor.details['held'] = details
    actor.guardian.repository.get.return_value = details
    try:
        await actor.check_market_session('held')
        assert 'held' in actor.market_paused
        await actor.process('held')
        actor.guardian.advance.assert_awaited_once_with(details, refresh_account=False, observe=True,
            observation_only=True, account_observed=None, market_closed=True)
        actor.guardian.market.snapshot.assert_not_awaited()
    finally:
        await actor.close()
