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
