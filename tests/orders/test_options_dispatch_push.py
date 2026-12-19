import asyncio
from contextlib import asynccontextmanager
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from src.orders.options_group_service import OptionGroupService
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.canonical import utc_string
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
@pytest.mark.parametrize('action,reservation_id,attempts', [
    ('OPEN', None, None), ('OPEN', 'reserved', 0), ('OPEN', 'reserved', 1),
    ('CLOSE', None, 0), ('CLOSE', None, 1),
])
async def test_begin_counts_attempts_only_when_the_limit_applies(monkeypatch, action, reservation_id, attempts):
    from src.orders import options_dispatch

    session = N(execute=AsyncMock())

    @asynccontextmanager
    async def sessions():
        yield session

    target = N(account_id='account', broker='IBKR', environment='PAPER')
    group = N(action=action, reservation_id=reservation_id, execution_target=target,
              order_group_id='group', intent_id='intent')
    command = N(order_group=group, payload_hash='command')
    state = dict(group_id='group', status='PENDING', admission_phase='PENDING', resource_version=3,
                 frozen_spec={'order_policy': {'max_attempts': 1}})
    account = object()
    lock = AsyncMock(return_value=account)
    event = AsyncMock()
    monkeypatch.setattr(options_dispatch, 'lock_account', lock)
    monkeypatch.setattr(options_dispatch, 'group_event', event)
    reads = []

    async def read(_session, sql, params):
        reads.append(sql)
        if 'COUNT(*)' in sql:
            assert attempts is not None
            assert params['intent'] == group.intent_id
            return {'n': attempts}
        return {'status': 'PENDING', 'payload_hash': command.payload_hash}

    monkeypatch.setattr(options_dispatch, 'row', read)
    repository = options_dispatch.OptionGroupDispatchRepository(sessions)
    repository._current = AsyncMock(return_value=(state, object()))
    if attempts == 1:
        with pytest.raises(OptionDomainError, match='MAX_ORDER_ATTEMPTS'):
            await repository.begin(command, 'owner')
        session.execute.assert_not_awaited()
        event.assert_not_awaited()
    else:
        assert await repository.begin(command, 'owner') is True
        session.execute.assert_awaited_once()
        assert 'AUTHORIZED' in session.execute.await_args.args[0]
        event.assert_awaited_once_with(session, state, 'DISPATCH_STARTED', {'command_hash': command.payload_hash})
        assert state['resource_version'] == 4
    lock.assert_awaited_once_with(session, target)
    repository._current.assert_awaited_once_with(session, command, 'owner', account)
    assert len(reads) == (1 if attempts is None else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(('ownership_sequence', 'owned', 'expired'), [(8, True, False), (7, True, False), (8, False, False), (8, True, True)])
async def test_close_dispatch_rechecks_exact_lots_and_expiry_without_replaying_a_current_ledger(
        monkeypatch, ownership_sequence, owned, expired):
    from src.orders import options_dispatch

    now = datetime.now(timezone.utc)
    group = N(order_group_id='close', action='CLOSE', execution_target=N(broker='IBKR', environment='PAPER', account_id='a'),
              protection_session_id='session', guardian_epoch=1)
    command = N(order_group=group, payload_hash='command', model_dump=lambda **_: {},
                expires_at=utc_string(now + timedelta(seconds=-1 if expired else 1)),
                closing_lot_allocations=[N(lot_id='lot', leg_id='L1', contracts=1)])
    state = dict(payload_hash='command', request={}, progress_reasons=[], active_close_key='session')
    lot = dict(contracts=1, consumed_contracts=0, released=False, open_contracts=int(owned),
               closed_contracts=0, reserved_close_contracts=1)
    monkeypatch.setattr(options_dispatch, 'row', AsyncMock(side_effect=[state, lot]))
    projection = AsyncMock()
    monkeypatch.setattr(options_dispatch, 'project_ownership', projection)
    repository = options_dispatch.OptionGroupDispatchRepository(None)
    repository.leases = N(assert_writer=AsyncMock(), _now=AsyncMock(return_value=now))
    account = dict(ownership_sequence=ownership_sequence, account_sequence=8)
    if expired or not owned:
        with pytest.raises(OptionDomainError, match='CLOSE_PERMIT_EXPIRED' if expired else 'CLOSE_QUANTITY_EXCEEDED'):
            await repository._current(object(), command, 'guardian', account)
    else:
        assert await repository._current(object(), command, 'guardian', account) == (state, now)
    assert projection.await_count == int(ownership_sequence == 7)
    repository.leases.assert_writer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('status',['PENDING','SENDING','SUBMISSION_UNKNOWN','CANCEL_PENDING','CANCELED',
                                  'PARTIALLY_FILLED','FILLED'])
async def test_expired_queue_never_collects_new_funds_but_unknown_native_attempts_still_recover(status):
    command=N(expires_at=utc_string(datetime.now(timezone.utc)-timedelta(seconds=1)),order_group=N(
        order_group_id='group',action='OPEN',reservation_id=None,execution_target=N(
            account_id='account',broker='IBKR',environment='PAPER')))
    receipt=object()
    service=OptionGroupService(N(sessions=None,dispatch_state=AsyncMock(return_value={
        'status':status,'admission_phase':'PENDING','receipt_missing':True})),guard=N(guard=AsyncMock()),
        runner=N(submit_option_group=AsyncMock(return_value=receipt)),
        risk=N(entry_reservation=AsyncMock(),claim_entry=AsyncMock()))
    service.dispatches=N(begin=AsyncMock(),finish=AsyncMock())
    service.copilot=N(changed=AsyncMock())
    if status=='PENDING':
        with pytest.raises(OptionDomainError,match='QUOTE_EXPIRED'):
            await service.dispatch(command)
        service.runner.submit_option_group.assert_not_awaited()
        service.dispatches.finish.assert_not_awaited()
    else:
        assert await service.dispatch(command) is receipt
        service.runner.submit_option_group.assert_awaited_once_with(command,recover=True)
        service.dispatches.finish.assert_awaited_once_with(command,receipt)
    service.guard.guard.assert_not_awaited()
    service.risk.entry_reservation.assert_not_awaited()
    service.risk.claim_entry.assert_not_awaited()
    service.dispatches.begin.assert_not_awaited()
    if status in {'PARTIALLY_FILLED','FILLED'}:
        service.copilot.changed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['CANCEL_PENDING', 'CANCELED'])
async def test_missing_native_receipt_cannot_retire_a_cancellation_as_unsent(status):
    command = N(expires_at=utc_string(datetime.now(timezone.utc)), order_group=N(order_group_id='group',
        execution_target=N(account_id='account', broker='IBKR', environment='LIVE')))
    service = OptionGroupService(N(sessions=None, dispatch_state=AsyncMock(return_value={'status': status})),
        guard=N(guard=AsyncMock()), runner=N(submit_option_group=AsyncMock(side_effect=OptionDomainError(
            'OPTION_DISPATCH_NOT_FOUND', 'No retained native receipt.'))), risk=None)
    service.dispatches = N(begin=AsyncMock(), expire_not_started=AsyncMock())

    with pytest.raises(OptionDomainError, match='OPTION_DISPATCH_NOT_FOUND'):
        await service.dispatch(command)

    service.runner.submit_option_group.assert_awaited_once_with(command, recover=True)
    service.dispatches.begin.assert_not_awaited()
    service.dispatches.expire_not_started.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('retained', [False, True])
async def test_failed_initial_send_recovers_same_attempt_once_without_a_second_submit(retained):
    command = N(order_group=N(order_group_id='group', protection_session_id='session', execution_target=N(account_id='account', broker='ALPACA', environment='PAPER'), action='OPEN', reservation_id=None))
    command.expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1))
    receipt = object()
    failure = OptionDomainError('QUOTE_EXPIRED', 'Expired before native dispatch.')
    recovered = receipt if retained else OptionDomainError('OPTION_DISPATCH_NOT_FOUND', 'No native attempt.')
    runner = N(submit_option_group=AsyncMock(side_effect=[failure, recovered]))
    service = OptionGroupService(N(sessions=None, dispatch_state=AsyncMock(return_value={
        'status': 'PENDING', 'admission_phase': 'PENDING'})),
        guard=N(guard=AsyncMock()), runner=runner, risk=None)
    service.dispatches = N(begin=AsyncMock(return_value=True), finish=AsyncMock(), expire_not_started=AsyncMock(),
        leases=N(get=AsyncMock(return_value=N(guardian_instance_id='guardian'))))
    if retained:
        assert await service.dispatch(command) is receipt
        service.dispatches.finish.assert_awaited_with(command, receipt)
        service.dispatches.expire_not_started.assert_not_awaited()
    else:
        with pytest.raises(OptionDomainError, match='QUOTE_EXPIRED'):
            await service.dispatch(command)
        service.dispatches.expire_not_started.assert_awaited_once_with(command)
    assert runner.submit_option_group.await_count == 2
    runner.submit_option_group.assert_any_await(command, recover=False)
    runner.submit_option_group.assert_any_await(command, recover=True)
    service.dispatches.begin.assert_awaited_once_with(command, None)


@pytest.mark.asyncio
async def test_retired_reserved_open_cannot_cross_the_native_boundary():
    command = N(order_group=N(order_group_id='group', protection_session_id='session', action='OPEN', reservation_id='reservation',
        execution_target=N(account_id='account', broker='ALPACA', environment='PAPER')))
    command.expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1))
    service = OptionGroupService(N(sessions=None, dispatch_state=AsyncMock(return_value={
        'status': 'PENDING', 'admission_phase': 'PENDING'})),
        guard=N(guard=AsyncMock()), risk=None, runner=N(submit_option_group=AsyncMock()))
    service.dispatches = N(begin=AsyncMock())
    with pytest.raises(OptionDomainError, match='RESERVED_ENTRY_RETIRED'):
        await service.dispatch(command)
    service.dispatches.begin.assert_not_awaited()
    service.runner.submit_option_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_uses_local_fence_then_rechecks_risk_at_native_boundary():
    command = N(order_group=N(order_group_id='group', protection_session_id='session', action='CLOSE',
        execution_target=N(account_id='account', broker='ALPACA', environment='PAPER')))
    command.expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1))
    service = OptionGroupService(N(sessions=None, dispatch_state=AsyncMock(return_value={
        'status': 'PENDING', 'admission_phase': 'PENDING', 'writer_owner': 'guardian'})),
        guard=N(guard=AsyncMock()), risk=None)
    service._authority = AsyncMock(side_effect=OptionDomainError('CLOSE_PERMIT_EXPIRED', 'Close permit expired.'))
    service.dispatches = N(begin=AsyncMock(return_value=True), finish=AsyncMock(), expire_not_started=AsyncMock(),
        authorize=AsyncMock())
    native_send = AsyncMock()

    async def runner(exact, *, recover):
        if recover:
            raise OptionDomainError('OPTION_DISPATCH_NOT_FOUND', 'Native send never started.')
        await service.authorize_dispatch(exact)
        return await native_send(exact)

    service.runner = N(submit_option_group=AsyncMock(side_effect=runner))
    with pytest.raises(OptionDomainError, match='CLOSE_PERMIT_EXPIRED'):
        await service.dispatch(command)
    service.dispatches.begin.assert_awaited_once_with(command, 'guardian')
    service._authority.assert_awaited_once_with(command)
    service.dispatches.authorize.assert_not_awaited()
    native_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_open_dispatch_does_not_contact_risk():
    command=N(order_group=N(action='OPEN',reservation_id=None,order_group_id='confirmed',round_id='confirmed-round',execution_target=N(
        account_id='account',broker='ALPACA',environment='PAPER')))
    command.expires_at=utc_string(datetime.now(timezone.utc)+timedelta(minutes=1))
    service=OptionGroupService(N(sessions=None,dispatch_state=AsyncMock(return_value={
        'status':'PENDING','admission_phase':'PENDING'})),
        guard=N(guard=AsyncMock()),risk=None)
    approval, receipt = N(spec=N(confirmation=N(manual_override_reason=None))), object()
    service.dispatches=N(begin=AsyncMock(return_value=True),finish=AsyncMock(),
        authorize_confirmed_open=AsyncMock(return_value=approval))
    async def runner(exact,*,recover):
        assert exact is command and not recover
        assert await service.authorize_dispatch(exact) is approval
        return receipt
    service.runner=N(submit_option_group=AsyncMock(side_effect=runner))
    assert await service.dispatch(command) is receipt
    service.dispatches.begin.assert_awaited_once_with(command,None)
    service.dispatches.finish.assert_awaited_once_with(command,receipt)


@pytest.mark.asyncio
async def test_same_account_native_handshake_is_serial_but_independent_accounts_continue():
    service = OptionGroupService(N(sessions=None), guard=None, risk=None)
    commands = [N(order_group=N(order_group_id=str(i), execution_target=N(account_id=a, broker='ALPACA', environment='PAPER')))
        for i,a in enumerate(['first', 'first', 'other'])]
    entered=[];release=asyncio.Event()
    async def current(command):
        entered.append(command)
        if command is commands[0]:await release.wait()
    service._dispatch_current=current
    tasks=[asyncio.create_task(service.dispatch(command)) for command in commands]
    try:
        await until(lambda:commands[2] in entered)
        assert commands[0] in entered and commands[1] not in entered
        release.set();await asyncio.gather(*tasks)
        assert entered.index(commands[0]) < entered.index(commands[1])
    finally:
        release.set();await asyncio.gather(*tasks,return_exceptions=True)


@pytest.mark.asyncio
async def test_slow_group_does_not_block_independent_dispatch_and_parallelism_is_bounded():
    service=OptionGroupService(N(sessions=None),guard=None,risk=None)
    service.cancels.pending=AsyncMock(return_value=[])
    commands=[N(order_group=N(order_group_id=str(i))) for i in range(8)]
    service.dispatches.pending=AsyncMock(return_value=commands)
    release=asyncio.Event();four_started=asyncio.Event()
    active=0;maximum=0;started=[];completed=[]
    async def dispatch(command):
        nonlocal active,maximum
        active+=1;maximum=max(maximum,active);started.append(command.order_group.order_group_id)
        if len(started)==4:four_started.set()
        if command is commands[0]:await release.wait()
        else:await four_started.wait()
        completed.append(command.order_group.order_group_id)
        active-=1
    service.dispatch=dispatch
    task=asyncio.create_task(service.run_once())
    try:
        await until(lambda:len(completed)==7)
        assert '0' not in completed and maximum==4 and not task.done()
        release.set()
        await task
        assert set(completed)=={str(i) for i in range(8)}
    finally:
        release.set()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_dispatcher_ignores_its_own_output_and_retries_only_on_independent_evidence():
    signals = Signals()
    service = OptionGroupService(N(sessions=None), guard=None, risk=None, signals=signals)
    service.run_once = AsyncMock()
    worker = asyncio.create_task(service.run())
    try:
        await until(lambda: service.run_once.await_count == 1)
        for _ in range(20):
            await asyncio.sleep(0)
        assert service.run_once.await_count == 1
        signals.queue.put_nowait([('orders.options.state', 'account')])
        for _ in range(20):
            await asyncio.sleep(0)
        assert service.run_once.await_count == 1
        for i, topic in enumerate(('orders.options.dispatch', 'orders.options.facts', 'options.account'), 2):
            signals.queue.put_nowait([(topic, 'account')])
            await until(lambda: service.run_once.await_count == i)
            service.run_once.assert_awaited_with(account_keys={'account'}, drain=True)
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: service.run_once.await_count == 5)
        service.run_once.assert_awaited_with(account_keys=None, drain=True)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_recovery_preserves_cancel_first_order_and_drains_failed_command_pages_once():
    now = datetime(2026, 10, 16, 12)
    class Session:
        async def execute(self, *args):
            return N(mappings=lambda: N(first=lambda: {'now': now}))
    @asynccontextmanager
    async def sessions():
        yield Session()
    service = OptionGroupService(N(sessions=sessions), guard=None, risk=None)
    first = N(request=N(command_id='cancel-1'))
    second = N(request=N(command_id='cancel-2'))
    opening = N(order_group=N(order_group_id='opening'))
    cancel_cursor = (now, 'account', 'cancel-1')
    service.cancels.pending_page = AsyncMock(side_effect=[([(first, True)], cancel_cursor), ([(second, False)], None)])
    service.dispatches.pending_page = AsyncMock(return_value=([opening], None))
    seen = []
    async def cancel(command, *, recover):
        seen.append((command.request.command_id, recover))
        raise ConnectionError('native response unavailable')
    async def dispatch(command):
        seen.append(command.order_group.order_group_id)
    service.dispatch_cancel, service.dispatch = cancel, dispatch
    await service.run_once(account_keys={'account'}, drain=True)
    assert seen == [('cancel-1', True), ('cancel-2', False), 'opening']
    service.cancels.pending_page.assert_any_await(after=cancel_cursor, as_of=now, account_keys={'account'})
    assert service.cancels.pending_page.await_count == 2 and service.dispatches.pending_page.await_count == 1
