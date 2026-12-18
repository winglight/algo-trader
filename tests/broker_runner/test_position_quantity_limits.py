import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest
from algo_trader_broker_sdk import FutureOrderRequest,StockOrderRequest,PositionItem,TradeUpdate
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.position_limits import verify_quantity
from src.broker_runner.admission_control import RunnerAdmissionControl


def fixture(symbol='MNQ',quantity=1,held=0,*,pending=False):
    target=ExecutionTarget(account_id='paper',broker='IBKR',environment='PAPER',profile_id='ibkr_paper',expected_generation=7)
    redis = N(get=AsyncMock(return_value=json.dumps({"position_quantity_limits": {"MNQ": 1, "QQQ": 40}})))
    asset='FUT' if symbol=='MNQ' else 'STK'
    positions=[] if not held else [PositionItem('DU_TEST',123,symbol,asset,'CME','USD',held,30000)]
    native_orders=[N(message={'order':{'account':'DU_TEST'},'contract':{'symbol':symbol,'secType':asset}})] if pending else []
    adapter=N(adapter_id='ibkr_paper',manifest=lambda:N(environment='PAPER'),get_positions=AsyncMock(return_value=positions),
              request_open_orders=AsyncMock(side_effect=lambda:list(native_orders)))
    runtime=N(active_profile=lambda:'ibkr_paper',current_target=AsyncMock(return_value=target),
              scope=lambda t:t,guard=AsyncMock(return_value=(adapter,'DU_TEST')),repository=N(sessions=None))
    control=RunnerAdmissionControl(runtime,redis_manager=N(get_client=AsyncMock(return_value=redis)))
    cls=FutureOrderRequest if symbol=='MNQ' else StockOrderRequest
    request=cls(symbol=symbol,side='BUY',quantity=quantity,order_type='MKT',account='DU_TEST',position_effect='OPEN')
    # This unit exercises only quantity accounting. Its independent native
    # identity port has no option policy, budget or permission dependency.
    control.ordinary_context=runtime
    return control,adapter,request,target,native_orders


@pytest.mark.asyncio
@pytest.mark.parametrize('symbol,quantity,held,allowed',[
    ('MNQ',1,0,True),('MNQ',2,0,False),('MNQ',1,1,False),('MNQ',1,-1,False),
    ('QQQ',40,0,True),('QQQ',41,0,False),('QQQ',20,20,True),('QQQ',40,1,False)])
async def test_only_order_and_combined_native_quantities_are_limited(symbol,quantity,held,allowed):
    control,adapter,request,target,_=fixture(symbol,quantity,held)
    # There is deliberately no cash, margin, option permission or account-budget port.
    if allowed: assert await verify_quantity(control,adapter,request,target)==target
    else:
        with pytest.raises(OptionDomainError): await verify_quantity(control,adapter,request,target)


@pytest.mark.asyncio
async def test_pending_unknown_send_and_restart_continue_to_occupy_the_instrument_slot():
    control,adapter,request,target,_=fixture(pending=True)
    for actor in [control,RunnerAdmissionControl(control.context,redis_manager=control.redis_manager,
                                               ordinary_context=control.ordinary_context)]:
        with pytest.raises(OptionDomainError,match='MAX_SYMBOL_POSITION'):
            await verify_quantity(actor,adapter,request,target)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_evidence", ["order", "metadata", "managed_ref"])
async def test_copilot_admits_against_held_quantity_with_a_native_protective_stop(close_evidence):
    control, adapter, request, target, native_orders = fixture(held=1)
    request.adapter_parameters["executionContext"] = {"copilotTask": {"taskId": "fixture", "revision": 1}}
    contract = {"symbol": "MNQ", "secType": "FUT", "conId": 123}
    close = TradeUpdate(
        "ibkr_paper", "481350", status="PreSubmitted", filled=0, remaining=1,
        message={"order": {"account": "DU_TEST", "action": "SELL", "orderType": "STP",
                           "openClose": "C" if close_evidence == "order" else "",
                           "orderRef": "stp-" + "a" * 32 if close_evidence == "managed_ref" else ""},
                 "contract": contract},
        adapter_metadata={"schemaVersion": 1, "native": {"openClose": "C"}} if close_evidence == "metadata" else None,
    )
    native_orders.append(close)

    with pytest.raises(OptionDomainError, match="would total 2, above the configured maximum 1"):
        await verify_quantity(control, adapter, request, target)
    redis = await control.redis_manager.get_client()
    redis.get.return_value = json.dumps({"position_quantity_limits": {"MNQ": 2}})
    assert await verify_quantity(control, adapter, request, target) == target
    close.remaining = 2
    with pytest.raises(OptionDomainError, match="Native closing orders can exceed the position"):
        await verify_quantity(control, adapter, request, target)
    close.remaining = 1

    adapter.get_positions.return_value = []
    with pytest.raises(OptionDomainError, match="COPILOT_CLOSE_ORDER_WORKING"):
        await verify_quantity(control, adapter, request, target)
    close.status, close.filled, close.remaining = "Filled", 1, 0
    assert await verify_quantity(control, adapter, request, target) == target

    native_orders.append(TradeUpdate(
        "ibkr_paper", "496201", status="Submitted", filled=0, remaining=1,
        message={"order": {"account": "DU_TEST", "action": "BUY", "openClose": "O"}, "contract": contract},
    ))
    with pytest.raises(OptionDomainError, match="MAX_SYMBOL_POSITION"):
        await verify_quantity(control, adapter, request, target)
    # A reported opening fill can precede its position callback. It must not
    # release the instrument merely because the positions read is still flat.
    native_orders[-1].status, native_orders[-1].filled, native_orders[-1].remaining = "Filled", 1, 0
    with pytest.raises(OptionDomainError, match="MAX_SYMBOL_POSITION"):
        await verify_quantity(control, adapter, request, target)


@pytest.mark.asyncio
async def test_copilot_additions_require_an_account_quantity_limit():
    control, adapter, request, target, _ = fixture(held=1)
    request.adapter_parameters["executionContext"] = {"copilotTask": {"taskId": "fixture", "revision": 1}}
    redis = await control.redis_manager.get_client()
    redis.get.return_value = "{}"
    with pytest.raises(OptionDomainError, match="COPILOT_POSITION_LIMIT_UNCONFIGURED"):
        await verify_quantity(control, adapter, request, target)
    adapter.get_positions.return_value = []
    assert await verify_quantity(control, adapter, request, target) == target


@pytest.mark.asyncio
@pytest.mark.parametrize("side,held,limits,violation", [
    ("BUY", 1, {"max_net": 2}, None),
    ("BUY", 1, {"max_net": 1}, "EE net limit"),
    ("BUY", 1, {"max_long": 1, "max_short": 5}, "EE directional limit"),
    ("SELL", -1, {"max_long": 1, "max_short": 2}, None),
    ("SELL", -1, {"max_short": 1}, "EE directional limit"),
])
async def test_copilot_reads_the_saved_ee_limits_with_asset_exits_disabled(side, held, limits, violation):
    control, adapter, request, target, native_orders = fixture(held=held)
    request.side = side
    request.adapter_parameters["executionContext"] = {"copilotTask": {"taskId": "fixture", "revision": 1}}
    native_orders.append(TradeUpdate(
        "ibkr_paper", "481350", status="PreSubmitted", remaining=1,
        message={"order": {"account": "DU_TEST", "action": "SELL" if held > 0 else "BUY", "openClose": "C"},
                 "contract": {"symbol": "MNQ", "secType": "FUT", "conId": 123}},
    ))
    redis = await control.redis_manager.get_client()
    redis.get.return_value = "{}"
    rows = [
        {"enabled": True, "notes": 'exit_config: {"strategy_id":"other"}', "position_limit": '{"max_net":0}'},
        {"enabled": False, "notes": 'exit_config: {"asset_position_limits_only":true}',
         "position_limit": json.dumps(limits)},
    ]
    execute = AsyncMock(return_value=N(mappings=lambda: N(all=lambda: rows)))

    @asynccontextmanager
    async def sessions():
        yield N(execute=execute)

    control.sessions = sessions
    if violation:
        with pytest.raises(OptionDomainError, match=violation):
            await verify_quantity(control, adapter, request, target)
    else:
        assert await verify_quantity(control, adapter, request, target) == target
    assert execute.await_args.args[1] == ("MNQ",)


@pytest.mark.asyncio
async def test_two_strategies_cannot_both_cross_the_serialized_native_boundary():
    control,adapter,request,target,native_orders=fixture()
    writes=[]
    async def send(owner):
        async with control._writes:
            authorized=await verify_quantity(control,adapter,request,target)
            assert authorized==target
            await asyncio.sleep(0)
            writes.append(owner)
            native_orders.append(N(message={'order':{'account':'DU_TEST'},'contract':{'symbol':'MNQ','secType':'FUT'}}))
            return 'accepted'
    results=await asyncio.gather(send('Noise'),send('TrendTracker'),return_exceptions=True)
    assert results.count('accepted')==1 and len(writes)==1
    assert sum(isinstance(r,OptionDomainError) and r.code=='MAX_SYMBOL_POSITION' for r in results)==1


@pytest.mark.asyncio
async def test_wrong_account_and_nonfinite_native_position_fail_before_any_send():
    control,adapter,request,target,_=fixture()
    request.account='DU_OTHER'
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):await verify_quantity(control,adapter,request,target)
    request.account='DU_TEST'
    adapter.get_positions.return_value=[PositionItem('DU_TEST',123,'MNQ','FUT','CME','USD',float('nan'),30000)]
    with pytest.raises(OptionDomainError,match='POSITION_QUANTITY_UNAVAILABLE'):await verify_quantity(control,adapter,request,target)


@pytest.mark.asyncio
@pytest.mark.parametrize('held,closing,opening', [(40,'SELL','BUY'),(-40,'BUY','SELL')])
async def test_qqq_close_uses_the_native_reducing_direction_without_an_option_cash_budget(held,closing,opening):
    control,adapter,request,target,_=fixture('QQQ',40,held)
    request.position_effect='CLOSE'
    request.side=closing
    assert await verify_quantity(control,adapter,request,target)==target
    request.side=opening
    with pytest.raises(OptionDomainError,match='POSITION_REDUCTION_UNCONFIRMED'):
        await verify_quantity(control,adapter,request,target)


@pytest.mark.asyncio
async def test_stock_callback_quantity_keeps_unobserved_distinct_from_flat():
    control, adapter, request, target, _ = fixture('QQQ', 40)
    adapter.observed_stock_quantity = AsyncMock(side_effect=[None, 0, 1])
    with pytest.raises(OptionDomainError, match='POSITION_QUANTITY_UNAVAILABLE'):
        await verify_quantity(control, adapter, request, target)
    assert await verify_quantity(control, adapter, request, target) == target
    with pytest.raises(OptionDomainError, match='MAX_SYMBOL_POSITION'):
        await verify_quantity(control, adapter, request, target)
    adapter.observed_stock_quantity.assert_awaited_with('QQQ')
    adapter.get_positions.assert_not_awaited()
