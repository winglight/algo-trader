"""Opening references cross the real redacted Orders HTTP boundary into live EE."""
import time
import pytest
from src.copilot_service.compiler import compile_workflow
from src.copilot_service.trade_plans import plan_workflow
from src.risk_service.entry_references import restore
from src.risk_service.strategy_positions import contexts
from src.orders.models import OrderType
from tests.risk_service.test_strategy_position_isolation import setup


@pytest.mark.asyncio
@pytest.mark.parametrize('exit_price,reason', [(90,'reference_stop_crossed'), (120,'take_profit_reference_price')])
async def test_verified_opening_order_restores_stop_and_target_in_live_lifecycle(exit_price,reason):
    service,base,repo,client,a,b=await setup()
    try:
        plan=dict(symbol='MNQ',side='buy',timeframe='5m',trigger='close_break',entryPrice='100',stopLossPrice='90',takeProfitPrices=['120'])
        from ati_shared_sdk.common.schemas import StrategySpecDocument
        a.exit_engine_spec=StrategySpecDocument.model_validate(compile_workflow(plan_workflow(plan,identity='fixture',armed_at=time.time(),expires_at=time.time()+3600,target_index=0))['normalizedSpec']).exit_engine_spec
        repo.rows[0]['raw_payload']['metadata']={'entrySignal':{'referenceLevels':{'copilotStop':90,'copilotTarget':120}}}
        owned=await contexts(service,base)
        position=next(row for row in owned if row.position_owner_id=='spec-deployment:6')
        await restore(service,a,position)
        state=service._spec_ee_state_store.get_or_create(record=a,symbol='MNQ',quantity=1,avg_cost=100,side='long',
            position_opened_at=position.position_opened_at,local_symbol=position.local_symbol,contract_id=position.contract_id,
            position_lifecycle_id=position.position_lifecycle_id)
        assert state.risk.initial_stop_price==90 and state.risk.initial_take_profit_price==120
        base.market_price=110
        await service.evaluate_position(base)
        assert not [o for o in client.submissions if o.order_type==OrderType.MARKET and o.deployment_id==6]
        base.market_price=exit_price
        await service.evaluate_position(base)
        markets=[o for o in client.submissions if o.order_type==OrderType.MARKET]
        a_exits=[o for o in markets if o.deployment_id==6]
        assert len(a_exits)==1
        assert reason in a_exits[0].notes or (exit_price==90 and 'current_stop_crossed' in a_exits[0].notes) or (exit_price==120 and 'virtual_futures_take_profit_crossed' in a_exits[0].notes)
        assert a_exits[0].quantity==1
    finally:
        await client.aclose()


def test_missing_reference_message_does_not_claim_price_threshold_crossed():
    from src.risk_service.service import RiskService
    from src.risk_service.config import RiskServiceSettings
    from src.risk.engine import PositionRiskContext
    service=RiskService(RiskServiceSettings())
    message,metrics=service._format_spec_exit_message(ee_rule_id='copilot-stop',action_type='EXIT_POSITION',
        reason='required_reference_stop_missing',side='short',quantity=1,
        context=PositionRiskContext(symbol='MNQ',quantity=-1,avg_cost=27385.5,market_price=27384.25),
        action={'targetPrice':27384.25},explanation={},rule_layer='risk',rule_type='hardStop',
        rule_params={'mode':'reference_price','reference':'copilotStop'})
    assert 'required_reference_stop_missing' in message
    assert 'hard stop threshold' not in message and 'breach' not in message
    assert 'stop_threshold' not in metrics and 'breach_points' not in metrics


@pytest.mark.asyncio
@pytest.mark.parametrize('final_price',[91,122])
async def test_native_partial_exit_closes_one_then_protects_remaining_two(final_price):
    from datetime import timedelta
    from tests.risk_service.test_strategy_position_isolation import fact
    from tests.risk_service.test_multi_deployment_position_owner import OPENED
    from ati_shared_sdk.common.copilot.trade_plans import confirmed_execution_plan
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    service,base,repo,client,a,b=await setup()
    try:
        original=dict(symbol='MNQ',side='buy',timeframe='5m',trigger='close_break',entryPrice='100',stopLossPrice='90',takeProfitPrices=['110','120'])
        plan=confirmed_execution_plan(original,stop=91,targets=[111,122],first_quantity=1,quantity=3)
        a.exit_engine_spec=StrategySpecDocument.model_validate(compile_workflow(plan_workflow(plan,identity='fixture',armed_at=1,expires_at=3601,target_index=0))['normalizedSpec']).exit_engine_spec
        service._spec_runtime_registry.replace_for_symbol('MNQ',[a])
        repo.rows[0].update(execution_quantity=3,quantity=3,filled_quantity=3)
        repo.rows[0]['raw_payload']['metadata']={'entrySignal':{'referenceLevels':{'copilotStop':91,'copilotTarget':122,'copilotPartialTarget':111}}}
        base.quantity=5;base.avg_cost=140;base.market_price=105
        await service._state_store.update_positions({'positions':[{'symbol':'MNQ','position':5,'avg_cost':140,'account':'DU1','local_symbol':'MNQZ6','contract_id':815824267,'sec_type':'FUT'}]})
        await service.evaluate_position(base)
        base.market_price=111
        await service.evaluate_position(base)
        exits=[o for o in client.submissions if o.order_type==OrderType.MARKET and o.deployment_id==6]
        assert len(exits)==1 and exits[0].quantity==1
        assert 'partial_take_profit_reference_price' in exits[0].notes
        repo.rows.append(fact('tp1-fill',3,a,1,111,side='SELL',effect='REDUCE',at=OPENED+timedelta(minutes=1),links=[{'order_id':'1','quantity':1}]))
        base.quantity=4;base.avg_cost=150;base.market_price=115
        await service._state_store.update_positions({'positions':[{'symbol':'MNQ','position':4,'avg_cost':150,'account':'DU1','local_symbol':'MNQZ6','contract_id':815824267,'sec_type':'FUT'}]})
        await service.evaluate_position(base)
        assert len([o for o in client.submissions if o.order_type==OrderType.MARKET and o.deployment_id==6])==1
        base.market_price=final_price
        await service.evaluate_position(base)
        exits=[o for o in client.submissions if o.order_type==OrderType.MARKET and o.deployment_id==6]
        assert len(exits)==2 and exits[-1].quantity==2
    finally:
        await client.aclose()
