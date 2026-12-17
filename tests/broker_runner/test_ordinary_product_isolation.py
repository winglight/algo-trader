"""All ordinary products use native identity and their own risk, never option admission."""
import asyncio
import json
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
from dataclasses import replace

import pytest
from algo_trader_broker_sdk import StockOrderRequest, FutureOrderRequest, PositionItem, TradeUpdate
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.admission_control import RunnerAdmissionControl
from src.broker_runner.ordinary_context import OrdinaryAccountAuthority
from src.broker_runner.position_limits import place_guarded


def fixture(symbol='AAPL', asset='STK', quantity=1, *, ib_account_mode=None):
    state = N(connected=True, connected_since=datetime.now(timezone.utc)-timedelta(seconds=2))
    environment = (ib_account_mode or 'paper').upper()
    active = N(adapter_id='ibkr_paper', manifest=lambda:N(environment=environment),
        connection_state_snapshot=lambda:state, submission_gate_version=1,
        get_account_summary=AsyncMock(return_value=[N(account='DU_TEST')]),
        get_positions=AsyncMock(return_value=[]), request_open_orders=AsyncMock(return_value=[]),
        request_open_orders_for_quantity_limit=AsyncMock(return_value=[]))
    active.qualify_contract=AsyncMock(side_effect=lambda contract:contract)
    profile = N(id='profile-uuid', current_broker_account_id='logical', revision=1, enabled=True,
                deleted_at=None, configuration_status='valid', adapter_type='ibkr_paper', environment='PAPER')
    repository = N(get_profile=AsyncMock(return_value=profile),
        account_view=AsyncMock(return_value=dict(profile_id='profile-uuid', broker_account_ref='DU_TEST',
            environment=environment, environment_source='USER_CONFIRMED')))
    async def forbidden(*args, **kwargs):raise AssertionError('Unrelated option authority was queried')
    selection = N(profiles=N(repository=repository), active_profile=lambda:'ibkr_paper', active_adapter=lambda:active,
        selected_profile=AsyncMock(return_value='ibkr_paper'), switch_guard=AsyncMock(),
        current_target=AsyncMock(side_effect=forbidden),guard=AsyncMock(side_effect=forbidden),
        capability_read=AsyncMock(side_effect=forbidden))
    limits = {"MNQ": 1, "QQQ": 40}
    redis = N(get=AsyncMock(side_effect=lambda key: json.dumps({"position_quantity_limits": limits})))
    control = RunnerAdmissionControl(selection, sessions=forbidden, redis_manager=N(get_client=AsyncMock(return_value=redis)),
        ordinary_context=OrdinaryAccountAuthority(selection, ib_account_mode=ib_account_mode))
    control._ordinary_account = AsyncMock(side_effect=forbidden)
    cls=StockOrderRequest if asset=='STK' else FutureOrderRequest
    request=cls(symbol=symbol,side='BUY',quantity=quantity,order_type='MKT',position_effect='OPEN',account='DU_TEST')
    sent=[]
    async def native(prepared,gate):
        await gate.prepare();gate.consume();sent.append(prepared);return 'accepted'
    active.place_stock_order_guarded=AsyncMock(side_effect=native)
    active.place_future_order_guarded=AsyncMock(side_effect=native)
    return control,active,request,state,profile,sent


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,asset', [('AAPL','STK'),('SPY','STK'),('TSLA','STK'),('MES','FUT'),('NQ','FUT'),('MNQ','FUT'),('QQQ','STK')])
async def test_all_products_dispatch_without_option_fence_policy_permissions_or_cash_budget(symbol,asset):
    control,active,request,_,_,sent=fixture(symbol,asset)
    async with control.ordinary(active,request) as target:
        assert await place_guarded(control,active,request,target)=='accepted'
    assert len(sent)==1 and sent[0].account=='DU_TEST'
    control.context.current_target.assert_not_awaited();control.context.guard.assert_not_awaited()
    control._ordinary_account.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['live', 'paper'])
async def test_ib_mode_uses_the_confirmed_native_account_for_ordinary_orders(mode):
    control, active, request, _, _, sent = fixture('MNQ', 'FUT', ib_account_mode=mode)
    account = control.context.profiles.repository.account_view.return_value

    async with control.ordinary(active, request) as target:
        assert target.environment == mode.upper()
        assert await place_guarded(control, active, request, target) == 'accepted'
    assert len(sent) == 1

    account['environment_source'] = 'UNKNOWN'
    with pytest.raises(OptionDomainError, match='BROKER_ACCOUNT_ENVIRONMENT_MISMATCH'):
        await control.verify_ordinary(active, request)
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,quantity,existing,error', [
    ('MNQ', 2, None, 'MAX_ORDER_QUANTITY'),
    ('MNQ', 1, 'position', 'MAX_SYMBOL_POSITION'),
    ('MNQ', 1, 'open-order', 'MAX_SYMBOL_POSITION'),
    ('MES', 1, None, 'FUTURE_LIVE_SYMBOL_UNSUPPORTED'),
])
async def test_live_futures_enforce_the_selected_mnq_limit(symbol, quantity, existing, error):
    control, active, request, _, _, sent = fixture(symbol, 'FUT', quantity, ib_account_mode='live')
    if existing == 'position':
        active.get_positions.return_value = [PositionItem('DU_TEST', 123, 'MNQ', 'FUT', 'CME', 'USD', 1, 30000)]
    elif existing == 'open-order':
        active.request_open_orders_for_quantity_limit.return_value = [TradeUpdate(adapter_id='ibkr_paper',
            adapter_order_id='88', message={'order': {'account': 'DU_TEST'},
                                            'contract': {'symbol': 'MNQ', 'secType': 'FUT'}})]
    with pytest.raises(OptionDomainError, match=error):
        await control.verify_ordinary(active, request)
    active.request_open_orders.assert_not_awaited()
    assert not sent


@pytest.mark.asyncio
async def test_live_mnq_without_a_configured_cap_keeps_native_checks():
    control, active, request, _, _, sent = fixture('MNQ', 'FUT', 2, ib_account_mode='live')
    redis = await control.redis_manager.get_client()
    redis.get.side_effect = None
    redis.get.return_value = json.dumps({'position_quantity_limits': {}})
    active.get_positions.return_value = [PositionItem('DU_TEST', 123, 'MNQ', 'FUT', 'CME', 'USD', 1, 30000)]

    async with control.ordinary(active, request) as target:
        assert await place_guarded(control, active, request, target) == 'accepted'
    assert len(sent) == 1
    active.request_open_orders_for_quantity_limit.assert_awaited()
    active.request_open_orders.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_send_reads_saved_quantity_again_for_the_selected_account():
    from src.risk_service.global_state import GlobalRiskCache
    from src.risk_service.routes import global_settings
    from tests.risk_service.test_account_identity_scope import Manager

    control, active, request, _, _, sent = fixture('MNQ', 'FUT', 2)
    control.redis_manager = manager = Manager()
    risk = N(app=N(state=N(redis_manager=manager)))
    await global_settings.update_global_settings(risk, {"position_quantity_limits": {"MNQ": 2}}, broker_account_id="logical")
    await global_settings.update_global_settings(risk, {"position_quantity_limits": {"MNQ": 5}}, broker_account_id="another")

    async with control.ordinary(active, request) as target:
        await global_settings.update_global_settings(risk, {"position_quantity_limits": {"MNQ": 1}}, broker_account_id="logical")
        with pytest.raises(OptionDomainError, match="MAX_ORDER_QUANTITY"):
            await place_guarded(control, active, request, target)

    assert not sent
    other_policy = await GlobalRiskCache(manager).load_settings(broker_account_id="another")
    assert other_policy.position_quantity_limits == {"MNQ": 5}


@pytest.mark.asyncio
async def test_live_futures_open_order_read_failure_cannot_reach_native_send():
    control, active, request, _, _, sent = fixture('MNQ', 'FUT', ib_account_mode='live')
    async with control.ordinary(active, request) as target:
        active.request_open_orders_for_quantity_limit.side_effect = TimeoutError('incomplete native download')
        with pytest.raises(TimeoutError, match='incomplete native download'):
            await place_guarded(control, active, request, target)
    assert not sent


@pytest.mark.asyncio
async def test_live_futures_reduction_uses_the_account_wide_open_order_snapshot():
    control, active, request, _, _, sent = fixture('MNQ', 'FUT', ib_account_mode='live')
    request = replace(request, side='SELL', position_effect='CLOSE', contract_id=123)
    active.get_positions.return_value = [PositionItem('DU_TEST', 123, 'MNQ', 'FUT', 'CME', 'USD', 1, 30000)]

    async with control.ordinary(active, request) as target:
        assert await place_guarded(control, active, request, target) == 'accepted'

    active.request_open_orders.assert_not_awaited()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_live_limit_amendment_cannot_exclude_another_clients_order_with_the_same_id():
    control, active, request, state, _, sent = fixture('MNQ', 'FUT', ib_account_mode='live')
    state.client_id = 40
    request = replace(request, order_type='LMT', limit_price=25000, adapter_order_id='9', client_order_id='entry')
    order = {'account': 'DU_TEST', 'action': 'BUY', 'openClose': 'O', 'clientId': 40, 'orderRef': 'entry'}
    contract = {'symbol': 'MNQ', 'secType': 'FUT'}
    own = TradeUpdate(adapter_id='ibkr_paper', adapter_order_id='9', message={'order': order, 'contract': contract})
    other = TradeUpdate(adapter_id='ibkr_paper', adapter_order_id='9',
                        message={'order': {**order, 'clientId': 41}, 'contract': contract})
    active.request_open_orders.return_value = [own]
    active.request_open_orders_for_quantity_limit.return_value = [own, other]

    with pytest.raises(OptionDomainError, match='ORDINARY_ORDER_IDENTITY_MISMATCH'):
        await control.verify_ordinary(active, request)
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,asset,quantity',[('MNQ','FUT',2),('QQQ','STK',41)])
async def test_explicit_quantity_caps_remain_native_hard_limits(symbol,asset,quantity):
    control,active,request,*_=fixture(symbol,asset,quantity)
    with pytest.raises(OptionDomainError,match='MAX_ORDER_QUANTITY'):
        async with control.ordinary(active,request):pytest.fail('cap must reject')


@pytest.mark.asyncio
async def test_combined_mnq_quantity_is_serialized_across_two_strategies():
    control,active,request,_,_,sent=fixture('MNQ','FUT')
    async def native(prepared,gate):
        await gate.prepare();gate.consume();sent.append(prepared)
        active.request_open_orders.return_value=[TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='1',
            message={'order':{'account':'DU_TEST'},'contract':{'symbol':'MNQ','secType':'FUT'}})]
        return 'accepted'
    active.place_future_order_guarded.side_effect=native
    async def submit():
        async with control.ordinary(active,replace(request)) as target:
            return await place_guarded(control,active,request,target)
    results=await asyncio.gather(submit(),submit(),return_exceptions=True)
    assert results.count('accepted')==1 and len(sent)==1
    assert sum(isinstance(r,OptionDomainError) and r.code=='MAX_SYMBOL_POSITION' for r in results)==1


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['account','connection','profile','environment','fingerprint'])
async def test_native_preparation_cannot_cross_account_connection_or_payload_changes(change):
    control,active,request,state,profile,sent=fixture('MES','FUT')
    async def native(prepared,gate):
        await gate.prepare()
        if change=='account':control.context.profiles.repository.account_view.return_value['broker_account_ref']='OTHER'
        elif change=='connection':control.ordinary_context.connection_notice('disconnected',{})
        elif change=='profile':control.context.active_profile=lambda:'other'
        elif change=='environment':active.manifest=lambda:N(environment='LIVE')
        elif change=='fingerprint':prepared.quantity=2
        # Account selection is independently re-read before native submission;
        # registry-only changes are detected by the asynchronous guard.
        if change=='account':await control.ordinary_context.guard(awaited_target)
        gate.consume();sent.append(prepared)
    active.place_future_order_guarded.side_effect=native
    async with control.ordinary(active,request) as awaited_target:
        with pytest.raises(OptionDomainError):await place_guarded(control,active,request,awaited_target)
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize('asset,symbol', [('STK','AAPL'),('FUT','MES')])
async def test_unlimited_symbol_closes_still_prove_actual_reducing_position(asset,symbol):
    control,active,request,*_=fixture(symbol,asset)
    request=replace(request,side='SELL',position_effect='CLOSE',contract_id=123)
    active.get_positions.return_value=[PositionItem('DU_TEST',123,symbol,asset,'CME','USD',1,100)]
    async with control.ordinary(active,request):pass
    with pytest.raises(OptionDomainError):
        async with control.ordinary(active,replace(request,quantity=2)):pytest.fail('close cannot cross flat')


@pytest.mark.asyncio
@pytest.mark.parametrize(('effect_flag', 'reference', 'quantity', 'error'), [
    (None, 'stp-owned', 1, None),
    ('C', 'stp-owned', 1, None),
    ('O', 'stp-owned', 1, 'ORDINARY_ORDER_IDENTITY_MISMATCH'),
    (None, 'stp-other', 1, 'ORDINARY_ORDER_IDENTITY_MISMATCH'),
    (None, 'stp-owned', 2, 'FUTURE_REDUCTION_UNCONFIRMED'),
])
async def test_ibkr_paper_managed_stop_amendment_checks_native_identity_and_reducing_capacity(
    effect_flag, reference, quantity, error,
):
    control, active, request, _, _, sent = fixture('MNQ', 'FUT', ib_account_mode='paper')
    request = replace(request, side='SELL', position_effect='CLOSE', contract_id=123, quantity=quantity,
                      order_type='STP', stop_price=26700.5, adapter_order_id='9', client_order_id='stp-owned',
                      adapter_parameters={'managedStopAmendment': 'strategy'})
    order = {'account': 'DU_TEST', 'action': 'SELL', 'orderType': 'STP', 'orderRef': reference,
             'totalQuantity': 1, 'auxPrice': 26440}
    if effect_flag is not None:
        order['openClose'] = effect_flag
    active.get_positions.return_value = [PositionItem('DU_TEST', 123, 'MNQ', 'FUT', 'CME', 'USD', 1, 26600)]
    active.request_open_orders.return_value = [TradeUpdate(
        adapter_id='ibkr_paper', adapter_order_id='9', status='PreSubmitted', filled=0, remaining=1,
        message={'order': order, 'contract': {'symbol': 'MNQ', 'secType': 'FUT', 'conId': 123}},
    )]

    if error:
        with pytest.raises(OptionDomainError, match=error):
            await control.verify_ordinary(active, request)
        assert not sent
    else:
        async with control.ordinary(active, request) as target:
            assert await place_guarded(control, active, request, target) == 'accepted'
        assert len(sent) == 1 and sent[0].stop_price == 26700.5


@pytest.mark.asyncio
async def test_option_order_id_cannot_be_reused_as_a_stock_modification():
    control,active,request,*_=fixture()
    request=replace(request,adapter_order_id='9')
    active.request_open_orders.return_value=[TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='9',message={
        'order':{'account':'DU_TEST','action':'BUY','openClose':'O'},
        'contract':{'symbol':'AAPL','secType':'OPT'}})]
    with pytest.raises(OptionDomainError,match='ORDINARY_ORDER_IDENTITY_MISMATCH'):
        async with control.ordinary(active,request):pytest.fail('option order must remain in its own domain')


@pytest.mark.asyncio
@pytest.mark.parametrize('asset,symbol', [('STK','AAPL'),('FUT','MES')])
async def test_option_contract_id_cannot_be_disguised_as_an_ordinary_product(asset,symbol):
    control,active,request,_,_,sent=fixture(symbol,asset)
    request=replace(request,contract_id=123)
    active.qualify_contract.side_effect=None
    active.qualify_contract.return_value=dict(conId=123,symbol=symbol,secType='OPT',currency='USD')
    async with control.ordinary(active,request) as target:
        with pytest.raises(OptionDomainError,match='ORDINARY_CONTRACT_IDENTITY_MISMATCH'):
            await place_guarded(control,active,request,target)
    assert not sent


@pytest.mark.asyncio
async def test_fractional_stock_close_uses_native_position_without_a_cash_gate():
    control,active,request,*_=fixture()
    request=replace(request,side='SELL',quantity=.5,position_effect='CLOSE',contract_id=123)
    active.get_positions.return_value=[PositionItem('DU_TEST',123,'AAPL','STK','SMART','USD',.5,100)]
    async with control.ordinary(active,request):pass


@pytest.mark.asyncio
async def test_qqq_partial_fill_limit_modification_counts_only_unfilled_quantity():
    control,active,request,_,_,sent=fixture('QQQ','STK',40)
    request=replace(request,order_type='LMT',limit_price=500,adapter_order_id='9')
    active.get_positions.return_value=[PositionItem('DU_TEST',123,'QQQ','STK','SMART','USD',10,500)]
    active.request_open_orders.return_value=[TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='9',filled=10,remaining=30,
        message={'order':{'account':'DU_TEST','action':'BUY','openClose':'O','totalQuantity':40,'orderType':'LMT'},
                 'contract':{'symbol':'QQQ','secType':'STK','conId':123}})]
    async with control.ordinary(active,request) as target:
        assert await place_guarded(control,active,request,target)=='accepted'
    assert len(sent)==1


@pytest.mark.asyncio
@pytest.mark.parametrize('asset', ['STK','FUT'])
async def test_native_ordinary_cancellation_does_not_query_option_fence(asset):
    from src.broker_runner.future_reduction import FutureReductionCancellation
    control,active,*_=fixture()
    active.request_open_orders.return_value=[TradeUpdate(adapter_id='ibkr_paper',adapter_order_id='9',
        message={'order':{'account':'DU_TEST'},'contract':{'secType':asset}})]
    async with control.ordinary(active,FutureReductionCancellation('9')) as scope:
        assert scope.native_account=='DU_TEST'
    control._ordinary_account.assert_not_awaited()

@pytest.mark.asyncio
async def test_real_profile_uuid_is_required_instead_of_public_selection_name():
    control,active,request,_,profile,sent=fixture('MNQ','FUT')
    assert profile.id != control.context.active_profile()
    async with control.ordinary(active,request) as target:
        assert await place_guarded(control,active,request,target)=='accepted'
    assert len(sent)==1
    # Another profile's account must remain rejected, even if its FK happens
    # to equal the selected profile's public name.
    control.context.profiles.repository.account_view.return_value['profile_id']='ibkr_paper'
    with pytest.raises(OptionDomainError,match='ACCOUNT_REGISTRY_UNAVAILABLE'):
        async with control.ordinary(active,request):pytest.fail('foreign account must reject')
    assert len(sent)==1

@pytest.mark.asyncio
async def test_native_send_rechecks_loss_protection_and_still_allows_reductions():
    from ati_shared_sdk.common.broker.errors import BrokerError
    control,active,request,_,_,sent=fixture('MNQ','FUT')
    control.trading_gate=AsyncMock()
    async with control.ordinary(active,request) as target:
        control.trading_gate.side_effect=BrokerError('loss protection',code='risk_global_halt')
        with pytest.raises(BrokerError,match='loss protection'):
            await place_guarded(control,active,request,target)
    assert not sent


@pytest.mark.asyncio
async def test_future_boundary_runs_at_native_gate_consume_and_can_prevent_send():
    control, active, request, _, _, sent = fixture("MNQ", "FUT")
    reached = []

    async def native(prepared, gate):
        await gate.prepare()
        assert not reached
        gate.consume()
        sent.append(prepared)

    def expire():
        reached.append("consume")
        raise TimeoutError("preparation deadline expired")

    active.place_future_order_guarded.side_effect = native
    async with control.ordinary(active, request) as target:
        with pytest.raises(TimeoutError, match="deadline"):
            await place_guarded(control, active, request, target, before_native_send=expire)
    assert reached == ["consume"]
    assert sent == []
