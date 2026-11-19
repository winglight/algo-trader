"""Real Orders pipeline + shared native gate; synthetic database/model/broker peers."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock
import pytest
from ati_shared_sdk.common.copilot_assessments import AssessmentPolicy,AssessmentError,NativeAssessmentGate,canonical,digest,subject_version
from ati_shared_sdk.common.orders import OrderSide
from src.copilot_notifications import CopilotNotifications, INTERCEPTION
from src.orders.config import OrdersServiceSettings
from src.orders.models import OrderRecord,OrderType,PositionEffect
from src.orders.service import OrderExecutionService,OrderSubmission,OrderExecutionError


class Store:
    def __init__(self,mode):self.value=AssessmentPolicy(mode=mode);self.rows={};self.result=None;self.reads=0;self.notices=[]
    async def policy(self):self.reads+=1;return self.value
    async def register(self,role,event_type,identity,asset,payload,**kwargs):
        key=digest([role,event_type,identity]);row=dict(event_id=key,source_role=role,event_type=event_type,subject_id=identity,asset_class=asset,subject_version=subject_version(payload),payload_json=canonical(payload),state='ACTIVE')
        self.rows[key]=row;return row
    async def subject(self,key):return self.rows[key]
    async def assessment(self,*args):return self.result
    async def provider_version(self):return 'fixture-config-digest'
    async def notice(self,key,code):self.notices.append(code)


def scenario(mode='OFF',opinion='PASS',late_halt=False):
    store=Store(mode);model=AsyncMock()
    async def evaluate(subject,policy):
        await model()
        if opinion=='UNAVAILABLE':raise AssessmentError('COPILOT_ASSESSMENT_UNAVAILABLE')
        store.result=dict(id='a'*32,event_id=subject['event_id'],policy_revision=policy.revision,state='COMPLETED',result=opinion,expires_at=time.time()+30,provider_version='fixture-config-digest')
    gate=NativeAssessmentGate(store,'orders',evaluate,AsyncMock(return_value=True))
    gate.admit=AsyncMock(wraps=gate.admit);gate.validate=AsyncMock(wraps=gate.validate)
    repo=SimpleNamespace(get_by_command_id=AsyncMock(return_value=None))
    service=OrderExecutionService(repo,OrdersServiceSettings(),assessment_gate=gate)
    broker=SimpleNamespace(check_trading_gate=AsyncMock(side_effect=[None,OrderExecutionError('FIXTURE_NATIVE_FINAL_HALT')] if late_halt else None))
    service._ib_client=broker
    service._broker_manifest_cache={'adapter_id':'fixture-native-adapter','environment':'PAPER','capabilities':{'requires_explicit_asset_class':False,'asset_classes':['STK'],'order_types':['MKT'],'time_in_force':['DAY']}}
    service._ensure_broker_switch_allows_submission=AsyncMock()
    pending=OrderRecord(symbol='FIXTURE')
    service._create_pending_record=AsyncMock(return_value=pending)
    service._submit_to_ib=AsyncMock(return_value=object())
    result=OrderRecord(symbol='FIXTURE')
    service._finalise_submission=AsyncMock(return_value=result)
    service._maybe_schedule_market_timeout=Mock()
    service._admit_close_submission=AsyncMock()
    service._load_open_position=AsyncMock(return_value=SimpleNamespace(account='fixture-native-account'))
    service._mark_submission_failed=AsyncMock()
    service._handle_ib_gateway_failure=AsyncMock()
    return service,gate,store,model,broker,result


@pytest.mark.parametrize('mode',['OFF','ADVISORY','REQUIRED'])
@pytest.mark.parametrize('reducing',[False,True])
def test_native_submission_mode_and_reduction_matrix(mode,reducing):
    async def check():
        service,gate,store,model,broker,result=scenario(mode)
        order=OrderSubmission(symbol='FIXTURE',side=OrderSide.SELL if reducing else OrderSide.BUY,quantity=1,order_type=OrderType.MARKET,sec_type='STK',reduce_only=reducing,command_id='native-fixture-intent')
        assert await service.submit_order(order) is result
        service._submit_to_ib.assert_awaited_once()
        if gate.tasks:await asyncio.gather(*gate.tasks)
        if reducing:
            assert service._submit_to_ib.await_args.kwargs['submission'].position_effect is PositionEffect.CLOSE
            gate.admit.assert_not_awaited();gate.validate.assert_not_awaited()
            assert store.reads==0;model.assert_not_awaited();broker.check_trading_gate.assert_not_awaited()
        else:
            assert gate.admit.await_count==(0 if mode=='OFF' else 1);gate.validate.assert_awaited_once()
            assert model.await_count==(0 if mode=='OFF' else 1)
            assert broker.check_trading_gate.await_count==2
        await gate.close()
    asyncio.run(check())


@pytest.mark.parametrize('opinion',['BLOCK','REVIEW','UNKNOWN','UNAVAILABLE'])
def test_required_refusal_is_recorded_without_dispatching_an_order(opinion):
    async def check():
        service,gate,*_=scenario('REQUIRED',opinion)
        publisher = SimpleNamespace(publish=AsyncMock())
        service._copilot_notifications = CopilotNotifications(publisher)
        await service.submit_order(OrderSubmission(symbol='FIXTURE',side=OrderSide.BUY,quantity=1,order_type=OrderType.MARKET,sec_type='STK',command_id='native-fixture-intent'))
        service._create_pending_record.assert_awaited_once();service._mark_submission_failed.assert_awaited_once();service._submit_to_ib.assert_not_awaited()
        await service._copilot_notifications.close()
        publisher.publish.assert_awaited_once()
        assert publisher.publish.await_args.args[1]['notification']['metadata']['event'] == INTERCEPTION
        await gate.close()
    asyncio.run(check())


def test_native_final_risk_still_refuses_after_an_ai_pass_and_recovery_does_not_require_ai():
    async def check():
        service,gate,store,model,broker,_=scenario('REQUIRED',late_halt=True)
        order=OrderSubmission(symbol='FIXTURE',side=OrderSide.BUY,quantity=1,order_type=OrderType.MARKET,sec_type='STK',command_id='native-fixture-intent')
        await service.submit_order(order)
        model.assert_awaited_once();assert broker.check_trading_gate.await_count==2
        service._submit_to_ib.assert_not_awaited();service._mark_submission_failed.assert_awaited_once()
        await gate.close()
        service,gate,store,model,broker,_=scenario('REQUIRED','UNAVAILABLE')
        retained=OrderRecord(symbol='FIXTURE',id=7)
        service._repository.get_by_command_id.return_value=retained
        assert await service.submit_order(order) is retained
        gate.admit.assert_not_awaited();model.assert_not_awaited();broker.check_trading_gate.assert_not_awaited()
        service._submit_to_ib.assert_not_awaited();await gate.close()
    asyncio.run(check())
