import asyncio
from datetime import datetime, timedelta, timezone
from copy import deepcopy
import pytest
from src.copilot_service.chat import validate_answer
from src.copilot_service.compiler import compile_workflow
from src.copilot_service.trade_plans import plan_workflow
from src.copilot_service.repository import CopilotError
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def grounded():
    ref='market.bars:'+'a'*64
    quote='market.price:'+'b'*64
    context=dict(scope=dict(instrument='QQQ',timeframe='5m'),parts=[
        dict(id=ref,data={'close':'100.125','low':'98.25','high':'104.875'}),
        dict(id=quote,kind='market.price',source='market-data',nativePath='/market/price/latest',
             data=dict(price='100.125',symbol='QQQ',timestamp='2026-11-23T14:40:00Z',sourceAgeSeconds=2)),
    ],evidenceRefs=[ref,quote],missingInputs=[])
    answer=dict(answer='BUY {{fact:entry}}, SL {{fact:stop}}, TP {{fact:target}}', recommendation='IMMEDIATE',
        facts=[dict(id=key,label=key,operation='value',sources=[dict(evidenceRef=source,pointer='/'+field)])
               for key,source,field in [('entry',quote,'price'),('stop',ref,'low'),('target',ref,'high')]],
        tradePlans=[dict(id='long',side='buy',trigger='immediate',entryFact='entry',stopFact='stop',targetFacts=['target'])])
    return answer,context


def test_plan_prices_use_exact_evidence_not_rounded_chat_display():
    answer,context=grounded()
    result=validate_answer(answer,context)
    assert result['tradePlans'][0]['entryPrice']=='100.125'
    assert result['tradePlans'][0]['stopLossPrice']=='98.25'
    assert '100.13' in result['answer']
    assert result['executionAuthority'] is False


@pytest.mark.parametrize('change',[
    lambda a:a['tradePlans'][0].update(trigger='unrecognized discretionary condition'),
    lambda a:a['tradePlans'][0].update(stopFact='target'),
    lambda a:a['tradePlans'][0].update(targetFacts=['missing']),
    lambda a:a['facts'][0]['sources'][0].update(pointer='/volume'),
])
def test_unsupported_conditions_invalid_levels_and_non_prices_are_not_executable(change):
    answer,context=grounded();context['parts'][0]['data']['volume']=100
    change(answer)
    with pytest.raises(CopilotError):validate_answer(answer,context)


async def replay(side='buy',*,trigger='close_break_retest',expired=False,split=False,direct=False):
    at=datetime(2026,11,16,14,30,tzinfo=timezone.utc)
    plan=dict(symbol='QQQ',timeframe='5m',entryPrice='100',stopLossPrice='90' if side=='buy' else '110',takeProfitPrices=['110' if side=='buy' else '90'],side=side,trigger=trigger)
    raw=plan_workflow(plan,identity='fixture',armed_at=at.timestamp(),expires_at=(at+timedelta(minutes=6 if expired else 60)).timestamp(),target_index=0,direct=direct)
    assert compile_workflow(raw)['adoptionEligible']
    workflow=StrategyStudioWorkflowDefinition.model_validate(raw)
    values=[(99,103,102),(99,103,102),(101,103,102),(99,103,101),(99,103,101)] if side=='buy' else [(97,101,98),(97,101,98),(97,99,98),(97,101,99),(97,101,99)]
    rows=[dict(symbol='QQQ',timeframe='5m',timestamp=(at+timedelta(minutes=(i-1)*5)).isoformat(),open=100,high=high,low=low,close=close,volume=100,is_closed=True) for i,(low,high,close) in enumerate(values)]
    engine=StrategyStudioWorkflowEngine()
    async def run(batch,variables):
        result=await engine.run(workflow,precomputed_node_outputs={'bars':{'data':{'bars':batch},'artifacts':{'bars':batch}}},variables=dict(runtimeMode='live' if split else 'backtest',**variables),validate_workflow=True,emit_events=False,trusted_internal_replay=True)
        assert result.status=='completed',result.error
        return result
    if not split:
        result=await run(rows,{})
        return next(n.output for n in result.node_runs if n.node_id=='signals')['signals']
    signals=[];checkpoints={};previous={}
    for row in rows:
        result=await run([row],{'__statefulIncrementalReplay__':True,'stateMachineCheckpoints':checkpoints,'stateMachinePreviousRows':previous})
        condition=next(n.output for n in result.node_runs if n.node_id=='condition')
        checkpoints['condition']=condition['artifacts']['stateMachineCheckpoints']
        previous['condition']=condition['data']['latest']
        signals.extend(next(n.output for n in result.node_runs if n.node_id=='signals')['runtimeSignals'])
    return signals


@pytest.mark.parametrize('side',['buy','sell'])
def test_real_native_replay_waits_for_later_retest_emits_once_and_recovers_checkpoint(side):
    full=asyncio.run(replay(side));split=asyncio.run(replay(side,split=True))
    assert len(full)==len(split)==1
    assert full[0]['timestamp']==split[0]['timestamp']=='2026-11-16T14:40:00+00:00'
    assert full[0]['referenceLevels']==split[0]['referenceLevels']=={
        'copilotStop':90.0 if side=='buy' else 110.0,'copilotTarget':110.0 if side=='buy' else 90.0}
    assert asyncio.run(replay(side,expired=True))==[]


def test_close_only_plan_uses_first_future_completed_bar_and_one_entry():
    signals=asyncio.run(replay(trigger='close_break'))
    assert len(signals)==1
    assert signals[0]['timestamp']=='2026-11-16T14:30:00+00:00'


@pytest.mark.asyncio
async def test_archived_answer_preparation_preserves_original_levels_and_context():
    from src.copilot_service.trade_plans import prepare_existing_plans, resolve_plans
    from unittest.mock import AsyncMock
    import json
    from src.copilot_service.facts import resolve_facts
    answer,context=grounded()
    answer['tradePlans'][0]['trigger']='close_break_retest'
    rendered=dict(answer,**resolve_facts(answer,context))
    rendered['tradePlans']=resolve_plans(answer['tradePlans'],rendered['facts'],context)
    source=dict(id='synthetic-original',input={'text':'Original question'},result=rendered)
    original=deepcopy(source)
    complete=AsyncMock(return_value={'tradePlans':answer['tradePlans']})
    result=await prepare_existing_plans(complete,source,context,request_id='synthetic-preparation')
    assert source==original
    assert result['answer']==source['result']['answer']
    assert result['facts']==source['result']['facts']
    assert result['tradePlans']==source['result']['tradePlans']
    assert result['preparedFrom']==source['id'] and result['executionAuthority'] is False
    prompt=json.loads(complete.await_args.kwargs['prompt'])
    assert prompt['answer']==source['result']['answer'] and prompt['facts']==source['result']['facts']


@pytest.mark.asyncio
@pytest.mark.parametrize('awaiting_confirmation',[False,True])
async def test_service_rejects_archived_extraction_without_recapture_or_provider(awaiting_confirmation):
    from src.copilot_service.service import CopilotService
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    answer,context=grounded();context['contextHash']='a'*64
    if awaiting_confirmation:
        answer.update(recommendation='HOLD',contingencyPlans=answer.pop('tradePlans'))
    source=dict(id='synthetic-original',sessionId='synthetic-session',input={'text':'Original question'},result=validate_answer(answer,context))
    repository=SimpleNamespace(chat_turn=AsyncMock(return_value=source),context=AsyncMock(return_value=context),
        save_context=AsyncMock(),finish=AsyncMock())
    authority=SimpleNamespace(authorize=AsyncMock(return_value=dict(owner='owner',revision='current',binding={})))
    live=SimpleNamespace(capture=AsyncMock())
    ai=SimpleNamespace(complete=AsyncMock(return_value={'tradePlans':answer.get('tradePlans',[])}))
    service=CopilotService(repository,ai,authority,context=live)
    turn=dict(id='synthetic-prepared',session_id='synthetic-session',request_id='synthetic-prepare-request',
        input=dict(feature='plan.prepare',text='Prepare',constraints={'sourceTurnId':source['id']},_principal='operator',_authorizationRevision='current',_productBinding={}))
    with pytest.raises(CopilotError,match='COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE'):
        await service._execute(turn,'worker')
    live.capture.assert_not_awaited()
    repository.chat_turn.assert_not_awaited()
    repository.context.assert_not_awaited()
    ai.complete.assert_not_awaited()
    repository.finish.assert_not_awaited()


@pytest.mark.parametrize('side,entry,stop,target,market',[
    ('short',27385.5,27445.0,27374.75,27384.25),
    ('long',100.125,98.25,104.875,101.0),
])
def test_entry_references_survive_fill_and_restore_without_spurious_exit(side,entry,stop,target,market):
    from ati_shared_sdk.common.ee_engine import EEContext, EEPosition, EEMarketSnapshot, bind_ee_entry_references, evaluate_ee
    plan=dict(symbol='MNQ',side='sell' if side=='short' else 'buy',timeframe='5m',trigger='close_break',
        entryPrice=str(entry),stopLossPrice=str(stop),takeProfitPrices=[str(target)])
    from ati_shared_sdk.common.schemas import StrategySpecDocument
    spec=StrategySpecDocument.model_validate(compile_workflow(plan_workflow(plan,identity='synthetic',armed_at=1,expires_at=3601,target_index=0))['normalizedSpec']).exit_engine_spec
    context=EEContext(position=EEPosition(symbol='MNQ',side=side,quantity=1,entryPrice=entry))
    missing=evaluate_ee(spec,context.model_copy(deep=True),EEMarketSnapshot(price=market))
    assert missing.action.reason=='required_reference_stop_missing'
    bind_ee_entry_references(spec,context,{'referenceLevels':{'copilotStop':stop,'copilotTarget':target}})
    context=EEContext.model_validate_json(context.model_dump_json(by_alias=True))
    normal=evaluate_ee(spec,context,EEMarketSnapshot(price=market))
    assert normal.action.type!='EXIT_POSITION'
    assert context.risk.initial_stop_price==stop and context.risk.initial_take_profit_price==target
    # A later signal cannot overwrite the original immutable references.
    bind_ee_entry_references(spec,context,{'referenceLevels':{'copilotStop':stop+100,'copilotTarget':target+100}})
    assert context.risk.initial_stop_price==stop and context.risk.initial_take_profit_price==target
    stopped=evaluate_ee(spec,context.model_copy(deep=True),EEMarketSnapshot(price=stop))
    profit=evaluate_ee(spec,context.model_copy(deep=True),EEMarketSnapshot(price=target))
    assert stopped.action.type=='EXIT_POSITION' and stopped.action.reason in {'reference_stop_crossed','current_stop_crossed'}
    assert profit.action.type=='EXIT_POSITION' and profit.action.reason=='take_profit_reference_price'


@pytest.mark.parametrize('side',['buy','sell'])
@pytest.mark.parametrize('split',[False,True])
def test_direct_execution_never_reenters_on_background_bars(side,split):
    assert asyncio.run(replay(side,split=split,direct=True))==[]
