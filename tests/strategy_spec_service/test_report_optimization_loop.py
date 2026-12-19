"""Durable closed-loop engineering fixtures; no real research, market or orders."""
import asyncio
import copy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from ati_shared_sdk.common.execution_templates import resolve_fee_profile
from ati_shared_sdk.common.historical_runtime import prepared as kernel
from src.strategy_spec_service.report_optimization import Mutation
from src.strategy_spec_service.report_optimization_loop import (
    AdoptCandidate, StartForward, ApplyPreview, ApplyConfiguration, ReviewDecision,
    frozen_execution, forward_verdict, calendar_months,
)
from src.strategy_spec_service.report_optimization_repository import OptimizationRepository
from src.strategy_spec_service.report_optimization_api import router, tool_catalog
from src.strategy_spec_service.service import StrategySpecService
from .test_report_optimization import setup, task, plan
from .test_combination_jobs import Session
from .test_combination_engine import fixture as engine_fixture, bundle


class LocalSession(Session):
    async def execute(self, sql, params=()):
        return await super().execute(sql.replace('INSERT IGNORE','INSERT OR IGNORE'),params)


async def configured(monkeypatch):
    db,repo,svc,native=setup()
    repo=OptimizationRepository(lambda:LocalSession(db))
    svc.repo=repo; svc.loop.repo=repo
    db.conn.executescript('''CREATE TABLE report_optimization_feed(task_id TEXT,session_date TEXT,bar_start TEXT,
        bar_hash TEXT,observed_at TEXT,bar_json TEXT,PRIMARY KEY(task_id,session_date,bar_start));''')
    engine,args,market=await engine_fixture(monkeypatch)
    raw_spec=object.__new__(StrategySpecService)
    raw_spec._deployment_run_locks={}
    raw_spec._market_data_client=market; raw_spec._orders_client=svc.orders; raw_spec._redis_manager=object()
    d={'deployment_id':8,'package_id':1,'version_id':4,'deployment_version':2,'runtime_profile_key':'fixture',
       'runtime_override':{},'status':'running','symbol_override':None}
    svc.spec=raw_spec; svc.loop.spec=raw_spec
    raw_spec._get_version_bundle_or_raise=AsyncMock(return_value=bundle())
    svc.spec_repo.get_deployment=AsyncMock(side_effect=lambda _:copy.deepcopy(d))
    svc.spec_repo.list_position_groups=AsyncMock(return_value=[])
    svc.spec_repo.list_orders_for_spec=AsyncMock(return_value=[])
    svc.spec_repo.deployment_is_flat_for_version_switch=AsyncMock(return_value=True)
    svc.spec_repo.get_package.return_value.update(package_key='momentum')
    b=bundle(); workflow=engine._workflow(b).model_dump(mode='json',by_alias=True)
    fees=resolve_fee_profile('fee_profile.ibkr_default.v1')
    economics={'initialCash':100000.,'quantity':1.,'currency':'USD','sessionPolicy':{'marketSession':'RTH'},
        'intradayFlatPolicy':{'enabled':True,'noEntryBeforeCloseMinutes':5.,'forceCloseBeforeCloseMinutes':1.},
        'fees':{'feeProfileId':fees.fee_profile_id,'snapshot':fees.model_dump(mode='json',by_alias=True,exclude_none=True)},
        'feeScheduleRef':fees.fee_profile_id,'riskLimits':{},'slippage':{'type':'fixed_ticks','ticks':0.,'tickSize':.01},
        'executionOptions':{'fillModel':{'type':'next_bar_open'},'allowPyramiding':False,'flattenAtEnd':True,'maxHoldingBars':0}}
    config={'definition':workflow,'economics':economics,'modelBinding':None,
            'normalizedSpec':b.normalized_spec.model_dump(mode='json',by_alias=True,exclude_none=True)}
    handoff={'studyId':'study-1','configurationHash':'c'*64,'baselineHash':'b'*64,
        'qualificationId':'q-1','qualification':{'candidates':{'c'*64:{'status':'QUALIFIED'}}},
        'configurations':{'b'*64:copy.deepcopy(config),'c'*64:copy.deepcopy(config)}}
    value,_,_=await task(svc); value=await plan(svc,value)
    value=await repo.command(value['id'],request_id='synthetic-study-binding',expected_revision=value['revision'],
        payload={'study':'study-1'},transform=lambda t:{**t,'studyId':'study-1'})
    native.call.return_value={'data':handoff}
    svc.loop.broker=SimpleNamespace(request_contract_details=AsyncMock(return_value=[{'contract':args['instrument'],'minTick':.01}]),
        get_manifest=AsyncMock(return_value={'adapter_id':'ib','environment':'BROKER','account_id':'synthetic'}))
    svc.loop.clock=lambda:datetime(2026,10,20,12,tzinfo=UTC)
    return db,repo,svc,native,d,value,engine,args


async def cmd(svc,t,name,model=Mutation,**body):
    return await svc.command(t['id'],name,model(expectedRevision=t['revision'],requestId='test-'+name.replace('_','-')+'-'+str(t['revision']).zfill(5),**body))


@pytest.mark.asyncio
async def test_native_adoption_proves_effective_baseline_and_freezes_economics(monkeypatch):
    _,repo,svc,native,d,t,_,_=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    assert t['state']=='CANDIDATE_FROZEN'
    assert t['candidate']['oldVersionId']==4
    assert t['candidate']['execution']['intradayFlatPolicy']['forceCloseBeforeCloseMinutes']==1
    assert native.call.call_args.args[0]=='research_study_export_candidate'
    assert not (await repo.get(t['id'])).get('loopIntent')
    assert not svc.spec_repo.list_orders_for_spec.called
    # A mismatching executable original cannot be attached by name or package.
    _,_,svc,native,_,t,_,_=await configured(monkeypatch)
    native.call.return_value['data']['configurations']['b'*64]['normalizedSpec']['stageGraphSpec']['nodes'][0]['config']['lookbackBars']=99
    with pytest.raises(ValueError,match='BASELINE_DOES_NOT_MATCH'):
        await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)


@pytest.mark.asyncio
async def test_comparison_is_full_shared_replay_and_survives_disconnect(monkeypatch):
    _,repo,svc,_,_,t,_,_=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    # Use one complete observed historical day, never shorten a missing period.
    t=await repo.command(t['id'],request_id='freeze-one-day-scope',expected_revision=t['revision'],payload={},
        transform=lambda x:{**x,'evidence':{**x['evidence'],'scope':{'from':'2026-10-16T04:00:00+00:00','toExclusive':'2026-10-17T04:00:00+00:00'}}})
    p=Mutation(expectedRevision=t['revision'],requestId='comparison-disconnect-0001')
    reserved=await svc.command(t['id'],'compare',p)
    assert reserved['state']=='COMPARISON_PENDING'
    # Reconstruct the application worker after losing the MCP response.
    from src.strategy_spec_service.report_optimization_loop import OptimizationLoop
    recovered=OptimizationLoop(svc,clock=svc.loop.clock); recovered.broker=svc.loop.broker
    await recovered.tick(await repo.get(t['id']))
    done=await repo.get(t['id'])
    assert done['comparison']['status']=='COMPLETE'
    assert done['comparison']['candidateIncrement']=='0.0'
    assert done['comparison']['days'][0]['B']['trades']==done['comparison']['days'][0]['C']['trades']
    assert done['comparison']['days'][0]['B']['processedBars']==78
    assert (await svc.command(t['id'],'compare',p))['revision']==done['revision']
    with pytest.raises(ValueError,match='KEY_CONFLICT'):
        await svc.command(t['id'],'compare',Mutation(expectedRevision=p.expectedRevision+1,requestId=p.requestId))


@pytest.mark.asyncio
async def test_durable_observation_dedup_rejects_revisions(monkeypatch):
    _,repo,svc,_,_,_,_,_=await configured(monkeypatch)
    bar={'timestamp':'2026-10-20T13:30:00+00:00','close':100}
    await repo.append_observation('task:1','2026-10-20',bar,'2026-10-20T13:35:01+00:00')
    await repo.append_observation('task:1','2026-10-20',bar,'2026-10-20T13:35:02+00:00')
    assert len(await repo.observations('task:1','2026-10-20'))==1
    with pytest.raises(ValueError,match='REVISED'):
        await repo.append_observation('task:1','2026-10-20',{**bar,'close':101},'2026-10-20T13:35:03+00:00')


def test_forward_gate_missing_or_failed_sessions_cannot_pass_and_drawdown_is_mtm():
    protocol={'minimumSessions':1,'minimumTrades':1,'minimumNetPnl':0,'maximumDrawdown':20}
    row={'state':'COMPLETED','payload':{'execution':{'initialCash':100}},'result':{
        'netRealizedPnl':10,'roundCount':1,'equityCurve':[{'value':100},{'value':70},{'value':110}]}}
    assert forward_verdict([row],protocol)['status']=='FAILED'
    row['result']['equityCurve'][1]['value']=95
    assert forward_verdict([row],protocol)['status']=='PASSED'
    assert forward_verdict([row,{'state':'GAP'}],protocol)['status']=='INSUFFICIENT'
    assert forward_verdict([],protocol)['status']=='INSUFFICIENT'


@pytest.mark.asyncio
async def test_application_waits_for_flat_cas_and_recovers_committed_update(monkeypatch):
    _,repo,svc,_,d,t,_,_=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    t=await repo.command(t['id'],request_id='synthetic-forward-receipt',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'forward':{'verdict':{'status':'PASSED'}},'comparison':{'status':'COMPLETE','economicGate':'PASSED'}})
    t=await cmd(svc,t,'preview_apply',ApplyPreview)
    svc.loop.import_candidate=AsyncMock(return_value=9)
    svc.spec_repo.list_position_groups.return_value=[{'net_quantity':1}]
    svc.spec_repo.deployment_is_flat_for_version_switch.return_value=False
    p=ApplyConfiguration(expectedRevision=t['revision'],requestId='authorized-apply-request',previewHash=t['applyPreview']['previewHash'],authorization='Synthetic engineering test only')
    t=await svc.command(t['id'],'apply_configuration',p)
    svc.spec.update_deployment=AsyncMock()
    await svc.loop.tick(t); waiting=await repo.get(t['id'])
    assert waiting['applicationWaiting']['openPositionCount']==1
    svc.spec.update_deployment.assert_not_awaited()
    svc.spec_repo.list_position_groups.return_value=[]
    await svc.loop.tick(waiting)
    waiting=await repo.get(t['id'])
    assert waiting['applicationWaiting']['openPositionCount']==0
    assert waiting['applicationWaiting']['unsettledExecution'] and not waiting.get('applicationCommit')
    svc.spec_repo.deployment_is_flat_for_version_switch.return_value=True
    async def update(identity,request,*,_run_lock_held):
        assert request.expected_deployment_version==2 and _run_lock_held
        d.update(version_id=9,deployment_version=3,runtime_override=request.runtime_override)
        raise RuntimeError('lost acknowledgement after DB commit')
    svc.spec.update_deployment.side_effect=update
    await svc.loop.tick(waiting) # persist the cutover fence before the external write
    waiting=await repo.get(t['id'])
    with pytest.raises(RuntimeError,match='lost acknowledgement'): await svc.loop.tick(waiting)
    svc.spec._register_risk_spec_runtime=AsyncMock()
    await svc.loop.tick(await repo.get(t['id']))
    applied=await repo.get(t['id'])
    assert applied['application']['activationAt'] is None
    assert applied['state']=='APPLIED_WAITING_ACTIVATION'
    svc.spec.update_deployment.assert_awaited_once()
    svc.spec._register_risk_spec_runtime.assert_awaited_once()
    assert (await svc.command(t['id'],'apply_configuration',p))['application']==applied['application']


@pytest.mark.asyncio
async def test_actual_activation_owns_review_clock_and_due_review_is_new_task(monkeypatch):
    _,repo,svc,_,d,t,_,_=await configured(monkeypatch)
    activated=datetime(2026,1,30,15,tzinfo=UTC)
    d.update(version_id=9,deployment_version=3)
    application={'id':'application-1','deploymentId':8,'versionId':9,'deploymentVersion':3,
        'savedAt':'2026-01-01T00:00:00+00:00','activationAt':None,'status':'WAITING_FIRST_NEW_EPISODE',
        'runtimeOverride':{},'runtimeStatus':'running'}
    t=await repo.command(t['id'],request_id='synthetic-application-record',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'application':application,'state':'APPLIED_WAITING_ACTIVATION'})
    metrics={'netRealizedPnl':'12.50','tradeCount':2,'currency':'USD'}
    ledger=SimpleNamespace(revision='new-facts',reporting_policy='STRICT',issues=[],
        events=[{'deploymentId':8,'versionId':9,'at':activated,'entryId':None,'openOnly':True}],
        snapshot=lambda **kw:{'ledgerRevision':'new-facts','metrics':metrics,'quality':{'status':'COMPLETE','issues':[]},'events':[]})
    svc.spec._orders_client=SimpleNamespace(get_performance_ledger=AsyncMock(return_value=ledger))
    svc.loop.clock=lambda:datetime(2026,4,5,tzinfo=UTC)
    updates=await svc.loop.effect(t)
    assert updates['application']['activationAt']==activated.isoformat()
    assert updates['application']['reviewDueAt'].startswith('2026-03-02') # Feb28 is Saturday
    assert updates['effect']['strategyTwr'] is None
    review=updates['reviews'][0]
    child=await repo.get(review['reviewTaskId'])
    assert child['parentTaskId']==t['id'] and child['sourceReviewId']==review['id']
    assert child['state']=='ASSESSMENT_READY' and not child.get('studyId')
    assert child['evidence']['ledger']['metrics']['netRealizedPnl']=='12.50'
    assert calendar_months(activated,1).day==28


@pytest.mark.asyncio
async def test_every_loop_operation_is_advertised_and_accepted_by_same_mcp_router(monkeypatch):
    _,repo,svc,_,_,t,_,_=await configured(monkeypatch)
    app=FastAPI(); app.state.report_optimization_service=svc; app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app),base_url='http://test') as client:
        response=await client.post('/spec/reports/v2/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/list'})
        tools=response.json()['result']['tools']; names={x['name'] for x in tools}
        for command in ('adopt_candidate','compare','start_forward','preview_apply','apply_configuration','review_effect','review_decision'):
            assert 'reports_optimization_'+command in names
        response=await client.post('/spec/reports/v2/mcp',json={'jsonrpc':'2.0','id':2,'method':'tools/call',
            'params':{'name':'reports_optimization_adopt_candidate','arguments':{'taskId':t['id'],'expectedRevision':t['revision'],
            'requestId':'mcp-adopt-request-0001','configurationHash':'c'*64,'deploymentId':8}}})
        assert response.status_code==200
        assert response.json()['result']['structuredContent']['candidate']['deploymentId']==8


@pytest.mark.asyncio
async def test_effective_contract_is_mcp_readable_and_structural_candidate_keeps_true_old_baseline(monkeypatch):
    _,repo,svc,native,_,t,_,_=await configured(monkeypatch)
    contract=await svc.loop.strategy_contract(8)
    assert contract['deploymentVersion']==2
    assert contract['workflow']['specLayeringMode']=='strategy_v3'
    assert contract['workflow']['runtimeSpecs']['riskSpec']['schemaVersion']=='strategy-risk-overlay.v3'
    # Candidate Study can use a changed entry as its own C0. The Report control
    # must still be the original actual deployment, under identical economics.
    changed=native.call.return_value['data']['configurations']['c'*64]['definition']
    changed['nodes'][2]['config']['entryRules'][0]['operator']='lt'
    t=await svc.command(t['id'],'adopt_candidate',AdoptCandidate(expectedRevision=t['revision'],requestId='structural-candidate-adoption',
        configurationHash='c'*64,deploymentId=8,baselinePolicy='FROZEN_DEPLOYMENT'))
    h=t['candidate']['handoff']
    assert h['baselineHash']!=h['nativeStudyBaselineHash']
    assert h['configurations'][h['baselineHash']]['provenance']['versionId']==4
    assert h['configurations'][h['baselineHash']]['definition']['nodes'][2]['config']['entryRules'][0]['operator']=='gt'


@pytest.mark.asyncio
async def test_new_feed_journal_runs_real_kernel_and_restart_keeps_same_prefix(monkeypatch):
    import src.strategy_spec_service.report_optimization_loop as module
    _,repo,svc,_,_,t,engine,args=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    prepared=await engine.prepare_instance(**args)
    payload=json.loads(prepared.payload_json)
    # Economic observations come only from the broker-stream adapter below;
    # warmup was frozen before that session and never scored as a trade.
    started='2026-10-15T12:00:00+00:00'
    ref=await repo.put_fact('synthetic-forward-prepare',{'payload':payload,'engineDigest':kernel.engine_digest()})
    forward={'state':'RUNNING','startedAt':started,'attempt':1,'nextSessionDate':'2026-10-16','subscriptionReady':True,
        'protocol':{'minimumSessions':1,'minimumTrades':1,'minimumNetPnl':-10000,'maximumDrawdown':10000},
        'sessions':[{'date':'2026-10-16','state':'RUNNING','preparedFactId':ref,'preparedAt':started,'observedBars':0}],
        'verdict':{'status':'INSUFFICIENT'}}
    t=await repo.command(t['id'],request_id='synthetic-feed-session-setup',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'forward':forward,'state':'FORWARD_RUNNING'})
    queue=asyncio.Queue()
    class Listener:
        def __aiter__(self):return self
        async def __anext__(self):return await queue.get()
        async def aclose(self):pass
    class PubSub:
        def __init__(self,*a,**kw):pass
        async def listen(self,channels):
            assert channels==['market.bar-QQQ-5m'];return Listener()
    monkeypatch.setattr(module,'PubSubChannel',PubSub)
    clock=[datetime(2026,10,16,13,tzinfo=UTC)]
    svc.loop.clock=lambda:clock[0]
    listener=asyncio.create_task(svc.loop.listen(t['id'],'QQQ','5m'))
    svc.loop.listeners[t['id']]=listener
    try:
        await asyncio.sleep(0)
        for row in payload['bars']:
            clock[0]=datetime.fromisoformat(row['end'])+timedelta(seconds=1)
            await queue.put({'bar':row,'symbol':'QQQ','timeframe':'5m'})
            await asyncio.sleep(0)
        # Wait until every independently observed row has committed.
        for _ in range(100):
            observations=await repo.observations(t['id']+':1','2026-10-16')
            if len(observations)==len(payload['bars']):break
            await asyncio.sleep(.01)
        assert len(observations)==len(payload['bars'])
        await svc.loop.forward_tick(await repo.get(t['id']))
        done=await repo.get(t['id'])
        assert done['forward']['verdict']['status']=='PASSED'
        assert done['forward']['verdict']['source']=='NEW_MARKET_OBSERVATIONS'
        assert done['forward']['sessions'][0]['observedBars']==74
        result=(await repo.get(done['forward']['sessions'][0]['factId']))['result']
        manifest=kernel.prepared_manifest(**payload)
        expected=await asyncio.to_thread(kernel.run_prepared,**payload,expected_manifest=manifest)
        assert result['trades']==expected['trades'] and result['endingCash']==expected['endingCash']
        # The same persisted journal produces exactly the same account facts
        # in a new worker, with no cached feature or in-memory economic state.
        restored=await repo.observations(t['id']+':1','2026-10-16')
        recovered={**payload,'bars':[o['bar'] for o in restored]}
        exact=await asyncio.to_thread(kernel.run_forward_prefix,**recovered,
            expected_manifest=kernel.prepared_manifest(**recovered),observed_through=recovered['bars'][-1]['end'])
        assert exact==result
    finally:
        listener.cancel();await asyncio.gather(listener,return_exceptions=True)


@pytest.mark.asyncio
async def test_new_candidate_and_command_receipts_follow_existing_encryption_policy(monkeypatch):
    from ati_shared_sdk.common.workflow_storage_encryption import InlineAesGcmJsonStorageCodec, StaticWorkflowEncryptionSettingsProvider, WorkflowEncryptionSettings
    db,_,svc,_,_,t,_,_=await configured(monkeypatch)
    repo=OptimizationRepository(lambda:LocalSession(db),storage_codec=InlineAesGcmJsonStorageCodec(master_key=b'e'*32),
        encryption_settings_provider=StaticWorkflowEncryptionSettingsProvider(WorkflowEncryptionSettings(enabled=True)))
    # New writes only. No rewrite, migration or cleanup of existing documents.
    svc.repo=repo;svc.loop.repo=repo
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    raw=db.conn.execute('SELECT document_json FROM report_optimization_entities WHERE entity_id=?',(t['id'],)).fetchone()[0]
    assert 'normalizedSpec' not in raw and 'workflowId' not in raw
    assert json.loads(raw)['storage_mode']=='encrypted'
    assert (await repo.get(t['id']))['candidate']==t['candidate']
    assert (await repo.list_tasks())[0]['candidate']==t['candidate']


@pytest.mark.asyncio
async def test_rollback_preserves_previous_effect_and_prepared_cutover_cannot_be_cancelled(monkeypatch):
    _,repo,svc,_,d,t,_,_=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    d.update(version_id=9,deployment_version=3,runtime_override={'quantity':1})
    old={'id':'prior-application','deploymentId':8,'versionId':9,'deploymentVersion':3,
        'configurationHash':t['candidate']['candidateHash'],'rollback':False,'savedAt':'2026-01-01T00:00:00+00:00',
        'activationAt':'2026-01-02T15:00:00+00:00','runtimeOverride':{'quantity':1},'runtimeStatus':'running',
        'reviewDueAt':'2026-02-02T14:30:00+00:00','status':'ACTIVE'}
    t=await repo.command(t['id'],request_id='synthetic-effect-history-setup',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'application':old,'applications':[old],
            'forward':{'state':'COMPLETED','verdict':{'status':'PASSED'}},'comparison':{'status':'COMPLETE','economicGate':'PASSED'}})
    svc.loop.clock=lambda:datetime(2026,1,20,15,tzinfo=UTC)
    ledger=SimpleNamespace(revision='closing-facts',reporting_policy='STRICT',issues=[],
        events=[],snapshot=lambda **kw:{'ledgerRevision':'closing-facts','metrics':{'netRealizedPnl':'12.50'},'quality':{'status':'COMPLETE','issues':[]}})
    svc.spec._orders_client=SimpleNamespace(get_performance_ledger=AsyncMock(return_value=ledger))
    t=await cmd(svc,t,'preview_apply',ApplyPreview,rollback=True)
    t=await cmd(svc,t,'apply_configuration',ApplyConfiguration,previewHash=t['applyPreview']['previewHash'],authorization='Synthetic rollback authorization')
    await svc.loop.tick(t)
    prepared=await repo.get(t['id'])
    with pytest.raises(ValueError,match='APPLICATION_RECONCILIATION_REQUIRED'):
        await cmd(svc,prepared,'abort_operation')
    assert d['version_id']==9 and (await repo.get(t['id']))['loopIntent']
    async def update(identity,p,*,_run_lock_held):
        assert p.expected_deployment_version==3 and _run_lock_held
        d.update(version_id=p.version_id,deployment_version=4,runtime_override=p.runtime_override)
    svc.spec.update_deployment=AsyncMock(side_effect=update)
    await svc.loop.tick(await repo.get(t['id']))
    done=await repo.get(t['id'])
    assert done['application']['rollback'] is True and done['application']['versionId']==4
    history=done['applicationHistory'][0]
    assert history['application']['activationAt']==old['activationAt']
    assert history['effect']['snapshot']['metrics']['netRealizedPnl']=='12.50'
    assert done['effect'] is None # old profit is never displayed as the new cohort


@pytest.mark.asyncio
async def test_current_period_freezes_asof_without_requiring_future_sessions(monkeypatch):
    _,repo,svc,_,_,t,_,_=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    t=await repo.command(t['id'],request_id='synthetic-current-month-asof',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'evidence':{**t['evidence'],'scope':{
            'from':'2026-10-16T04:00:00+00:00','toExclusive':'2026-11-01T04:00:00+00:00','asOf':'2026-10-19T14:00:00+00:00'},
            'ledger':{**t['evidence']['ledger'],'daily':[{'date':'2026-10-19','netRealizedPnl':'7.50'}]}}})
    t=await cmd(svc,t,'compare');await svc.loop.tick(t)
    comparison=(await repo.get(t['id']))['comparison']
    assert comparison['status']=='COMPLETE'
    assert [d['date'] for d in comparison['days']]==['2026-10-16']
    assert comparison['conditions']['excludedSessions']==[{'date':'2026-10-19','reason':'SESSION_NOT_FINAL_AT_ASSESSMENT'}]
    assert comparison['executionGap'] is None and comparison['actualScopeComparable'] is False


@pytest.mark.asyncio
@pytest.mark.parametrize('status',['created','attached'])
async def test_real_market_subscription_success_contract_and_continuous_warmup(monkeypatch,status):
    _,repo,svc,_,_,t,engine,args=await configured(monkeypatch)
    t=await cmd(svc,t,'adopt_candidate',AdoptCandidate,configurationHash='c'*64,deploymentId=8)
    # Prepare before the known session; all acquired history remains warmup.
    svc.loop.clock=lambda:datetime(2026,10,16,12,tzinfo=UTC)
    t=await repo.command(t['id'],request_id='synthetic-comparison-for-subscribe',expected_revision=t['revision'],payload={},
        transform=lambda t:{**t,'comparison':{'status':'COMPLETE','economicGate':'PASSED'}})
    t=await cmd(svc,t,'start_forward',StartForward,protocol={'minimumSessions':1,'minimumTrades':1,'minimumNetPnl':0,'maximumDrawdown':100})
    svc.spec._market_data_client.start_subscription=AsyncMock(return_value=SimpleNamespace(status=status))
    sentinel=asyncio.create_task(asyncio.Event().wait())
    svc.loop.listeners[t['id']]=sentinel; svc.loop.listener_ready[t['id']]=svc.loop.clock()
    try:
        await svc.loop.forward_tick(t)
        started=await repo.get(t['id'])
        assert started['forward']['subscriptionReady'] is True
        session=started['forward']['sessions'][0]
        fact=await repo.get(session['preparedFactId'])
        assert fact['payload']['bars']==[]
        assert all(datetime.fromisoformat(b['end'])<=datetime.fromisoformat(fact['payload']['selected_at']) for b in fact['payload']['warmup_bars'])
        # Removing one real pre-session bucket cannot be masked by thousands of
        # remaining rows or repaired by treating historical data as scored feed.
        original=svc.spec._market_data_client.fetch_historical.side_effect
        async def gap(**kw):
            response=await original(**kw)
            del response.items[-10];response.count=len(response.items);return response
        svc.spec._market_data_client.fetch_historical.side_effect=gap
        with pytest.raises(ValueError,match='WARMUP_HISTORY_GAP'):
            await svc.loop.prepare_forward_session(t,await svc.loop.calendar.session(date(2026,10,16)))
    finally:
        sentinel.cancel();await asyncio.gather(sentinel,return_exceptions=True)


@pytest.mark.asyncio
async def test_manual_selection_preview_is_local_and_revision_bound(monkeypatch):
    from src.strategy_spec_service.report_solutions import LocalSelection, manual_task
    _, repo, svc, native, d, _, _, _ = await configured(monkeypatch)
    svc.spec_repo.get_version=AsyncMock(return_value={'package_id':1})
    payload=LocalSelection(deploymentId=8, deploymentVersion=2, versionId=9,
                           overlays='retain', reviewMonths=1, requestId='local-solution-request')
    selected=await manual_task(svc,payload)
    assert selected['route']=='local' and 'studyId' not in selected and 'forward' not in selected
    assert (await manual_task(svc,payload))['id']==selected['id']
    preview=await cmd(svc,selected,'preview_apply',ApplyPreview)
    assert preview['applyPreview']['targetVersionId']==9 and preview['applyPreview']['content']['targetHash']
    with pytest.raises(ValueError,match='AUTHORIZATION_REQUIRED'):
        await cmd(svc,preview,'apply_configuration',ApplyConfiguration,
                  previewHash=preview['applyPreview']['previewHash'],authorization=' ')
    with pytest.raises(ValueError,match='LOCAL_OPERATION'):
        await cmd(svc,preview,'compare')
    d['deployment_version']+=1
    with pytest.raises(ValueError,match='DEPLOYMENT_CHANGED'):
        await manual_task(svc,payload)
    svc.spec_repo.get_version.return_value={'package_id':2}
    d['deployment_version']=2
    with pytest.raises(ValueError,match='PACKAGE_MISMATCH'):
        await manual_task(svc,payload)
    native.call.assert_not_called()


@pytest.mark.asyncio
async def test_report_original_audit_creation_draft_and_replay(monkeypatch):
    from src.strategy_spec_service.report_audit import LinkAudit
    _,repo,svc,native,d,t,_,_=await configured(monkeypatch)
    t=await repo.command(t['id'],request_id='test-audit-unbound',expected_revision=t['revision'],payload={},
        transform=lambda x:{**x,'studyId':None,'evidence':{**x['evidence'],'configurations':[
            {'deploymentId':8,'deploymentVersion':2,'versionId':4,'runtimeOverride':{}}]}})
    svc.loop.strategy_contract=AsyncMock(return_value={'deploymentId':8,'deploymentVersion':2,'versionId':4,
        'runtimeOverride':{},'packageId':1,'workflow':{'fixture':True},'contractHash':'contract'})
    native.audit=AsyncMock(side_effect=[{'campaign':{'campaignId':'campaign','version':1}},
        {'project':{'projectId':'audit'},'rootBranch':{'branchId':'branch'}},
        {'acceptedPlan':None,'configurationHash':'original'}, {'plan':{'planRevisionId':'draft'}}])
    p=LinkAudit(expectedRevision=t['revision'],requestId='create-native-audit-request',deploymentId=8)
    bound=await svc.command(t['id'],'link_audit',p)
    assert bound['audit']['branchId']=='branch' and not bound.get('studyId')
    assert (await svc.command(t['id'],'link_audit',p))['revision']==bound['revision']
    assert native.audit.await_count==2
    saved=await cmd(svc,bound,'save_audit_draft')
    assert saved['audit']['draftId']=='draft' and not saved['audit'].get('runId')
    assert native.audit.call_args.args[1]['expectedConfigurationHash']=='original'
    with pytest.raises(ValueError,match='BINDING_IMMUTABLE'):
        await cmd(svc,saved,'link_audit',LinkAudit,deploymentId=8)
    assert native.audit.await_count==4


@pytest.mark.asyncio
async def test_original_audit_uses_executable_effective_workflow(monkeypatch):
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    _,_,svc,_,d,_,_,_=await configured(monkeypatch)
    contract = await svc.loop.strategy_contract(d['deployment_id'])
    graph = StrategyStudioWorkflowDefinition.model_validate(contract['workflow'])
    assert graph.execution_profile.mode == graph.workflow_config.runtime_mode == 'research'
    assert graph.workflow_config.live_trading_enabled is False
    assert graph.nodes and graph.output_node_id
    assert graph.spec_layering_mode == 'strategy_v3'
    assert contract['contractHash'] == (await svc.loop.strategy_contract(8))['contractHash']


@pytest.mark.asyncio
async def test_stale_original_audit_reservation_does_not_repeat_remote_write(monkeypatch):
    from src.strategy_spec_service.report_audit import LinkAudit
    _,repo,svc,native,_,t,_,_=await configured(monkeypatch)
    t=await repo.command(t['id'],request_id='test-unbound',expected_revision=t['revision'],payload={},
        transform=lambda x:{**x,'studyId':None,'evidence':{**x['evidence'],'configurations':[
            {'deploymentId':8,'deploymentVersion':2,'versionId':4,'runtimeOverride':{}}]}})
    native.audit=AsyncMock(side_effect=ValueError('STUDIO_UNAVAILABLE'))
    p=LinkAudit(expectedRevision=t['revision'],requestId='test-rejected-reservation',deploymentId=8)
    with pytest.raises(ValueError,match='STUDIO_UNAVAILABLE'):
        await svc.command(t['id'],'link_audit',p)
    assert not (await repo.get(t['id'])).get('loopIntent')
    with pytest.raises(ValueError,match='OPERATION_CHANGED'):
        await svc.command(t['id'],'link_audit',p)
    assert native.audit.await_count==1


@pytest.mark.asyncio
@pytest.mark.parametrize("same,descendant,eligible",[(True,True,True),(False,True,False),(True,False,False)])
async def test_optimization_follows_only_same_plan_replay(same,descendant,eligible):
    from src.strategy_spec_service.report_audit import candidate_scopes, status
    async def read(path):
        if path == "projects/p":
            return dict(projectId="p",activeBranchId="retry",title="Research",status="ACTIVE")
        if path == "projects/p/branches":
            return dict(items=[dict(branchId="retry",title="Replay",status="ACTIVE",
                lineagePath=["base","retry"] if descendant else ["other","retry"])])
        if path.endswith("/plans/latest"):
            return dict(plan=dict(planRevisionId="frozen",status="FROZEN",
                contentHash="original" if same or path.startswith("branches/base/") else "different"))
        if path.endswith("/runs"):
            return dict(items=[dict(planRevisionId="frozen",runId=path.split("/")[1],createdAt="2026-01-02")])
        if path=="runs/base/task":
            return dict(status="TERMINATED",stageKey="R04")
        if path=="runs/retry/task":
            return dict(status="RUNNING",stageKey="R05")
        raise AssertionError(path)
    client=SimpleNamespace(audit=read)
    audit=dict(projectId="p",branchId="base",runId="base")
    info=await status(client,audit)
    scopes=await candidate_scopes(client,audit)
    assert info["run"]["runId"]==audit["runId"]=="base"
    assert bool(info["activeReplay"])==descendant
    assert ("retry" in scopes)==eligible
    if eligible:
        assert scopes["retry"]["replayPlanHash"]=="original"
        assert scopes["retry"]["runId"]=="retry"
        assert info["activeReplay"]["progress"]["stageKey"]=="R05"


@pytest.mark.asyncio
async def test_replay_candidate_uses_actual_retry_stage_not_run_prefix(monkeypatch):
    from src.strategy_spec_service import report_audit
    async def scopes(client, audit):
        return {'original':audit, 'replay':dict(runId='run',branchTitle='Replay')}
    monkeypatch.setattr(report_audit, 'candidate_scopes', scopes)
    calls=[]
    async def read(path):
        calls.append(path)
        if path=='projects/p/candidates':
            return dict(items=[dict(candidateId=str(i),label='Variant',status='ACTIVE',
                    registrationKind='STAGE',sourceStageRunId=stage,branchId='replay')
                for i,stage in enumerate(('opaque','run:R07:1','old',None))])
        assert path=='runs/run/stages'
        return dict(items=[dict(stageRunId='opaque',runId='run'),dict(stageRunId='old',runId='other')])
    data=await report_audit.audit_candidates(SimpleNamespace(audit=read),dict(projectId='p',branchId='original'))
    assert [item['candidateId'] for item in data['items']]==['0']
    assert calls==['projects/p/candidates','runs/run/stages']
