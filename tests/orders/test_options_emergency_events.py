import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.common.change_workers import notifying_sessions
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.emergency import OptionEmergencyRequest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.orders.options_emergency import OptionEmergencyService, change
from src.orders.options_emergency_runtime import EmergencyRuntime
from tests.orders.test_options_groups_mariadb import database, inputs, prepare
from tests.orders.test_options_journal_push import until
from tests.risk_service.test_options_runtime_events import Signals


@pytest.mark.asyncio
async def test_idle_emergency_only_replays_on_actual_sources_and_never_its_keepalive_output():
    signals = Signals()
    actor = EmergencyRuntime(N(), signals, object())
    actor.sync = AsyncMock()
    task = asyncio.create_task(actor.run())
    try:
        await until(lambda: signals.reads == 1)
        actor.sync.assert_awaited_once_with(None)
        signals.notify('options.account', 'account')
        signals.notify('orders.options.emergency.progress', 'account')
        await until(lambda: signals.reads == 3)
        assert actor.sync.await_count == 1
        for count, topic in enumerate(('orders.options.emergency.command', 'orders.options.facts',
                                      'orders.options.context', 'runner.options.context'), 2):
            signals.notify(topic, 'account')
            await until(lambda: actor.sync.await_count == count)
            actor.sync.assert_awaited_with({'account'})
        signals.notify('runtime.resync')
        await until(lambda: actor.sync.await_count == 6)
        actor.sync.assert_awaited_with(None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_emergency_keepalive_only_renews_fence_and_expiry_is_a_single_deadline():
    state = N(lease=N(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15)), guardian_epoch=1))
    service = N(heartbeat=AsyncMock(return_value=state), advance=AsyncMock(),
                market=N(snapshot=AsyncMock()), terminal=N(account=N(snapshot=AsyncMock())))
    actor = EmergencyRuntime(service, None, None)
    actor.states['session'] = state
    actor.track, actor.enqueue = AsyncMock(), Mock()
    await asyncio.gather(actor.renew('session'), actor.renew('session'))
    actor.enqueue.assert_not_called()
    service.advance.assert_not_awaited()
    service.market.snapshot.assert_not_awaited()
    service.terminal.account.snapshot.assert_not_awaited()
    deadline = datetime.now(timezone.utc)+timedelta(milliseconds=10)
    actor.schedule('session', 'command_expiry', deadline)
    await until(lambda: actor.enqueue.call_count == 1)
    actor.schedule('session', 'command_expiry', deadline)
    for _ in range(20):
        await asyncio.sleep(0)
    actor.enqueue.assert_called_once_with('session')


@pytest.mark.asyncio
async def test_emergency_subscribes_to_actual_residual_only_and_stops_while_order_is_working():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='a', profile_id='p', expected_generation=1)
    spec, _ = inputs(target)
    details = N(spec=spec, requested_groups=None, close_authorization=None, orders_evidence=None,
        session=N(actual_legs=[N(leg_id=spec.legs[0].leg_id, signed_contracts=1)]))
    state = N(phase='ACTIVE', request=N(command_id='takeover'), resource_version=1, details=details,
        lease=N(protection_session_id='session', expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=15))))
    actor = EmergencyRuntime(N(), None, None)
    subscribed = []
    async def watch(identity, selected):
        subscribed.append(selected)
        await asyncio.Event().wait()
    actor.watch = watch
    try:
        await actor.track(state)
        await until(lambda: bool(subscribed))
        assert [leg.leg_id for leg in subscribed[0].legs] == [spec.legs[0].leg_id]
        assert [binding.leg_id for binding in subscribed[0].bindings] == [spec.legs[0].leg_id]
        assert spec == details.spec and len(spec.legs) == 2
        details.orders_evidence = N(groups=[N(order_group=N(status='SUBMITTED'))])
        await actor.track(state)
        assert not actor.monitors
        details.orders_evidence = None
        details.close_authorization = N(command=N(expires_at=utc_string(datetime.now(timezone.utc)+timedelta(seconds=3))))
        await actor.track(state)
        assert not actor.monitors and len(subscribed) == 1
        await actor.track(N(phase='ACTIVE', request=state.request, resource_version=0, lease=state.lease))
        assert actor.states['session'] is state
    finally:
        await actor.drop('session')
        await asyncio.gather(*actor.tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_emergency_save_merges_only_lease_keepalive_and_rejects_financial_or_epoch_drift():
    async with database() as (repo, _, sessions, target):
        spec, command = inputs(target)
        await prepare(repo, sessions, spec, command)
        signals = Signals()
        repo.sessions = notifying_sessions(sessions, signals)
        groups = N(repository=repo, guard=N(guard=AsyncMock()))
        service = OptionEmergencyService(groups, ownership=None, terminal=None, collector=None, market=None)
        identity = command.order_group.protection_session_id
        async with sessions() as session:
            await session.execute('UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6) WHERE session_id=:id', {'id':identity})
        lease = await service.leases.get(target, identity)
        taken = await service.start(identity, OptionEmergencyRequest(context=target, command_id='takeover',
            expected_version=lease.resource_version, user_authorization=dict(subject_id='user', confirmation_id='explicit',
                confirmed_at=utc_string(datetime.now(timezone.utc))), audited_reason='isolated takeover test'))
        hints = []
        while not signals.queue.empty():
            hints.extend(signals.queue.get_nowait())
        assert any(topic == 'orders.options.emergency.command' for topic, _ in hints)
        renewed = await service.heartbeat(taken, force=True)
        assert renewed.resource_version > taken.resource_version and signals.queue.empty()
        saved = await service.save(taken, change(taken.details, health_reasons=['OBSERVATION_CHANGED']))
        assert saved.details.health_reasons == ['OBSERVATION_CHANGED']
        assert saved.lease == renewed.lease and saved.details.session.lease_expires_at == renewed.lease.expires_at
        with pytest.raises(OptionDomainError, match='VERSION_CONFLICT'):
            await service.save(taken, taken.details)
        async with sessions() as session:
            await session.execute('UPDATE option_writer_lease SET expires_at=UTC_TIMESTAMP(6) WHERE session_id=:id', {'id':identity})
        recovered = await service.heartbeat(saved, force=True)
        assert recovered.lease.guardian_epoch == saved.lease.guardian_epoch+1
        with pytest.raises(OptionDomainError, match='VERSION_CONFLICT'):
            await service.save(saved, saved.details)
