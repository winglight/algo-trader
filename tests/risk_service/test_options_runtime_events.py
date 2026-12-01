import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock
from dataclasses import replace

import pytest

from algo_trader_broker_sdk.options import BrokerOptionBinding
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.quote_bindings import frozen_quote_bindings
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
async def test_reconnection_and_explicit_control_retry_expired_writer_and_refresh_account():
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
        assert actor.sync_notified.await_args.kwargs['renew_fences'] is True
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
    original=N(session=N(guardian_owner='guardian',guardian_epoch=1,execution_target=object(),
        lease_expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1))))
    recovered=N(session=N(guardian_owner='guardian',guardian_epoch=2,
        execution_target=original.session.execution_target,
        lease_expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15))))
    actor.details['session']=original
    actor.guardian.heartbeat.side_effect=[ConnectionError('Orders temporarily unavailable'),recovered]
    async def track(details):actor.details['session']=details
    actor.track=AsyncMock(side_effect=track)
    await actor.renew('session')
    assert actor.guardian.heartbeat.await_count==1
    # No timer loop or synthetic clock advances the writer. A real quote or
    # financial notification coalesces into the existing per-session job.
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
            quotes.queue.put_nowait(N(canonical_id=leg.contract.contract_id, quote_at=utc_string(datetime.now(timezone.utc))))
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
