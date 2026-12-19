import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerConnectionError, BrokerContractError, BrokerCapabilityError, BrokerOrderError
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionContractKey, OptionMarketSnapshot, OptionQuote
from algo_trader_broker_sdk.options_calendar import OptionCalendar, OptionCalendarSource, OptionEarlySession, OptionTradingSession
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget, OptionExitRule, OptionLegPricePlan
from ati_shared_sdk.common.options.option_dispatch import OptionDispatchApproval
from ati_shared_sdk.common.options.residual import execution_structure
from src.broker_runner import option_dispatch, option_open_quote
from src.broker_runner.option_dispatch import GuardedOptionDispatch
from src.broker_runner.option_open_quote import direct_open_quote_deadline, ibkr_order_cutoff
from src.broker_runner.options_context import RunnerOptionContext
from tests.orders.test_options_groups_mariadb import inputs, closing, confirmed_open, rehash


@pytest.mark.asyncio
async def test_option_dispatch_maps_pre_send_connection_errors_to_options_envelope():
    from src.broker_runner.option_dispatch_routes import dispatch

    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    _, opening = inputs(target)
    command, _ = closing(opening, target)
    service = N(submit=AsyncMock(side_effect=BrokerConnectionError(
        'Connection failed', details={'resource_kind': 'ACCOUNT', 'error_type': 'ConnectError'})))
    request = N(app=N(state=N(options_service_auth=N(authenticate=Mock()), option_dispatch_service=service)),
                headers={}, query_params={}, body=AsyncMock(return_value=command.model_dump_json().encode()))
    with pytest.raises(OptionDomainError, match='BROKER_CONNECTION_UNAVAILABLE') as error:
        await dispatch(request, False)
    assert error.value.status == 503
    assert 'resource_kind=ACCOUNT' in error.value.message
    service.submit.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('action, failure, native_preparation', [
    (action, failure, False) for action in ('OPEN', 'CLOSE')
    for failure in (None, 'denied', 'changed_contract', 'early_check', 'late_cancel')
] + [('OPEN', failure, False) for failure in ('global_halt', 'direct_clear', 'direct_stop')]
  + [('CLOSE', failure, True) for failure in (
    None, 'debit', 'off_tick', 'zero_limit', 'expired_authority', 'closed_session')]
  + [('OPEN', 'early_direct', True), ('OPEN', 'early_combo', True)])
async def test_final_native_boundary_preserves_fixed_limits_and_checks_authority(action, failure, native_preparation):
    target = ExecutionTarget(account_id='fixture', broker='IBKR' if native_preparation else 'ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, command = inputs(target)
    single = failure == 'early_direct'
    early = single or failure == 'early_combo'
    direct = early or failure in {'direct_clear','direct_stop'}
    if direct:
        command = confirmed_open(command)
    if single:
        wire = command.model_dump(mode='json')
        wire['order_group']['legs'] = wire['order_group']['legs'][:1]
        wire['order_group']['signed_limit'] = '7.24'
        wire['bindings'] = wire['bindings'][:1]
        command = rehash(wire)
        policy = spec.exit_policy.model_copy(update={'initial_stop_value':'5.29', 'take_profit_value':'10.14'})
        spec = spec.model_copy(update={'legs':spec.legs[:1], 'bindings':spec.bindings[:1], 'exit_policy':policy})
    if early:
        policy = spec.exit_policy.model_copy(update={'due_at':utc_string(datetime.now(timezone.utc)+timedelta(minutes=10))})
        spec = spec.model_copy(update={'exit_policy':policy})
    if action == 'CLOSE':
        command, _ = closing(command, target)
        if failure in {'debit', 'off_tick', 'zero_limit'}:
            wire = command.model_dump(mode='json')
            wire['order_group']['signed_limit'] = {'debit':'1.3', 'off_tick':'1.301', 'zero_limit':'0'}[failure]
            command = rehash(wire)
    scope = RunnerOptionContext.scope(target)
    expiry = utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))
    shape = N(structure=execution_structure(spec.legs, closing=action != 'OPEN'), route='NATIVE',
              capability=N(status='IMPLEMENTED'), net_tick='0.01', native_combo=True,
              max_legs=4, max_ratio=100, zero_net_price=False)
    is_close = action == 'CLOSE'
    feed = 'IBKR_LIVE' if native_preparation else 'INDICATIVE'
    caps = N(scope=scope, observed_at=utc_string(datetime.now(timezone.utc)), expires_at=expiry,
             shapes=[shape], feeds=[] if is_close else [feed],
             quotes=N(status='TEMPORARILY_UNAVAILABLE' if is_close else 'IMPLEMENTED'), revision='cap')
    resolved = {}
    for frozen, leg in zip(command.bindings, spec.legs):
        binding = BrokerOptionBinding(adapter_id='ibkr_paper' if native_preparation else 'alpaca_paper',
            adapter_version='fixture', environment='paper',
            account_scope=target.account_id, canonical_id=frozen.contract_id, broker_contract_id=frozen.provider_contract_id,
            local_symbol=frozen.local_symbol, exchange=frozen.exchange, qualified_at=frozen.qualified_at,
            metadata_version='fixture')
        resolved[frozen.provider_contract_id] = N(status='EXACT', canonical_id=frozen.contract_id, binding=binding,
            contract=N(key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'}))))
    async def resolve(target, adapter, native, symbol):
        orders.authorize_option.assert_not_awaited()
        return resolved[native]
    async def read_open_quote(adapter, scope, capabilities, approved_spec, bindings):
        repository.begin.assert_not_awaited()
        if early:
            return await direct_open_quote_deadline(adapter, scope, vars(capabilities), approved_spec, bindings)
        if failure == 'direct_stop':
            raise OptionDomainError('ENTRY_PROTECTION_ALREADY_TRIGGERED','Synthetic stop hit')
        return datetime.now(timezone.utc) + timedelta(seconds=3)

    quote_guard = AsyncMock(side_effect=read_open_quote)
    session_guard = AsyncMock(return_value=(datetime.now(timezone.utc)+timedelta(seconds=30), True if early else None),
        side_effect=OptionDomainError('EXIT_SESSION_CLOSED', 'Native market is closed')
        if failure == 'closed_session' else None)
    approval = N(spec=spec, market=N(feed=feed, capability_revision='previous-feed' if is_close else 'cap',
        expires_at=utc_string(datetime.now(timezone.utc) - timedelta(seconds=1))),
        valid_until=expiry, check=Mock())
    if failure == 'late_cancel':
        approval.check.side_effect = [None, OptionDomainError('CANCEL_PENDING', 'cancel before native send')]
    if failure == 'expired_authority':
        approval.check.side_effect = OptionDomainError('DISPATCH_AUTHORIZATION_EXPIRED', 'permit expired before native send')
    if failure == 'changed_contract':
        changed = spec.legs[0].model_copy(update={'contract': spec.legs[0].contract.model_copy(update={'strike': '599'})})
        approval.spec = spec.model_copy(update={'legs': [changed, *spec.legs[1:]]})
    orders = N(authorize_option=AsyncMock(return_value=approval))
    if failure == 'denied':
        orders.authorize_option.side_effect = OptionDomainError('WRITER_FENCED', 'late writer change')
    repository = N(receipt=AsyncMock(return_value=None), begin=AsyncMock(), finish=AsyncMock(), retain_native=AsyncMock())
    active = N(adapter_id='alpaca_paper', bind_option_account=Mock(), option_capabilities=AsyncMock(return_value=caps),
        option_snapshot=AsyncMock(side_effect=AssertionError('Native send must use the frozen limit')))
    if early:
        def better_book(query):
            at = utc_string(datetime.now(timezone.utc))
            books = (('6.88','7.05'), ('5.42','5.51'))
            quotes = tuple(OptionQuote(binding.canonical_id,bid,ask,1,1,at,at,'IBKR',feed,'EXECUTABLE',scope.account,
                None,None,None,None,None,None,None,None,None) for binding, (bid, ask) in zip(query.bindings, books))
            return OptionMarketSnapshot('fixture',quotes,(),True,0,at)
        active.option_snapshot.side_effect = better_book
    if native_preparation:
        active.option_native_preparation_version = 1
    sent = []
    acknowledgement = N(status='NEW')
    async def guarded(scope, native, *, authorize, check_authority, **kwargs):
        assert 'refresh_expired_open_quote' not in kwargs
        if failure == 'early_check':
            check_authority()
        await authorize()
        if native_preparation:
            await kwargs['retain_native'](b'fixture')
        check_authority()
        sent.append(native)
        return acknowledgement
    context = N(current_account=AsyncMock(return_value=(active, object())),
        normalizer=N(_resolve=AsyncMock(side_effect=resolve)), guarded_option_order=guarded)
    receipt = N(check=Mock())
    trading_gate = AsyncMock(side_effect=OptionDomainError('ACCOUNT_HALTED', 'Configured global halt')
        if failure == 'global_halt' else None)
    service = GuardedOptionDispatch(repository, context, orders=orders, trading_gate=trading_gate)
    with patch('src.broker_adapters.options.state_extension'), \
         patch('src.broker_runner.option_dispatch.direct_open_quote_deadline', quote_guard), \
         patch('src.broker_runner.option_dispatch.ibkr_order_cutoff', session_guard), \
         patch('src.broker_runner.option_dispatch.dataclass_to_payload', side_effect=lambda value:
               {} if value is acknowledgement else dataclass_to_payload(value)), \
         patch('src.broker_runner.option_dispatch.OptionDispatchReceipt', return_value=receipt):
        refused = {'denied': 'WRITER_FENCED', 'changed_contract': 'CONTRACT_BINDING_CHANGED', 'global_halt': 'ACCOUNT_HALTED',
                   'early_check': 'DISPATCH_AUTHORITY_UNAVAILABLE', 'late_cancel': 'OPTION_DISPATCH_UNKNOWN',
                   'expired_authority':'DISPATCH_AUTHORIZATION_EXPIRED', 'off_tick':'PRICE_OFF_TICK',
                   'zero_limit':'ZERO_NET_PRICE_UNSUPPORTED', 'direct_stop':'ENTRY_PROTECTION_ALREADY_TRIGGERED',
                   'closed_session':'EXIT_SESSION_CLOSED'}
        if failure in refused:
            with pytest.raises(OptionDomainError, match=refused[failure]):
                await service.submit(command)
            assert not sent
            if failure == 'late_cancel':
                repository.begin.assert_awaited_once()
                repository.finish.assert_awaited_once_with(command)
            else:
                repository.begin.assert_not_awaited()
            if failure == 'closed_session':
                orders.authorize_option.assert_not_awaited()
                repository.retain_native.assert_not_awaited()
        else:
            # The native acknowledgement is a synthetic fixture, never broker evidence.
            assert await service.submit(command) is receipt
            assert len(sent) == 1
            assert [leg.position_effect for leg in sent[0].legs] == [action] * (1 if single else 2)
            assert sent[0].outside_rth is (True if early else None)
            if early:
                assert session_guard.await_args.kwargs == {'closing':False, 'allow_early':True}
            assert sent[0].order_type == 'LMT' and sent[0].signed_limit == command.order_group.signed_limit
            if native_preparation:
                repository.retain_native.assert_awaited_once()
            orders.authorize_option.assert_awaited_once_with(command)
            repository.begin.assert_awaited_once()
        if early:
            active.option_snapshot.assert_awaited_once()
        else:
            active.option_snapshot.assert_not_awaited()
        assert quote_guard.await_count == int(direct)
        if action == 'OPEN' and (direct or failure in {None, 'global_halt', 'late_cancel'}):
            trading_gate.assert_awaited_once_with(target.profile_id, active.adapter_id)
        else:
            trading_gate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,expected,quote_count,retained_count', [
    ('refreshed', None, 2, 1),
    ('already-fresh', None, 1, 1),
    ('stale-again', 'ENTRY_QUOTE_UNAVAILABLE', 2, 0),
    ('protection-moved', 'ENTRY_PROTECTION_ALREADY_TRIGGERED', 2, 0),
    ('account-before-refresh', 'EXECUTION_TARGET_CHANGED', 1, 0),
    ('account-after-refresh', 'EXECUTION_TARGET_CHANGED', 2, 0),
    ('nonce-before-refresh', 'EXECUTION_TARGET_CHANGED', 1, 0),
    ('nonce-during-refresh', 'EXECUTION_TARGET_CHANGED', 2, 0),
    ('expired-authority', 'DISPATCH_AUTHORIZATION_EXPIRED', 1, 0),
    ('expired-during-refresh', 'DISPATCH_AUTHORIZATION_EXPIRED', 2, 0),
    ('refresh-timeout', 'ENTRY_QUOTE_UNAVAILABLE', 2, 0),
    ('session-closed', 'ENTRY_SESSION_CLOSED', 1, 0),
    ('expired-after-retain', 'ENTRY_QUOTE_UNAVAILABLE', 2, 1),
])
async def test_expired_opening_quote_uses_one_bounded_read_before_native_preparation(monkeypatch, mode, expected, quote_count, retained_count):
    now = datetime(2026, 10, 5, 19, 20, 51, 500000, tzinfo=timezone.utc)
    clock = N(now=now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz) if tz is not None else clock.now.replace(tzinfo=None)

    monkeypatch.setattr(option_open_quote, 'datetime', Clock)
    monkeypatch.setattr(option_dispatch, 'datetime', Clock)
    target = ExecutionTarget(account_id='fixture', broker='IBKR', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, opening = inputs(target)
    command = confirmed_open(opening)
    lifetime_ms = {'expired-authority':120, 'expired-during-refresh':180, 'refresh-timeout':165}.get(mode, 3500)
    expires = utc_string(now + timedelta(milliseconds=lifetime_ms))
    command = rehash(dict(command.model_dump(mode='json'), expires_at=expires))
    approval = OptionDispatchApproval(command_hash=command.payload_hash, guardian_instance_id='fixture',
        spec=spec, market=None, checked_at=utc_string(now - timedelta(milliseconds=1)), valid_until=expires)
    assert approval.check(command, now) is None
    context = object.__new__(RunnerOptionContext)
    context._bound = (object(), target, 'DU_SYNTHETIC')
    context._nonce = 'test-nonce'
    scope = context.scope(target)
    context.execution_scope = AsyncMock(return_value=scope)
    context.active_profile = lambda: target.profile_id
    identity = object()
    seen, sent, captures = [], [], []

    async def brokerage(request, gate):
        captures.append(gate)
        await gate.prepare()
        await gate.record_native(b'fixture')
        gate.consume()
        assert gate.send_boundary is not None
        sent.append(request)
        with pytest.raises(BrokerOrderError):
            gate.consume()
        return N(status='NEW')

    async def timestamped_book(query):
        seen.append('quote')
        assert query.max_age_ms == 1000 and query.purpose == 'PROTECTION'
        at = clock.now
        if seen.count('quote') == 1:
            age = 300 if mode == 'already-fresh' else 900
        else:
            if mode == 'refresh-timeout':
                await asyncio.Future()
            clock.now += timedelta(milliseconds=40)
            if mode == 'expired-during-refresh':
                clock.now += timedelta(milliseconds=140)
            if mode == 'nonce-during-refresh':
                # The refreshed account has the same visible identity after reconnect.
                context._nonce = 'reconnected'
            at = clock.now
            age = 1050 if mode == 'stale-again' else 30
        prices = (('6.88','7.05'), ('5.42','5.51'))
        if seen.count('quote') > 1 and mode == 'protection-moved':
            prices = (('5.9','5.92'), ('5.42','5.51'))
        wire = utc_string(at)
        origin = utc_string(at - timedelta(milliseconds=age))
        quotes = tuple(OptionQuote(binding.canonical_id, bid, ask, 1, 1, origin, wire, 'IBKR',
            'IBKR_LIVE', 'EXECUTABLE', scope.account, None, None, None, None, None, None,
            None, None, None) for binding, (bid, ask) in zip(query.bindings, prices))
        return OptionMarketSnapshot('fixture', quotes, (), True, 0, wire)

    active = N(adapter_id='ibkr_paper', submission_gate_version=1, option_native_preparation_version=1,
               bind_option_account=Mock(), option_snapshot=AsyncMock(side_effect=timestamped_book),
               submit_option_order_guarded=brokerage)
    context.active_adapter = lambda: active

    async def current(request):
        seen.append('account')
        assert request == scope
        read_number = seen.count('account')
        if read_number == 4:
            clock.now += timedelta(milliseconds=108)
            if mode == 'nonce-before-refresh':
                context._nonce = 'reconnected'
            if mode == 'account-before-refresh':
                return active, object()
        if read_number == 5 and mode == 'account-after-refresh':
            return active, object()
        return active, identity

    context.current_account = AsyncMock(side_effect=current)
    shape = N(structure=execution_structure(spec.legs), route='NATIVE', capability=N(status='IMPLEMENTED'),
              net_tick='0.01', native_combo=True, max_legs=4, max_ratio=100, zero_net_price=False)
    capabilities = N(scope=scope, observed_at=utc_string(now - timedelta(seconds=1)),
                     expires_at=utc_string(now + timedelta(seconds=10)), shapes=[shape],
                     feeds=['IBKR_LIVE'], quotes=N(status='IMPLEMENTED'), revision='cap')
    context.capability_read = AsyncMock(return_value=capabilities)
    resolved = {}
    for frozen, leg in zip(command.bindings, spec.legs):
        binding = BrokerOptionBinding(adapter_id='ibkr_paper', adapter_version='fixture', environment='paper',
            account_scope=target.account_id, canonical_id=frozen.contract_id, broker_contract_id=frozen.provider_contract_id,
            local_symbol=frozen.local_symbol, exchange=frozen.exchange,
            qualified_at=frozen.qualified_at, metadata_version='fixture')
        resolved[frozen.provider_contract_id] = N(status='EXACT', canonical_id=frozen.contract_id, binding=binding,
            contract=N(key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'}))))

    async def resolve(_target, _adapter, native, _symbol):
        return resolved[native]

    context.normalizer = N(_resolve=resolve)

    async def begin(*args):
        seen.append('begin')
        clock.now += timedelta(milliseconds=35)

    async def retain(*args, **kwargs):
        seen.append('retain')
        clock.now += timedelta(milliseconds=990 if mode == 'expired-after-retain' else 45)

    repo = N(receipt=AsyncMock(return_value=None), begin=AsyncMock(side_effect=begin), finish=AsyncMock(),
             retain_native=AsyncMock(side_effect=retain), no_effect=AsyncMock(return_value=True))
    orders = N(authorize_option=AsyncMock(return_value=approval))
    trading_gate = AsyncMock()
    service = option_dispatch.GuardedOptionDispatch(repo, context, orders=orders, trading_gate=trading_gate)
    receipt = N(check=Mock())
    monkeypatch.setattr(option_dispatch, 'OptionDispatchReceipt', Mock(return_value=receipt))
    monkeypatch.setattr(option_dispatch, 'dataclass_to_payload',
        lambda obj: {} if isinstance(obj, N) and getattr(obj, 'status', '') == 'NEW' else dataclass_to_payload(obj))
    session_duration = timedelta(milliseconds=120) if mode == 'session-closed' else timedelta(seconds=30)
    monkeypatch.setattr(option_dispatch, 'ibkr_order_cutoff', AsyncMock(return_value=(now + session_duration, None)))
    monkeypatch.setattr('src.broker_adapters.options.state_extension', Mock())

    async def read_exact_book(adapter, account_scope, caps, live_spec, bindings):
        return await option_open_quote.direct_open_quote_deadline(adapter, account_scope, vars(caps), live_spec, bindings)

    monkeypatch.setattr(option_dispatch, 'direct_open_quote_deadline', read_exact_book)
    if expected:
        with pytest.raises(OptionDomainError) as error:
            await asyncio.wait_for(service.submit(command), 1)
        assert error.value.code == expected, (error.value.message, repr(error.value.__cause__))
        assert not sent and captures[0].send_boundary is None
        repo.no_effect.assert_awaited_once_with(command, 'RUNNER_UNCONSUMED_GATE_V1', {'gate_consumed':False})
        with pytest.raises(BrokerOrderError):
            captures[0].consume()
    else:
        assert await service.submit(command) is receipt
        assert len(sent) == 1
        assert sent[0].order_type == 'LMT'
        assert sent[0].signed_limit == command.order_group.signed_limit
        assert sent[0].valid_until == command.expires_at
        assert sent[0].quote_snapshot_ref == command.quote_snapshot_hash
        repo.no_effect.assert_not_awaited()
    assert active.option_snapshot.await_count == quote_count
    if quote_count == 2:
        assert seen[:7] == ['account', 'account', 'account', 'quote', 'begin', 'account', 'quote']
    assert repo.retain_native.await_count == retained_count
    repo.begin.assert_awaited_once()
    orders.authorize_option.assert_awaited_once_with(command)
    trading_gate.assert_awaited_once_with(target.profile_id, active.adapter_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('bid,ask,quality,age,reason,cached', [
    ('2.89','2.92','EXECUTABLE',0,None,False),
    ('2.89','2.92','EXECUTABLE',0,None,True),
    ('1.19','1.2','EXECUTABLE',0,'ENTRY_PROTECTION_ALREADY_TRIGGERED',False),
    ('2.89','2.92','RESEARCH_ONLY',0,'ENTRY_QUOTE_UNAVAILABLE',False),
    ('2.89','2.92','EXECUTABLE',4000,'ENTRY_QUOTE_UNAVAILABLE',False),
])
async def test_opening_guard_requires_fresh_book_and_respects_absolute_stop(bid, ask, quality, age, reason, cached):
    target = ExecutionTarget(account_id='fixture', broker='IBKR', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, _ = inputs(target)
    now = datetime.now(timezone.utc)
    leg = spec.legs[0].model_copy(update={'ratio':1})
    rule = OptionExitRule(mode='any', underlying_direction=None, underlying_stop=None, keep_take_profit=True,
        leg_prices=[OptionLegPricePlan(leg_id=leg.leg_id,entry='2.92',stop='2.13',take_profit='4.09')])
    policy = spec.exit_policy.model_copy(update={'initial_stop_value':'2.13','take_profit_value':'4.09',
        'trailing_enabled':False,'due_at':utc_string(now+timedelta(minutes=10)),'rule':rule})
    spec = spec.model_copy(update={'legs':[leg],'exit_policy':policy,'entry_policy':
        spec.entry_policy.model_copy(update={'max_quote_age_ms':3000,'max_leg_skew_ms':1000})})
    binding = BrokerOptionBinding(adapter_id='ibkr_paper',adapter_version='fixture',environment='paper',
        account_scope=target.account_id,canonical_id=leg.contract.contract_id,broker_contract_id='fixture',
        local_symbol='fixture',exchange='SMART',qualified_at=utc_string(now),metadata_version='fixture')
    quote = OptionQuote(binding.canonical_id,bid,ask,1,1,utc_string(now-timedelta(milliseconds=age)),
        utc_string(now),'IBKR','IBKR_LIVE',quality,target.account_id,
        None,None,None,None,None,None,None,None,None)
    snapshot = OptionMarketSnapshot('fixture',(quote,),(),True,0,utc_string(now))
    scope = RunnerOptionContext.scope(target)
    adapter = N(option_snapshot=AsyncMock(return_value=snapshot))
    if cached:
        adapter.option_cached_executable_snapshot = AsyncMock(return_value=snapshot)
    feed = {'default_feed':'IBKR_LIVE','feeds':['IBKR_LIVE']}
    if reason:
        with pytest.raises(OptionDomainError,match=reason) as failure:
            await direct_open_quote_deadline(adapter,scope,feed,spec,[binding])
        if reason == 'ENTRY_PROTECTION_ALREADY_TRIGGERED':
            from ati_shared_sdk.common.options.option_dispatch import OptionRunnerDispatchClient
            error = failure.value.response('fixture')['error']
            client = OptionRunnerDispatchClient('https://example.com', service_token='fixture', client=Mock())
            restored = client._service_error(error, 422)
            assert restored.evidence == failure.value.evidence
            trigger, = restored.evidence.triggers
            assert (trigger.leg_id, trigger.price_side, trigger.price, trigger.threshold) == (leg.leg_id, 'BID', bid, '2.13')
            assert restored.evidence.quotes[0].quote_at == quote.quote_at
    else:
        assert await direct_open_quote_deadline(adapter,scope,feed,spec,[binding]) == now+timedelta(seconds=1)
    read = adapter.option_cached_executable_snapshot if cached else adapter.option_snapshot
    assert read.await_args.args[0].purpose == 'PROTECTION'
    if cached:
        adapter.option_snapshot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('clock,allow_early,closing,expected,cutoff', [
    ('07:29:59', True, False, 'ENTRY_SESSION_CLOSED', '07:30:00'),
    ('09:11:03', True, False, True, '09:25:00'),
    ('09:11:03', True, True, True, '09:25:00'),
    ('09:11:03', False, False, 'ENTRY_SESSION_CLOSED', '09:30:00'),
    ('09:25:00', True, False, 'ENTRY_SESSION_CLOSED', '09:30:00'),
    ('09:29:59', True, True, 'EXIT_SESSION_CLOSED', None),
    ('09:30:00', True, False, None, '16:15:00'),
])
@pytest.mark.parametrize('second_window', ['single', 'common', 'missing', 'disjoint'])
async def test_ibkr_native_order_windows_keep_the_early_and_regular_sessions_separate(
    clock, allow_early, closing, expected, cutoff, second_window
):
    target = ExecutionTarget(account_id='fixture', broker='IBKR', environment='PAPER', profile_id='fixture', expected_generation=1)
    spec, _ = inputs(target)
    day = '2026-12-14'
    def at(time):
        return datetime.fromisoformat(f'{day}T{time}').replace(tzinfo=ZoneInfo('America/New_York'))

    now = at(clock)
    scope = RunnerOptionContext.scope(target)
    binding = BrokerOptionBinding(adapter_id='ibkr_paper', adapter_version='fixture', environment='paper',
        account_scope=scope.account, canonical_id=spec.legs[0].contract.contract_id, broker_contract_id='fixture',
        local_symbol='fixture', exchange='SMART', qualified_at=utc_string(now), metadata_version='fixture')
    observed, expires = utc_string(now), utc_string(now+timedelta(minutes=5))
    start, end = utc_string(at('09:30:00')), utc_string(at('16:15:00'))
    early = OptionEarlySession(utc_string(at('07:30:00')), utc_string(at('09:25:00')))
    bindings = (binding,)
    sessions = (OptionTradingSession(binding.canonical_id, day, True, start, end, end, end, None, (), early),)
    if second_window != 'single':
        second = replace(binding, canonical_id=spec.legs[1].contract.contract_id, broker_contract_id='second')
        other = {
            'common': OptionEarlySession(utc_string(at('07:45:00')), utc_string(at('09:20:00'))),
            'missing': None,
            'disjoint': OptionEarlySession(utc_string(at('09:25:00')), utc_string(at('09:30:00'))),
        }[second_window]
        bindings += (second,)
        sessions += (replace(sessions[0], canonical_id=second.canonical_id, early_session=other),)
        if expected is True:
            if second_window == 'common':
                cutoff = '09:20:00'
            else:
                expected = 'EXIT_SESSION_CLOSED' if closing else 'ENTRY_SESSION_CLOSED'
                cutoff = '09:30:00'
        elif cutoff == '07:30:00':
            cutoff = '07:45:00' if second_window == 'common' else '09:30:00'
    calendar = OptionCalendar(scope, day, 'America/New_York', observed, expires, 'fixture',
        (OptionCalendarSource('https://example.com', observed, observed, expires, 'fixture'),),
        sessions)
    adapter = N(option_calendar=AsyncMock(return_value=calendar))
    with patch('src.broker_runner.option_open_quote.datetime', wraps=datetime) as runner_clock:
        runner_clock.now.return_value = now
        if type(expected) is str:
            with pytest.raises(OptionDomainError, match=expected) as failure:
                await ibkr_order_cutoff(adapter, scope, bindings, 2, closing=closing, allow_early=allow_early)
            if not closing:
                assert failure.value.evidence.session_open_at == utc_string(at(cutoff))
        else:
            assert await ibkr_order_cutoff(adapter, scope, bindings, 2, closing=closing, allow_early=allow_early) == (at(cutoff), expected)


@pytest.mark.asyncio
@pytest.mark.parametrize('native,code,status', [
    (BrokerContractError('Exact binding rejected'), 'BROKER_OPTIONS_CONTRACT_INVALID', 502),
    (BrokerCapabilityError('Native route unavailable'), 'unsupported_broker_capability', 409),
])
async def test_dispatch_native_refusals_preserve_typed_envelope_and_do_not_retry(native, code, status):
    from src.broker_runner.option_dispatch_routes import dispatch
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    _, command = inputs(target)
    service = N(submit=AsyncMock(side_effect=native))
    request = N(app=N(state=N(options_service_auth=N(authenticate=Mock()), option_dispatch_service=service)),
                headers={}, query_params={}, body=AsyncMock(return_value=command.model_dump_json().encode()))
    with pytest.raises(OptionDomainError) as error:
        await dispatch(request, False)
    assert (error.value.code, error.value.status, error.value.message) == (code, status, str(native))
    service.submit.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('halt', [None, 'daily', 'timed', 'unavailable', 'unconfigured', 'invalid'])
async def test_options_gate_requires_an_affirmative_global_halt(halt):
    from src.broker_runner.trading_gate import check_option_trading_gate

    scope = 'fixture'
    store = {
        'risk:global:adapter_scope:paper': None if halt == 'unconfigured' else scope,
        f'risk:global:halt:daily_active:{scope}': '1' if halt == 'daily' else '0',
        f'risk:global:halt:until:{scope}': ('invalid-time' if halt in {'invalid', 'daily'}
            else utc_string(datetime.now(timezone.utc)+timedelta(minutes=1)) if halt == 'timed' else None),
    }
    client = N(get=AsyncMock(side_effect=store.get))
    manager = N(get_client=AsyncMock(return_value=client,
        side_effect=TimeoutError('Risk store unavailable') if halt == 'unavailable' else None))
    if halt in {'daily', 'timed'}:
        with pytest.raises(OptionDomainError, match='ACCOUNT_HALTED'):
            await check_option_trading_gate(manager, None, profile_id='paper', adapter_id='paper')
    else:
        await check_option_trading_gate(manager, None, profile_id='paper', adapter_id='paper')
