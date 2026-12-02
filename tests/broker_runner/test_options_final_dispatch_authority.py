from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerConnectionError, BrokerContractError, BrokerCapabilityError
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionContractKey, OptionMarketSnapshot, OptionQuote
from ati_shared_sdk.app_logging.setup import JSONFormatter
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.option_dispatch import GuardedOptionDispatch
from src.broker_runner.options_context import RunnerOptionContext
from tests.orders.test_options_groups_mariadb import inputs, closing, rehash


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
@pytest.mark.parametrize('action, failure, renew_quote', [
    (action, failure, False) for action in ('OPEN', 'CLOSE')
    for failure in (None, 'denied', 'changed_contract', 'early_check', 'late_cancel')
] + [('OPEN', 'global_halt', False)] + [('CLOSE', failure, True) for failure in (
    None, 'crossed_limit', 'debit_crossed_limit', 'missing', 'stale')])
async def test_preparation_has_no_authority_and_final_native_boundary_still_checks_every_command(action, failure, renew_quote, caplog):
    target = ExecutionTarget(account_id='fixture', broker='IBKR' if renew_quote else 'ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, command = inputs(target)
    if action == 'CLOSE':
        command, _ = closing(command, target)
        if failure == 'debit_crossed_limit':
            wire = command.model_dump(mode='json')
            wire['order_group']['signed_limit'] = '1.3'
            command = rehash(wire)
    scope = RunnerOptionContext.scope(target)
    expiry = utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))
    from ati_shared_sdk.common.options.residual import execution_structure
    shape = N(structure=execution_structure(spec.legs, closing=action != 'OPEN'), route='NATIVE',
              capability=N(status='IMPLEMENTED'), net_tick='0.01', native_combo=True)
    feed = 'IBKR_LIVE' if renew_quote else 'INDICATIVE'
    caps = N(scope=scope, observed_at=utc_string(datetime.now(timezone.utc)), expires_at=expiry,
             shapes=[shape], feeds=[feed], quotes=N(status='IMPLEMENTED'), revision='cap')
    resolved = {}
    for frozen, leg in zip(command.bindings, spec.legs):
        binding = BrokerOptionBinding(adapter_id='alpaca_paper', adapter_version='fixture', environment='paper',
            account_scope=target.account_id, canonical_id=frozen.contract_id, broker_contract_id=frozen.provider_contract_id,
            local_symbol=frozen.local_symbol, exchange=frozen.exchange, qualified_at=frozen.qualified_at,
            metadata_version='fixture')
        resolved[frozen.provider_contract_id] = N(status='EXACT', canonical_id=frozen.contract_id, binding=binding,
            contract=N(key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'}))))
    async def resolve(target, adapter, native, symbol):
        orders.authorize_option.assert_not_awaited()
        return resolved[native]
    approval = N(spec=spec, market=N(feed=feed, capability_revision='cap',
        expires_at=utc_string(datetime.now(timezone.utc) - timedelta(seconds=1))),
        valid_until=expiry, check=Mock(), needs_native_quote_check=lambda _command: renew_quote)
    if failure == 'late_cancel':
        approval.check.side_effect = [None, OptionDomainError('CANCEL_PENDING', 'cancel before native send')]
    if failure == 'changed_contract':
        changed = spec.legs[0].model_copy(update={'contract': spec.legs[0].contract.model_copy(update={'strike': '599'})})
        approval.spec = spec.model_copy(update={'legs': [changed, *spec.legs[1:]]})
    orders = N(authorize_option=AsyncMock(return_value=approval))
    if failure == 'denied':
        orders.authorize_option.side_effect = OptionDomainError('WRITER_FENCED', 'late writer change')
    repository = N(receipt=AsyncMock(return_value=None), begin=AsyncMock(), finish=AsyncMock(), retain_native=AsyncMock())
    active = N(adapter_id='alpaca_paper', bind_option_account=Mock(), option_capabilities=AsyncMock(return_value=caps))
    native_books = []
    if renew_quote:
        active.option_native_preparation_version = 1
        async def snapshot(request):
            repository.retain_native.assert_awaited_once()
            assert request.purpose == 'PROTECTION' and request.feed == feed
            now = datetime.now(timezone.utc)
            quote_at = now - timedelta(seconds=20) if failure == 'stale' else now
            long_bbo = ('4', '4.1') if failure == 'crossed_limit' else ('2', '2.1')
            short_bbo = ('3', '3.1') if failure == 'debit_crossed_limit' else ('1', '1.1')
            quotes = tuple(OptionQuote(canonical_id=leg.contract.contract_id,
                bid=bbo[0], ask=bbo[1],
                bid_size=1, ask_size=1, quote_at=utc_string(quote_at), received_at=utc_string(now),
                provider='IBKR', feed=feed, quality='EXECUTABLE', entitlement_scope='fixture',
                delta=None, gamma=None, vega_per_vol_point=None, theta_per_day=None, iv_decimal=None,
                greeks_source=None, greeks_as_of=None, oi=None, oi_date=None) for leg, bbo in zip(spec.legs, (long_bbo, short_bbo)))
            missing = tuple(q.canonical_id for q in quotes) if failure == 'missing' else ()
            book = OptionMarketSnapshot('refresh', () if missing else tuple(reversed(quotes)), missing, not missing, 0, utc_string(now))
            native_books.append(book)
            return book
        active.option_snapshot = AsyncMock(side_effect=snapshot)
    sent = []
    acknowledgement = N(status='NEW')
    async def guarded(scope, native, *, authorize, check_authority, **kwargs):
        if failure == 'early_check':
            check_authority()
        await authorize()
        if renew_quote:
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
         patch('src.broker_runner.option_dispatch.dataclass_to_payload', side_effect=lambda value:
               {} if value is acknowledgement else dataclass_to_payload(value)), \
         patch('src.broker_runner.option_dispatch.OptionDispatchReceipt', return_value=receipt):
        if failure:
            expected = {'denied': 'WRITER_FENCED', 'changed_contract': 'CONTRACT_BINDING_CHANGED', 'global_halt': 'ACCOUNT_HALTED',
                        'early_check': 'DISPATCH_AUTHORITY_UNAVAILABLE', 'late_cancel': 'OPTION_DISPATCH_UNKNOWN',
                        'crossed_limit': 'OPTION_DISPATCH_UNKNOWN', 'debit_crossed_limit': 'OPTION_DISPATCH_UNKNOWN',
                        'missing': 'OPTION_DISPATCH_UNKNOWN', 'stale': 'OPTION_DISPATCH_UNKNOWN'}[failure]
            with pytest.raises(OptionDomainError, match=expected) as exc:
                await service.submit(command)
            assert not sent
            if renew_quote:
                assert exc.value.__cause__.code == (
                    'PRICE_POLICY_EXCEEDED' if failure in {'crossed_limit', 'debit_crossed_limit'} else 'EXIT_BLOCKED_PRICE')
            if failure == 'late_cancel' or renew_quote:
                repository.begin.assert_awaited_once()
                repository.finish.assert_awaited_once_with(command)
            else:
                repository.begin.assert_not_awaited()
        else:
            # The native acknowledgement is a synthetic fixture, never broker evidence.
            assert await service.submit(command) is receipt
            assert len(sent) == 1
            assert [leg.position_effect for leg in sent[0].legs] == [action, action]
            if renew_quote:
                assert sent[0].signed_limit == command.order_group.signed_limit
            orders.authorize_option.assert_awaited_once_with(command)
            repository.begin.assert_awaited_once()
        if renew_quote:
            active.option_snapshot.assert_awaited_once()
        events = [r for r in caplog.records if getattr(r, 'event', None) == 'broker.options.close_price_rejected']
        if failure in {'crossed_limit', 'debit_crossed_limit'}:
            event, = events
            assert event.reason_code == 'PRICE_POLICY_EXCEEDED'
            rendered = json.loads(JSONFormatter().format(event))
            assert rendered['quotes'] == event.quotes and 'execution_target' not in rendered and 'account_id' not in rendered
            expected_values = ('2.9', '-2.8') if failure == 'crossed_limit' else ('-1.1', '1.2')
            assert (event.liquidation_value, event.signed_boundary) == expected_values
            assert (event.order_group_id, event.signed_limit) == (command.order_group.order_group_id, command.order_group.signed_limit)
            assert (event.net_tick, event.max_exit_slippage, event.feed) == ('0.01', '0.1', feed)
            by_contract = {q.canonical_id: q for q in native_books[0].quotes}
            for leg, detail in zip(spec.legs, event.quotes, strict=True):
                q = by_contract[leg.contract.contract_id]
                assert detail == dict(leg_id=leg.leg_id, contract_id=q.canonical_id, ratio=leg.ratio,
                                      bid=q.bid, ask=q.ask, as_of=q.quote_at, received_at=q.received_at)
        else:
            assert not events
        if action == 'OPEN' and failure in {None, 'global_halt', 'late_cancel'}:
            trading_gate.assert_awaited_once_with(target.profile_id, active.adapter_id)
        else:
            trading_gate.assert_not_awaited()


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
