from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk.dto import FutureOrderRequest, PositionItem, StockOrderRequest, TradeUpdate
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.future_reduction import verify_future_reduction
from src.broker_runner.admission_control import RunnerAdmissionControl
from src.broker_runner.account_security import account_ref_hash


def setup():
    request = FutureOrderRequest(symbol='MNQ', side='BUY', quantity=2, order_type='MKT',
        position_effect='CLOSE', contract_id=815824267, local_symbol='MNQZ6', account='DU123')
    position = PositionItem(account='DU123', contract_id=815824267, symbol='MNQ', sec_type='FUT',
        exchange='CME', currency='USD', position=-2, avg_cost=29831, local_symbol='MNQZ6')
    active = SimpleNamespace(request_open_orders=AsyncMock(return_value=[]),
        get_positions=AsyncMock(return_value=[position]))
    return active, request, position


@pytest.mark.asyncio
async def test_native_futures_close_uses_exact_position_and_open_orders():
    active, request, _ = setup()
    await verify_future_reduction(active, request)
    active.get_positions.assert_awaited_once_with()
    active.request_open_orders.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_native_protection_and_tightening_do_not_release_opening_fence():
    active, request, _ = setup()
    stop = replace(request, order_type='STP', stop_price=30000)
    await verify_future_reduction(active, stop)
    active.request_open_orders.return_value = [TradeUpdate(adapter_id='ibkr_paper', adapter_order_id='77',
        remaining=2, filled=0, message={'order': {'account':'DU123','action':'BUY','orderType':'STP',
        'totalQuantity':2,'auxPrice':30000},'contract': {'conId':815824267,'secType':'FUT'}})]
    await verify_future_reduction(active, replace(stop, adapter_order_id='77', stop_price=29950))
    for invalid in [replace(stop,adapter_order_id='77',stop_price=30050),
                    replace(stop,adapter_order_id='78'), replace(stop,adapter_order_id='77',quantity=1)]:
        with pytest.raises(OptionDomainError):
            await verify_future_reduction(active, invalid)
    # The native protective stop consumes capacity until confirmed cancelled.
    with pytest.raises(OptionDomainError):
        await verify_future_reduction(active, request)


@pytest.mark.asyncio
async def test_owned_stop_uses_remaining_native_capacity_and_allows_user_price_edit():
    active, request, _ = setup()
    request = replace(request, order_type='STP', stop_price=30050, quantity=3, adapter_order_id='77',
                      client_order_id='stp-owned', adapter_parameters={'managedStopAmendment': 'user'})
    active.request_open_orders.return_value = [TradeUpdate(
        adapter_id='ibkr_paper', adapter_order_id='77', status='PreSubmitted', remaining=2, filled=1,
        message={'order': {'account': 'DU123', 'action': 'BUY', 'orderType': 'STP', 'orderRef': 'stp-owned',
                           'totalQuantity': 3, 'auxPrice': 30000}, 'contract': {'conId': 815824267, 'secType': 'FUT'}},
    )]
    await verify_future_reduction(active, request)
    await verify_future_reduction(active, replace(request, quantity=2))
    for invalid in (replace(request, client_order_id='stp-other'), replace(request, quantity=4),
                    replace(request, adapter_parameters={'managedStopAmendment': 'strategy'})):
        with pytest.raises(OptionDomainError):
            await verify_future_reduction(active, invalid)


@pytest.mark.asyncio
async def test_fenced_cancellation_requires_exact_native_account_and_future():
    from src.broker_runner.future_reduction import FutureReductionCancellation, verify_future_cancellation
    active, _, _ = setup()
    active.request_open_orders.return_value = [TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='77',
        message={'order':{'account':'DU123'},'contract':{'secType':'FUT'}})]
    await verify_future_cancellation(active, FutureReductionCancellation('77','DU123'))
    for req in [FutureReductionCancellation('78','DU123'),FutureReductionCancellation('77','OTHER')]:
        with pytest.raises(OptionDomainError):await verify_future_cancellation(active, req)


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [dict(position_effect='OPEN'), dict(position_effect='REVERSE'),
    dict(order_type='LMT'), dict(contract_id=None), dict(account=None), dict(adapter_order_id='12'),
    dict(quantity=3), dict(quantity=0), dict(quantity=1.5), dict(quantity=float('nan')), dict(side='SELL')])
async def test_unproven_or_excess_close_is_blocked(changes):
    active, request, _ = setup()
    with pytest.raises(OptionDomainError):
        await verify_future_reduction(active, replace(request, **changes))


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [dict(account='OTHER'), dict(contract_id=999), dict(local_symbol='MNQH7'),
    dict(sec_type='STK'), dict(position=0), dict(position=2), dict(position=float('nan'))])
async def test_native_position_scope_and_direction_are_required(changes):
    active, request, position = setup()
    active.get_positions.return_value = [replace(position, **changes)]
    with pytest.raises(OptionDomainError, match='FUTURE_REDUCTION_UNCONFIRMED'):
        await verify_future_reduction(active, request)


@pytest.mark.asyncio
@pytest.mark.parametrize('identity,account,side,remaining,allowed', [
    (815824267, 'DU123', 'BUY', 1, False), (815824267, 'DU123', 'BUY', 2, False),
    (815824267, 'OTHER', 'BUY', 2, True), (999, 'DU123', 'BUY', 2, True),
    (None, 'DU123', 'BUY', 2, False), (815824267, None, None, 2, False),
])
async def test_native_active_orders_reserve_reducing_capacity(identity, account, side, remaining, allowed):
    active, request, _ = setup()
    active.request_open_orders.return_value = [TradeUpdate(adapter_id='ibkr_paper', adapter_order_id='123',
        remaining=remaining, message={'order': {'account': account, 'action': side}, 'contract': {'conId': identity}})]
    if allowed:
        await verify_future_reduction(active, request)
    else:
        with pytest.raises(OptionDomainError, match='FUTURE_REDUCTION_UNCONFIRMED'):
            await verify_future_reduction(active, request)


@pytest.mark.asyncio
async def test_native_snapshot_failure_never_authorizes_close():
    active, request, _ = setup()
    active.get_positions.side_effect = TimeoutError('native positions unavailable')
    with pytest.raises(TimeoutError):
        await verify_future_reduction(active, request)


@pytest.mark.asyncio
async def test_native_snapshot_age_is_bounded(monkeypatch):
    active, request, _ = setup()
    ticks = iter([0.0, 5.1])
    monkeypatch.setattr('src.broker_runner.future_reduction.time', SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(OptionDomainError, match='expired'):
        await verify_future_reduction(active, request)


@pytest.mark.asyncio
async def test_stock_close_cannot_use_future_reduction_path():
    active, _, _ = setup()
    with pytest.raises(OptionDomainError, match='ACCOUNT_ADMISSION_REQUIRED'):
        await verify_future_reduction(active, StockOrderRequest(symbol='SPY', side='SELL', quantity=1,
            order_type='MKT', position_effect='CLOSE', account='DU123'))


@pytest.mark.asyncio
async def test_ordinary_identity_and_close_checks_do_not_consult_option_account_fence():
    active, request, position = setup()
    active.adapter_id = 'ibkr_paper'
    active.manifest = lambda: SimpleNamespace(environment='PAPER')
    active.get_account_summary = AsyncMock(return_value=[SimpleNamespace(account='DU123')])
    active.connection_state_snapshot = lambda: SimpleNamespace(connected=True, connected_since=connected_at)
    connected_at = datetime.now(timezone.utc)
    native_hash = account_ref_hash('options:IBKR:PAPER', 'DU123')
    profile_hash = account_ref_hash('ibkr_paper', 'DU123')
    class Session:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def execute(self, sql, parameters):
            values = ([{'native_identity_hash': native_hash, 'profile_identity_hash': profile_hash}]
                if 'broker_account_admission_fence' in sql else [{'broker_account_ref_hash': profile_hash}])
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: values))
    profile = SimpleNamespace(id='profile', enabled=True, deleted_at=None, configuration_status='valid',
        adapter_type='ibkr_paper', environment='PAPER', current_broker_account_id='selected')
    runtime = SimpleNamespace(switch_guard=AsyncMock(), active_profile=lambda: 'profile',
        selected_profile=AsyncMock(return_value='profile'), active_adapter=lambda: active,
        profiles=SimpleNamespace(repository=SimpleNamespace(get_profile=AsyncMock(return_value=profile),
            account_view=AsyncMock(return_value={'profile_id': 'profile', 'broker_account_ref': 'DU123',
                'broker_account_ref_hash': profile_hash}))))
    control = RunnerAdmissionControl(runtime, sessions=Session)
    async with control.ordinary(active, request):
        assert control._writes.locked()
        assert request.account == position.account
    async with control.ordinary(active, replace(request, position_effect='OPEN')):
        assert control._writes.locked()
    with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
        async with control.ordinary(active, replace(request, account='OTHER')):
            pytest.fail('another account must remain fenced')


@pytest.mark.asyncio
async def test_native_future_limit_exit_and_exact_repricing_remain_reducing():
    active,request,_=setup()
    request=replace(request,order_type='LMT',limit_price=29000)
    await verify_future_reduction(active,request)
    active.request_open_orders.return_value=[TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='77',filled=0,remaining=2,
        message={'order':{'account':'DU123','action':'BUY','orderType':'LMT','totalQuantity':2},
                 'contract':{'conId':815824267,'secType':'FUT'}})]
    await verify_future_reduction(active,replace(request,adapter_order_id='77',limit_price=29001))
