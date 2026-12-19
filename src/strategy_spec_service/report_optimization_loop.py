"""Durable Report lifecycle adapters. Scientific gates remain native Studio gates.

Forward economics consume the SDK kernel and a journal of newly observed market
bars. Application waits for an ownership-safe flat boundary; never rewrites an
old episode's rules. No combination tables or old-data processing belong here.
"""
from __future__ import annotations
import asyncio
import calendar as month_calendar
import copy
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from fastapi.encoders import jsonable_encoder
from pydantic import Field
from typing import Literal
from ati_shared_sdk.common.historical_runtime import prepared as kernel
from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.execution_templates import resolve_fee_profile
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from .report_optimization import Mutation, Strict, native_data, now
from .combination_jobs import input_digest
from .report_solutions import preview_content
from .combination_calendar import CashEquityCalendar
from .combination_history import _utc
from .performance import load_performance_ledger

LOGGER = logging.getLogger(__name__)
NY = ZoneInfo('America/New_York')


class AdoptCandidate(Mutation):
    configurationHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    deploymentId: int = Field(gt=0)
    baselinePolicy: Literal["STUDY_C0","FROZEN_DEPLOYMENT"] = "STUDY_C0"


class ForwardProtocol(Strict):
    minimumSessions: int = Field(ge=1, le=252)
    minimumTrades: int = Field(ge=1)
    minimumNetPnl: float = Field(allow_inf_nan=False)
    maximumDrawdown: float = Field(ge=0, allow_inf_nan=False)


class StartForward(Mutation):
    protocol: ForwardProtocol


class ApplyPreview(Mutation):
    rollback: bool = False


class ApplyConfiguration(Mutation):
    previewHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    authorization: str = Field(min_length=1, max_length=4000)


class ReviewDecision(Mutation):
    reviewId: str = Field(min_length=1, max_length=64)
    outcome: str = Field(pattern=r'^(KEEP|RESEARCH|ROLLBACK)$')
    rationale: str = Field(min_length=1, max_length=4000)


LOOP_MODELS = {
    'adopt_candidate': AdoptCandidate, 'compare': Mutation,
    'start_forward': StartForward, 'stop_forward': Mutation, 'restart_forward':Mutation, 'abort_operation':Mutation,
    'preview_apply': ApplyPreview, 'apply_configuration': ApplyConfiguration,
    'refresh_effect': Mutation, 'review_effect': Mutation, 'review_decision': ReviewDecision,
}


def encode(value):
    return jsonable_encoder(value, custom_encoder={Decimal:str})


def semantic_spec(spec):
    spec = copy.deepcopy(spec)
    for key in ('specHash', 'metadata', 'strategyV3Projection'):
        spec.pop(key, None)
    return spec


def frozen_execution(config):
    """Select an implemented contract; reject unsupported assumptions explicitly."""
    e = config['economics']
    if e['currency'] != 'USD' or e['sessionPolicy'] != {'marketSession':'RTH'} or not e['intradayFlatPolicy']['enabled']:
        raise ValueError('FORWARD_REQUIRES_USD_RTH_INTRADAY_FLAT')
    fees = e['fees']
    if set(fees) != {'feeProfileId','snapshot'}:
        raise ValueError('FORWARD_REGISTERED_FEE_PROFILE_REQUIRED')
    profile = resolve_fee_profile(fees['feeProfileId'])
    if (input_digest(profile.model_dump(mode='json', by_alias=True, exclude_none=True)) != input_digest(fees['snapshot'])
            or e['feeScheduleRef'] != profile.fee_profile_id or profile.currency != e['currency']):
        raise ValueError('FROZEN_FEE_PROFILE_CHANGED')
    execution = {**e['executionOptions'], 'initialCash':e['initialCash'], 'defaultQuantity':e['quantity'],
        'currency':e['currency'], 'slippageModel':e['slippage'], 'commissionModel':'IBKR_DEFAULT',
        'feeProfileId':fees['feeProfileId'], 'researchQuantity':{'mode':'FIXED','fixed':e['quantity']},
        'hardLimits':e['riskLimits'], 'intradayFlatPolicy':{k:e['intradayFlatPolicy'][k] for k in ('noEntryBeforeCloseMinutes','forceCloseBeforeCloseMinutes')}}
    capability = kernel.capability(config['definition'], execution)
    if not capability['available']:
        raise ValueError('OPTIMIZATION_RUNTIME_UNSUPPORTED:' + str(capability['reason']))
    return execution


def forward_verdict(sessions, protocol):
    """Only complete, gap-free real-feed sessions enter the preregistered gate."""
    complete = [s for s in sessions if s.get('state') == 'COMPLETED']
    trades = sum(s['result']['roundCount'] for s in complete)
    net = sum((Decimal(str(s['result']['netRealizedPnl'])) for s in complete), Decimal(0))
    # Absolute currency drawdown across the continuous carried account curve.
    peak = Decimal(0); maximum = Decimal(0); cumulative = Decimal(0)
    for session in complete:
        initial = Decimal(str(session['payload']['execution']['initialCash']))
        for point in session['result']['equityCurve']:
            value = cumulative + Decimal(str(point['value'])) - initial
            peak = max(peak, value); maximum = max(maximum, peak-value)
        cumulative += Decimal(str(session['result']['netRealizedPnl']))
    enough = len(complete) >= protocol['minimumSessions'] and trades >= protocol['minimumTrades']
    valid = not any(s.get('state') in {'GAP','ERROR','ENGINE_CHANGED','MISSED_BEFORE_PREPARATION'} for s in sessions)
    status = 'INSUFFICIENT' if not enough or not valid else 'PASSED' if net >= Decimal(str(protocol['minimumNetPnl'])) and maximum <= Decimal(str(protocol['maximumDrawdown'])) else 'FAILED'
    return {'status':status, 'sessions':len(complete), 'trades':trades, 'netPnl':str(net),
            'maxDrawdown':str(maximum), 'source':'NEW_MARKET_OBSERVATIONS', 'evidenceHash':input_digest(sessions)}


def calendar_months(at, months):
    local = at.astimezone(NY)
    index = local.year * 12 + local.month - 1 + months
    year, month = divmod(index, 12); month += 1
    return local.replace(year=year, month=month, day=min(local.day, month_calendar.monthrange(year,month)[1]))


class OptimizationLoop:
    def __init__(self, service, *, calendar=None, clock=None):
        self.svc = service
        self.repo = service.repo
        self.spec = service.spec
        self.calendar = calendar or CashEquityCalendar()
        self.clock = clock or (lambda:datetime.now(UTC))
        self.worker = None
        self.broker = None
        self.listeners = {}
        self.listener_ready = {}

    def allowed_actions(self,task):
        if task.get('pendingNative'): return ['studio']
        if task.get('loopIntent'):
            actions=[task['loopIntent']['name']]
            if not task.get('applicationCommit') or task['applicationCommit'].get('commandHash')!=task['loopIntent']['hash']:
                actions.append('abort_operation')
            return actions
        if task['state']=='CANCELLED': return ['resume']
        if task['state'] in {'KEEP','REJECT'}: return []
        if task.get('kind')=='PREVIEW': return ['commit_assessment']
        if not task.get('plan'): return ['commit_plan','decision','cancel']
        if task.get('route') == 'local':
            actions = ['preview_apply']
            if task.get('applyPreview'): actions.append('apply_configuration')
            if task.get('application'): actions.extend(['refresh_effect','review_effect','review_decision'])
            return actions
        actions=['cancel']
        if not task.get('application'): actions.append('decision')
        if not task.get('candidate'):
            if task.get('audit'):
                return actions+['save_audit_draft','start_audit','adopt_audit']
            if not task.get('studyId'): actions.append('link_audit')
            return actions+['studio','bind_study']+(['adopt_candidate'] if task.get('studyId') else [])
        if not task.get('comparison'): return actions+['compare']
        if task['comparison'].get('economicGate')!='PASSED': return actions
        f=task.get('forward')
        if not f: return actions+['start_forward']
        if f.get('state') not in {'STOPPED','COMPLETED','FAILED'}: actions.append('stop_forward')
        if f.get('state') in {'STOPPED','FAILED'}: actions.append('restart_forward')
        if f.get('verdict',{}).get('status')=='PASSED':
            actions.append('preview_apply')
            if task.get('applyPreview'): actions.append('apply_configuration')
        if task.get('application'): actions+=['refresh_effect','review_effect']
        if any(not r.get('decision') for r in task.get('reviews',[])): actions.append('review_decision')
        return actions

    def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self.run(), name='report-optimization-loop')

    async def close(self):
        tasks = [t for t in [self.worker,*self.listeners.values()] if t]
        for t in tasks: t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.worker = None

    async def save(self, task, key, event, transform):
        def update(current):
            if current.get('pendingNative'):
                raise ValueError('NATIVE_COMMAND_RECONCILIATION_REQUIRED')
            value = transform(copy.deepcopy(current))
            value['allowedActions']=self.allowed_actions(value)
            value.setdefault('timeline', []).append({'event':event, 'at':now(), 'details':{'receipt':key}})
            return value
        return await self.repo.command(task['id'], request_id=key[:64], expected_revision=task['revision'],
            payload={'event':event,'key':key}, transform=update)

    async def command(self, identity, name, p, headers):
        # Reserve the immutable external envelope before any I/O. Exact retries
        # after lost replies return the original command receipt.
        if name == 'abort_operation':
            task=await self.repo.get(identity)
            intent=task.get('loopIntent')
            if not intent: raise ValueError('NO_PENDING_OPERATION')
            conflict_abort=False
            if intent['name']=='apply_configuration':
                preview=task['applyPreview']; d=await self.svc.spec_repo.get_deployment(preview['deploymentId'])
                marker=d.get('runtime_override',{}).get('_reportOptimization',{})
                if marker.get('applicationId')==preview['applicationId']:
                    raise ValueError('APPLICATION_RECONCILIATION_REQUIRED')
                conflict_abort=d['deployment_version']!=preview['deploymentVersion']
            def abort(current):
                if current.get('loopIntent',{}).get('hash')!=intent['hash']:
                    raise ValueError('OPTIMIZATION_OPERATION_CHANGED')
                # Once the cutover is durably prepared, the worker may be in
                # its external write. Never remove its recovery intent. A newer
                # foreign CAS proves that write cannot commit and may be closed.
                if ((current.get('applicationCommit') or {}).get('commandHash')==intent['hash'] and not conflict_abort):
                    raise ValueError('APPLICATION_RECONCILIATION_REQUIRED')
                return {**current,'loopIntent':None,'state':'WAITING_AGENT',
                    'timeline':[*current.get('timeline',[]),{'event':'operation_aborted','at':now(),'details':intent}]}
            return await self.repo.command(identity,request_id=p.requestId,expected_revision=p.expectedRevision,
                payload={'command':name,**p.model_dump(mode='json')},transform=abort)
        envelope = {'command':name,**p.model_dump(mode='json')}
        key = input_digest(envelope)
        task = await self.repo.command(identity, request_id=p.requestId,
            expected_revision=p.expectedRevision, payload=envelope,
            transform=lambda t:self.reserve(t,name,envelope,key))
        current = await self.repo.get(identity)
        if not current.get('loopIntent') or current['loopIntent']['hash'] != key:
            # Completed retries do not repeat external mutations.
            return current
        task = current
        if name == 'adopt_candidate':
            try:
                return await self.adopt(task, p, headers, key)
            except (ValueError,KeyError) as exc:
                await self.finish(task,key,{'state':'WAITING_AGENT','lastRejectedOperation':{
                    'name':name,'code':str(exc)[:300],'at':now()}})
                raise
        if name in {'compare','apply_configuration','review_effect'}:
            # Background work survives HTTP/MCP disconnect and process restart.
            return task
        try:
            return await self.immediate(task, name, p, key)
        except (ValueError,KeyError) as exc:
            await self.finish(task,key,{'state':task.get('previousState','WAITING_AGENT'),
                'lastRejectedOperation':{'name':name,'code':str(exc)[:300],'at':now()}})
            raise

    def reserve(self, task, name, envelope, key):
        if task.get('kind') != 'TASK' or not task.get('plan'):
            raise ValueError('OPTIMIZATION_PLAN_REQUIRED')
        if task.get('loopIntent') or task.get('pendingNative'):
            raise ValueError('OPTIMIZATION_OPERATION_PENDING')
        if task['state'] in {'KEEP','REJECT','CANCELLED'}:
            raise ValueError('OPTIMIZATION_TERMINAL')
        if task.get('route') == 'local' and name not in self.allowed_actions(task):
            raise ValueError('LOCAL_OPERATION_NOT_AVAILABLE')
        if name not in {'adopt_candidate','link_audit','save_audit_draft','start_audit','adopt_audit'} and not task.get('candidate'):
            raise ValueError('QUALIFIED_CANDIDATE_REQUIRED')
        if name == 'compare' and task.get('comparison'):
            raise ValueError('COMPARISON_ALREADY_FROZEN')
        if name in {'start_forward','restart_forward'} and (not task.get('comparison') or task['comparison']['status'] != 'COMPLETE' or task['comparison'].get('economicGate') != 'PASSED'):
            raise ValueError('SAME_CONDITION_COMPARISON_REQUIRED')
        if name == 'apply_configuration':
            preview = task.get('applyPreview',{})
            if preview.get('previewHash') != envelope['previewHash'] or _utc(preview['expiresAt']) < self.clock():
                raise ValueError('APPLY_PREVIEW_EXPIRED_OR_CHANGED')
            if not envelope['authorization'].strip():
                raise ValueError('APPLICATION_AUTHORIZATION_REQUIRED')
            if not preview.get('content') or input_digest({k:v for k,v in preview.items() if k!='previewHash'}) != preview['previewHash']:
                raise ValueError('APPLICATION_REFRESH_PREVIEW_REQUIRED')
            if not preview['rollback'] and task.get('route') != 'local' and task.get('forward',{}).get('verdict',{}).get('status') != 'PASSED':
                raise ValueError('NEW_MARKET_FORWARD_GATE_REQUIRED')
        return {**task,'loopIntent':{'name':name,'envelope':envelope,'hash':key,'reservedAt':now()},
                'state': {'compare':'COMPARISON_PENDING','apply_configuration':'APPLICATION_PENDING',
                          'review_effect':'REVIEW_PENDING'}.get(name,task['state'])}

    async def finish(self, task, key, updates):
        return await self.save(task, 'loop-done-'+key[:48],task['loopIntent']['name'],
            lambda t:{**t,**updates,'loopIntent':None,'operationError':None})

    async def strategy_contract(self, deployment_id):
        from ati_shared_sdk.common.strategy_v3_runtime import strategy_v3_from_effective_runtime
        d=await self.svc.spec_repo.get_deployment(deployment_id)
        if not d: raise KeyError('DEPLOYMENT_NOT_FOUND')
        bundle=await self.spec._get_version_bundle_or_raise(d['version_id'])
        effective=self.spec._effective_spec_for_deployment(bundle,d)
        workflow=self.spec._build_workflow_definition(bundle.model_copy(update={'normalized_spec':effective}),d)
        doc=workflow.model_dump(mode='json',by_alias=True)
        # The effective SPEC includes the live overlay; do not compile away its
        # frozen per-deployment Risk/EE by reading only the package projection.
        rules={'riskSpec':effective.risk_management_spec.model_dump(mode='json',by_alias=True,exclude_none=True),
               'eeSpec':effective.exit_engine_spec.model_dump(mode='json',by_alias=True,exclude_none=True)}
        doc.update(specLayeringMode='strategy_v3')
        # The SDK resolves workflowConfig first when decoding a serialized graph.
        doc['workflowConfig'].update(runtimeMode='research',liveTradingEnabled=False)
        doc['executionProfile']['mode']='research'
        doc['runtimeSpecs']=strategy_v3_from_effective_runtime(rules['riskSpec'],rules['eeSpec'],timeframe=workflow.execution_profile.timeframe)
        return {'deploymentId':deployment_id,'packageId':d['package_id'],'versionId':d['version_id'],
                'deploymentVersion':d['deployment_version'],'runtimeOverride':d.get('runtime_override',{}),
                'workflow':doc,'specHash':effective.spec_hash,'contractHash':input_digest(doc)}

    async def adopt(self, task, p, headers, key):
        if task.get('candidate'):
            raise ValueError('CANDIDATE_ALREADY_FROZEN')
        if not task.get('studyId'):
            raise ValueError('NATIVE_STUDY_REQUIRED')
        client = self.svc.studio_factory(self.spec,headers)
        handoff = native_data(await client.call('research_study_export_candidate',
            {'studyId':task['studyId'],'configurationHash':p.configurationHash}))
        if (handoff.get('studyId') != task['studyId'] or handoff.get('configurationHash') != p.configurationHash
                or handoff.get('qualification',{}).get('candidates',{}).get(p.configurationHash,{}).get('status') != 'QUALIFIED'):
            raise ValueError('NATIVE_QUALIFICATION_REQUIRED')
        d = await self.svc.spec_repo.get_deployment(p.deploymentId)
        if not d or d['package_id'] != task['packageId']:
            raise ValueError('DEPLOYMENT_PACKAGE_MISMATCH')
        frozen = next((c for c in task['evidence']['configurations'] if c['deploymentId']==p.deploymentId),None)
        if not frozen or frozen['deploymentVersion'] != d['deployment_version']:
            raise ValueError('ASSESSMENT_DEPLOYMENT_CHANGED')
        bundle = await self.spec._get_version_bundle_or_raise(d['version_id'])
        effective = self.spec._effective_spec_for_deployment(bundle,d)
        baseline = handoff['configurations'][handoff['baselineHash']]
        from ati_shared_sdk.common.schemas import StrategySpecDocument
        base_bundle=bundle.model_copy(update={'normalized_spec':StrategySpecDocument.model_validate(baseline['normalizedSpec'])})
        native_effective=self.spec._effective_spec_for_deployment(base_bundle,{**d,'runtime_override':{}})
        if p.baselinePolicy=='STUDY_C0' and semantic_spec(effective.model_dump(mode='json', by_alias=True, exclude_none=True)) != semantic_spec(native_effective.model_dump(mode='json',by_alias=True,exclude_none=True)):
            raise ValueError('STUDY_BASELINE_DOES_NOT_MATCH_EFFECTIVE_DEPLOYMENT')
        config = handoff['configurations'][p.configurationHash]
        if p.baselinePolicy=='FROZEN_DEPLOYMENT':
            # Structural/parameter candidates may originate in another native
            # Study. B is the actual assessed configuration, never the changed
            # candidate's C0. Both are subsequently replayed on identical data.
            original=await self.strategy_contract(p.deploymentId)
            baseline={'definition':original['workflow'],'economics':copy.deepcopy(config['economics']),
                'modelBinding':None,'normalizedSpec':effective.model_dump(mode='json',by_alias=True,exclude_none=True),
                'provenance':{'source':'ASSESSED_DEPLOYMENT','versionId':d['version_id'],'deploymentVersion':d['deployment_version']}}
            handoff=copy.deepcopy(handoff)
            handoff['nativeStudyBaselineHash']=handoff['baselineHash']
            handoff['baselineHash']=input_digest(baseline)
            handoff['configurations'][handoff['baselineHash']]=baseline
        execution = frozen_execution(config)
        base_execution = frozen_execution(baseline)
        if execution != base_execution:
            raise ValueError('BASELINE_CANDIDATE_ECONOMICS_DIFFER')
        contract = {'deploymentId':p.deploymentId, 'deploymentVersion':d['deployment_version'],
            'oldVersionId':d['version_id'], 'oldRuntimeOverride':d.get('runtime_override',{}),
            'runtimeProfileKey':d['runtime_profile_key'],'symbolOverride':d.get('symbol_override'), 'packageId':task['packageId'],
            'handoff':handoff,'execution':execution,'engineDigest':kernel.engine_digest()}
        contract['candidateHash'] = input_digest(contract)
        return await self.finish(task,key,{'candidate':contract,'state':'CANDIDATE_FROZEN'})

    async def immediate(self,task,name,p,key):
        if name == 'restart_forward':
            previous=task.get('forward')
            if not previous or previous['state'] not in {'FAILED','STOPPED'}:
                raise ValueError('FORWARD_RESTART_REQUIRES_TERMINAL_ATTEMPT')
            task={**task,'forwardAttempts':[*task.get('forwardAttempts',[]),previous], 'forward':None}
            p=StartForward(expectedRevision=p.expectedRevision,requestId=p.requestId,protocol=previous['protocol'])
            name='start_forward'
        if name == 'start_forward':
            if task.get('forward'):
                raise ValueError('FORWARD_PROTOCOL_IMMUTABLE')
            # Start from the next *complete* session. Acquisition starts before
            # the first economic bucket; historical cached bars only warm up.
            day = self.clock().astimezone(NY).date()
            session = await self.calendar.session(day)
            while session.closed or session.session_open <= self.clock():
                day += timedelta(days=1); session = await self.calendar.session(day)
            forward = {'protocol':p.protocol.model_dump(), 'startedAt':self.clock().isoformat(),
                'nextSessionDate':day.isoformat(),'sessions':[], 'attempt':len(task.get('forwardAttempts',[]))+1, 'state':'WAITING_SESSION',
                'verdict':{'status':'INSUFFICIENT'}, 'candidateHash':task['candidate']['candidateHash']}
            return await self.finish(task,key,{'forward':forward,'forwardAttempts':task.get('forwardAttempts',[]),'state':'FORWARD_RUNNING'})
        if name == 'stop_forward':
            forward = copy.deepcopy(task.get('forward') or {})
            forward.update(state='STOPPED', stoppedAt=now())
            return await self.finish(task,key,{'forward':forward,'state':'FORWARD_STOPPED'})
        if name == 'preview_apply':
            c=task['candidate']; d=await self.svc.spec_repo.get_deployment(c['deploymentId'])
            if not d: raise ValueError('DEPLOYMENT_NOT_FOUND')
            if p.rollback:
                if not task.get('application'):
                    raise ValueError('NO_APPLIED_CONFIGURATION_TO_ROLL_BACK')
                a=task['application']
                if d['deployment_version']!=a['deploymentVersion'] or d['version_id']!=a['versionId']:
                    raise ValueError('ROLLBACK_CURRENT_CONFIGURATION_CHANGED')
                if a['rollback']: raise ValueError('ALREADY_ROLLED_BACK')
                target=c['oldVersionId']; override=c['oldRuntimeOverride']
            else:
                if (d['deployment_version']!=c['deploymentVersion'] or d['version_id']!=c['oldVersionId']
                        or d.get('runtime_override',{})!=c['oldRuntimeOverride']):
                    raise ValueError('CANDIDATE_BASELINE_DEPLOYMENT_CHANGED')
                if task.get('route') == 'local':
                    target, override = c['versionId'], c['targetOverride']
                else:
                    if task.get('comparison',{}).get('economicGate') != 'PASSED': raise ValueError('ECONOMIC_TOLERANCE_NOT_MET')
                    if task.get('forward',{}).get('verdict',{}).get('status') != 'PASSED':
                        raise ValueError('NEW_MARKET_FORWARD_GATE_REQUIRED')
                    target=None
                    config=c['handoff']['configurations'][c['handoff']['configurationHash']]
                    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk, merge_effective_risk_specs
                    risk=compile_strategy_v3_risk(config['definition']['runtimeSpecs']['riskSpec'])
                    risk=merge_effective_risk_specs(risk,{'enabled':True,'rules':{'position':[{
                        'ruleId':'study.intraday-flat','type':'no_overnight_positions','enabled':True,
                        'params':c['execution']['intradayFlatPolicy']}]}})
                    # Preserve non-policy operational bindings, replace all previous
                    # EE overlays, and bind the exact frozen order size.
                    override={k:v for k,v in c['oldRuntimeOverride'].items() if k not in {'riskEeOverlay','quantity'}}
                    override.update(quantity=c['execution']['defaultQuantity'], riskEeOverlay={
                        'riskManagementSpec':risk,'exitEngineSpec':kernel.compile_strategy_v3_exit(config['definition']['runtimeSpecs']['eeSpec'],timeframe=config['definition']['executionProfile']['timeframe']).model_dump(mode='json',by_alias=True,exclude_none=True),
                        'note':'Optimization '+task['id']})
            content = await preview_content(self.svc, d, target, override,
                None if target is not None else config['normalizedSpec'])
            if task.get('route') == 'local' and not p.rollback and (
                    c['targetHash'] != content['targetHash'] or c['currentHash'] != content['currentHash']):
                raise ValueError('LOCAL_SOLUTION_CHANGED')
            preview={'content':content,'deploymentId':c['deploymentId'],'deploymentVersion':d['deployment_version'],
                'currentVersionId':d['version_id'],'currentOverrideHash':input_digest(d.get('runtime_override',{})),
                'targetVersionId':target,'runtimeOverride':override,'rollback':p.rollback,
                'candidateHash':c['candidateHash'], 'policy':'WAIT_FOR_FLAT_AND_NO_PENDING_ORDERS',
                'expiresAt':(self.clock()+timedelta(minutes=15)).isoformat()}
            preview['applicationId']='apply-'+input_digest({'task':task['id'],'revision':task['revision'],'preview':preview})[:40]
            preview['runtimeOverride']={**preview['runtimeOverride'],'_reportOptimization':{
                'taskId':task['id'],'applicationId':preview['applicationId'],'candidateHash':c['candidateHash']}}
            preview['previewHash']=input_digest(preview)
            return await self.finish(task,key,{'applyPreview':preview})
        if name == 'refresh_effect':
            updates=await self.effect(task)
            return await self.finish(task,key,updates)
        if name == 'review_decision':
            reviews=copy.deepcopy(task.get('reviews',[]))
            review=next((r for r in reviews if r['id']==p.reviewId),None)
            if not review or review.get('decision'):
                raise ValueError('REVIEW_NOT_FOUND_OR_ALREADY_DECIDED')
            review['decision']={'outcome':p.outcome,'rationale':p.rationale,'at':now()}
            return await self.finish(task,key,{'reviews':reviews,'state':'REVIEWED'})
        raise ValueError('OPTIMIZATION_COMMAND_UNSUPPORTED')

    async def run(self):
        while True:
            try:
                for task in await self.repo.list_tasks():
                    try:
                        await self.tick(task)
                    except asyncio.CancelledError: raise
                    except Exception as exc:
                        LOGGER.exception('Optimization task %s',task['id'])
                        current=await self.repo.get(task['id'])
                        error={'code':str(exc)[:300], 'at':now()}
                        if (current.get('operationError') or {}).get('code') != error['code']:
                            await self.save(current,'err-'+input_digest({'rev':current['revision'],'error':error})[:48],
                                'operation_failed',lambda t:{**t,'operationError':error})
            except asyncio.CancelledError: raise
            except Exception: LOGGER.exception('Optimization scheduler')
            await asyncio.sleep(5)

    async def tick(self,task):
        intent=task.get('loopIntent')
        if intent:
            name=intent['name']; key=intent['hash']
            if name=='compare': return await self.compare(task,key)
            if name=='apply_configuration': return await self.apply(task,key)
            if name=='review_effect': return await self.review(task,key)
            # Adoption needs request-scoped OAuth; an exact MCP retry recovers.
            return
        if task['state'] in {'CANCELLED','KEEP','REJECT'}:
            listener=self.listeners.pop(task['id'],None)
            if listener: listener.cancel()
            if task.get('forward',{}).get('subscriptionReady'):
                profile=task['candidate']['handoff']['configurations'][task['candidate']['handoff']['configurationHash']]['definition']['executionProfile']
                await self.spec._market_data_client.stop_subscription(f"{profile['symbol']}|bar_{profile['timeframe']}",
                    owner_id='report-forward:'+task['id'],source='report-forward',symbol=profile['symbol'])
                return await self.save(task,'terminal-feed-'+input_digest({'state':task['state'],'revision':task['revision']})[:42],
                    'forward_feed_released',lambda t:{**t,'forward':{**t['forward'],'subscriptionReady':False}})
            return
        if task.get('forward',{}).get('state') not in (None,'STOPPED','COMPLETED','FAILED'):
            return await self.forward_tick(task)
        if task.get('forward',{}).get('subscriptionReady'):
            forward=task['forward']; profile=task['candidate']['handoff']['configurations'][task['candidate']['handoff']['configurationHash']]['definition']['executionProfile']
            await self.spec._market_data_client.stop_subscription(f"{profile['symbol']}|bar_{profile['timeframe']}",
                owner_id='report-forward:'+task['id'],source='report-forward',symbol=profile['symbol'])
            listener=self.listeners.pop(task['id'],None)
            if listener: listener.cancel()
            return await self.save(task,'feed-release-'+input_digest({'attempt':forward.get('attempt',1),'state':forward['state']})[:45],
                'forward_feed_released',lambda t:{**t,'forward':{**t['forward'],'subscriptionReady':False}})
        if task.get('application'):
            updates=await self.effect(task)
            if any(task.get(k)!=v for k,v in updates.items()):
                return await self.save(task,'effect-'+input_digest(updates)[:48],'effect_refresh',lambda t:{**t,**updates})

    async def instrument(self,workflow):
        if self.broker is None: raise ValueError('BROKER_METADATA_UNAVAILABLE')
        symbol=workflow['executionProfile']['symbol']
        rows=await self.broker.request_contract_details({'symbol':symbol,'secType':'STK','currency':'USD','exchange':'SMART'})
        rows=[r for r in rows if r.get('contract',{}).get('symbol')==symbol
              and r['contract'].get('secType')=='STK' and r['contract'].get('currency')=='USD']
        if len(rows)!=1 or not rows[0]['contract'].get('conId'):
            raise ValueError('AMBIGUOUS_INSTRUMENT_IDENTITY')
        row=rows[0]; tick=row.get('minTick')
        if type(tick) not in (int,float) or tick<=0: raise ValueError('TICK_SIZE_EVIDENCE_REQUIRED')
        return {'instrumentId':'conid:'+str(row['contract']['conId']),'symbol':symbol,
            'assetClass':'equity','currency':'USD','pointValue':1,'tickSize':tick,
            'contract':row['contract'],'observedAt':self.clock().isoformat(),'source':'broker-contract-details'}

    async def compare(self,task,key):
        from .combination_history import CachedReportHistoryProvider
        c=task['candidate']; h=c['handoff']
        if c['engineDigest'] != kernel.engine_digest(): raise ValueError('FROZEN_ENGINE_CHANGED')
        baseline=h['configurations'][h['baselineHash']]; candidate=h['configurations'][h['configurationHash']]
        # One immutable broker instrument and history source, two full runs.
        instrument=await self.instrument(candidate['definition'])
        start=_utc(task['evidence']['scope']['from']); end=min(_utc(task['evidence']['scope']['toExclusive']),_utc(task['evidence']['scope'].get('asOf',task['evidence']['scope']['toExclusive'])))
        if end>self.clock(): raise ValueError('COMPARISON_PERIOD_NOT_FINAL')
        workflow=kernel._workflow(candidate['definition'])
        base_workflow=kernel._workflow(baseline['definition'])
        if (workflow.execution_profile.symbol,workflow.execution_profile.timeframe)!=(base_workflow.execution_profile.symbol,base_workflow.execution_profile.timeframe):
            raise ValueError('SAME_CONDITION_SYMBOL_TIMEFRAME_REQUIRED')
        requirements=HistoryRequirement().union(*kernel.history_requirements(workflow).values(),
                                               *kernel.history_requirements(base_workflow).values())
        provider=CachedReportHistoryProvider(self.spec._market_data_client,calendar=self.calendar)
        day=start.astimezone(NY).date(); results=[]; excluded=[]; origins=None
        while day<=end.astimezone(NY).date():
            session=await self.calendar.session(day)
            if not session.closed and start<=session.session_open and session.session_close<=end:
                if origins is None: origins=session.session_open
                history=await provider.prepare(symbol=workflow.execution_profile.symbol,
                    timeframe=workflow.execution_profile.timeframe,selected_at=session.session_open,
                    session=session.payload(),requirement=requirements,history_anchor=origins,
                    require_contiguous_context=True)
                common={'execution':c['execution'],'instrument':instrument,'bars':list(history.bars),
                    'warmup_bars':list(history.warmup_bars),'session':session.payload(),
                    'selected_at':session.session_open.isoformat()}
                pair={}
                for label,config in [('B',baseline),('C',candidate)]:
                    payload={**common,'workflow':config['definition']}
                    manifest=await asyncio.to_thread(kernel.prepared_manifest,**payload)
                    result=await asyncio.to_thread(kernel.run_prepared,**payload,expected_manifest=manifest)
                    pair[label]=result
                results.append({'date':day.isoformat(),'sourceHash':history.manifest['normalizedContentHash'],**pair})
            elif not session.closed and start<=session.session_open<end:
                excluded.append({'date':day.isoformat(),'reason':'SESSION_NOT_FINAL_AT_ASSESSMENT'})
            day+=timedelta(days=1)
        if not results: raise ValueError('NO_COMPLETE_COMPARISON_SESSIONS')
        b=sum(Decimal(str(r['B']['netRealizedPnl'])) for r in results)
        cc=sum(Decimal(str(r['C']['netRealizedPnl'])) for r in results)
        actual=task['evidence']['ledger']['metrics'].get('netRealizedPnl')
        # Account A spans only this deployment/version when its facts agree.
        configs=task['evidence']['configurations']
        actual_days={row['date'] for row in task['evidence']['ledger'].get('daily',[])}
        replay_days={row['date'] for row in results}
        contributions=task['evidence']['ledger'].get('contributions',[])
        a_comparable=(len(configs)==1 and configs[0]['deploymentId']==c['deploymentId']
            and actual_days.issubset(replay_days)
            and bool(actual_days or Decimal(str(actual or 0))==0)
            and all(row.get('deploymentId')==c['deploymentId'] and row.get('versionId')==c['oldVersionId'] for row in contributions))
        comparison={'status':'COMPLETE','baselineNetPnl':str(b),'candidateNetPnl':str(cc),
            'candidateIncrement':str(cc-b),'economicGate':'PASSED' if cc-b>=-Decimal(str(task['plan']['economicTolerance'])) else 'FAILED','actualNetPnl':actual,
            'executionGap':str(Decimal(str(actual))-b) if actual is not None and a_comparable else None,
            'actualScopeComparable':a_comparable,'statisticalSignificanceEstablished':False,
            'candidateHash':c['candidateHash'],'conditions':{'execution':c['execution'],'instrument':instrument,
                'sourceOrigin':origins.isoformat(),'sourceEndExclusive':end.isoformat(),'scope':task['evidence']['scope'],'excludedSessions':excluded,'engineDigest':c['engineDigest']},
            'days':results,'evidenceHash':input_digest(results)}
        return await self.finish(task,key,{'comparison':comparison,'state':'COMPARISON_READY'})

    async def prepare_forward_session(self,task,session):
        c=task['candidate']; f=task['forward']; config=c['handoff']['configurations'][c['handoff']['configurationHash']]
        workflow=kernel._workflow(config['definition']); execution=copy.deepcopy(c['execution'])
        previous=[s for s in f['sessions'] if s['state']=='COMPLETED']
        if previous:
            last=await self.repo.get(previous[-1]['factId'])
            execution['initialCash']=last['result']['endingCash']
            # The complete observed prefix is the immutable feature origin.
            warmup=last['payload']['warmup_bars']+last['payload']['bars']
            instrument=last['payload']['instrument']
        else:
            instrument=await self.instrument(config['definition'])
            requirement=HistoryRequirement().union(*kernel.history_requirements(workflow).values())
            seconds=require_fixed_bar_timeframe_seconds(workflow.execution_profile.timeframe)
            origin=min(HistoryCoveragePlanner.conservative_start(session.session_open,requirement,bar_interval_seconds=seconds),
                       session.session_open-timedelta(days=14))
            response=await self.spec._market_data_client.fetch_historical(symbol=workflow.execution_profile.symbol,
                timeframe=workflow.execution_profile.timeframe,start=origin,end=session.session_open,schedule_backfill=False)
            if response.symbol!=workflow.execution_profile.symbol or response.timeframe!=workflow.execution_profile.timeframe or response.count!=len(response.items):
                raise ValueError('FORWARD_WARMUP_SOURCE_IDENTITY_MISMATCH')
            warmup=[]
            for bar in response.items:
                if bar.start is None or bar.end is None: raise ValueError('FORWARD_WARMUP_BOUNDARIES_MISSING')
                if _utc(bar.end)>session.session_open or _utc(bar.end)<=origin: continue
                if (bar.is_closed is False or _utc(bar.end)-_utc(bar.start)!=timedelta(seconds=seconds)
                        or _utc(bar.timestamp) not in {_utc(bar.start),_utc(bar.end)}):
                    raise ValueError('FORWARD_WARMUP_BAR_INVALID')
                warmup.append({k:getattr(bar,k) for k in ('open','high','low','close','volume')})
                warmup[-1].update(timestamp=_utc(bar.start).isoformat(),start=_utc(bar.start).isoformat(),
                    end=_utc(bar.end).isoformat(),symbol=workflow.execution_profile.symbol,
                    timeframe=workflow.execution_profile.timeframe,is_closed=True)
            if not warmup: raise ValueError('FORWARD_WARMUP_UNAVAILABLE')
            kernel._bars(warmup)
            # Freeze a continuous source, including every already completed RTH
            # bucket. A row count alone cannot prove an EMA/state-machine origin.
            observed={_utc(row['timestamp']) for row in warmup}
            day=origin.astimezone(NY).date()
            while day<=session.session_date:
                prior=await self.calendar.session(day)
                if not prior.closed:
                    stamp=prior.session_open
                    while stamp+timedelta(seconds=seconds)<=min(prior.session_close,session.session_open):
                        if stamp>=origin and stamp not in observed: raise ValueError('FORWARD_WARMUP_HISTORY_GAP')
                        stamp+=timedelta(seconds=seconds)
                day+=timedelta(days=1)
        payload={'workflow':config['definition'],'execution':execution,'instrument':instrument,
            'warmup_bars':warmup,'bars':[],'session':session.payload(),'selected_at':session.session_open.isoformat()}
        fact_id='fp-'+input_digest({'task':task['id'],'date':session.session_date.isoformat(),'payload':payload,'attempt':f.get('attempt',1)})[:54]
        await self.repo.put_fact(fact_id,{'payload':payload,'preparedAt':f['startedAt'],
                                        'engineDigest':kernel.engine_digest()})
        return {'date':session.session_date.isoformat(),'state':'RUNNING','preparedFactId':fact_id,
                'preparedAt':self.clock().isoformat(),'observedBars':0}

    async def listen(self,task_id,symbol,timeframe):
        manager=self.spec._redis_manager
        if manager is None: raise ValueError('FORWARD_FEED_UNAVAILABLE')
        pubsub=PubSubChannel(manager,heartbeat_interval=0.0)
        listener=await pubsub.listen([f'market.bar-{symbol}-{timeframe}'])
        self.listener_ready[task_id]=self.clock()
        try:
            async for payload in listener:
                # Pure snapshots and history downloads are never new feed evidence.
                bar=payload.get('bar') if isinstance(payload,dict) else None
                if not isinstance(bar,dict) or bar.get('is_closed',payload.get('is_closed')) is not True: continue
                task=await self.repo.get(task_id)
                if task.get('forward',{}).get('state') in {'STOPPED','COMPLETED','FAILED'}: return
                if task['state']=='CANCELLED': continue
                for session in task.get('forward',{}).get('sessions',[]):
                    if session['state']!='RUNNING': continue
                    fact=await self.repo.get(session['preparedFactId']); frozen=fact['payload']
                    start=_utc(bar.get('start') or bar.get('timestamp')); step=timedelta(seconds=require_fixed_bar_timeframe_seconds(timeframe))
                    end=_utc(bar['end']) if bar.get('end') else start+step
                    observed=self.clock()
                    if (end-start!=step or not _utc(frozen['selected_at'])<=start<end<=_utc(frozen['session']['sessionClose'])
                            or end>observed or observed-end>timedelta(seconds=max(30,step.total_seconds()))
                            or start<_utc(session['preparedAt']) or start<_utc(task['forward']['startedAt'])): continue
                    row={k:bar[k] for k in ('open','high','low','close','volume')}
                    row.update(timestamp=start.isoformat(),start=start.isoformat(),end=end.isoformat(),
                        symbol=symbol,timeframe=timeframe,is_closed=True)
                    # Validate before accepting durable evidence; availability is
                    # recorded independently, never forged as historical close.
                    kernel._bars([row])
                    await self.repo.append_observation(task_id+':'+str(task['forward'].get('attempt',1)),session['date'],row,observed.isoformat())
        except (ValueError,KeyError) as exc:
            current=await self.repo.get(task_id)
            f=copy.deepcopy(current['forward'])
            f.update(state='FAILED',verdict={'status':'INSUFFICIENT','reason':str(exc)[:300]})
            await self.save(current,'feed-error-'+input_digest({'revision':current['revision'],'reason':str(exc)})[:44],
                'forward_feed_invalid',lambda t:{**t,'forward':f,'state':'FORWARD_FAILED'})
            raise
        finally:
            self.listener_ready.pop(task_id,None)
            await listener.aclose()

    async def forward_tick(self,task):
        f=copy.deepcopy(task['forward']); c=task['candidate']
        if c['engineDigest']!=kernel.engine_digest(): raise ValueError('FROZEN_ENGINE_CHANGED')
        manifest=await self.broker.get_manifest()
        if not manifest.get('adapter_id') or str(manifest.get('adapter_id')).lower()=='sim' or str(manifest.get('environment','')).upper()=='SIMULATED':
            raise ValueError('FORWARD_REQUIRES_NEW_MARKET_FEED')
        binding={k:manifest.get(k) for k in ('adapter_id','environment','account_id','account')}
        if f.get('feedBinding') and f['feedBinding']!=binding: raise ValueError('FORWARD_FEED_BINDING_CHANGED')
        f['feedBinding']=binding
        config=c['handoff']['configurations'][c['handoff']['configurationHash']]
        profile=config['definition']['executionProfile']; symbol=profile['symbol']; timeframe=profile['timeframe']
        listener=self.listeners.get(task['id'])
        if listener is None or listener.done():
            if listener is not None:
                try: listener.result()
                except Exception: LOGGER.exception('Forward feed listener failed')
            self.listeners[task['id']]=asyncio.create_task(self.listen(task['id'],symbol,timeframe))
            return
        if task['id'] not in self.listener_ready: return
        client=self.spec._market_data_client
        if client is None: raise ValueError('MARKET_DATA_UNAVAILABLE')
        # A dedicated market-data owner creates no Orders or Trading deployment.
        if f.get('subscriptionReady') is not True:
            result=await client.start_subscription({'owner_id':'report-forward:'+task['id'],'source':'report-forward',
                'symbol':symbol,'sec_type':'STK','currency':'USD','enable_dom':False,'enable_ticker':False,
                'enable_bars':True,'bar_timeframe':timeframe,'bar_use_rth':True})
            if str(result.status).lower() not in {'ok','started','active','success','created','attached'}:
                raise ValueError('FORWARD_SUBSCRIPTION_NOT_READY')
            f['subscriptionReady']=True
        session=await self.calendar.session(date.fromisoformat(f['nextSessionDate']))
        current=next((s for s in f['sessions'] if s['date']==f['nextSessionDate']),None)
        if current is None:
            # Prepare before open. Starting late creates a visible missed
            # session, rather than replaying historical bars as new observations.
            if self.clock()>=session.session_open:
                f['sessions'].append({'date':f['nextSessionDate'],'state':'MISSED_BEFORE_PREPARATION'})
            else:
                f['sessions'].append(await self.prepare_forward_session(task,session))
            f['state']='FAILED' if f['sessions'][-1]['state']=='MISSED_BEFORE_PREPARATION' else 'RUNNING'
            if f['state']=='FAILED': f['verdict']={'status':'INSUFFICIENT','reason':'MISSED_BEFORE_PREPARATION'}
        else:
            if current['state']=='RUNNING':
                fact=await self.repo.get(current['preparedFactId']); payload=copy.deepcopy(fact['payload'])
                observations=await self.repo.observations(task['id']+':'+str(f.get('attempt',1)),current['date'])
                if observations:
                    payload['bars']=[o['bar'] for o in observations]
                    through=_utc(payload['bars'][-1]['end'])
                    if current.get('observedBars') != len(observations):
                        manifest=await asyncio.to_thread(kernel.prepared_manifest,**payload)
                        try:
                            result=await asyncio.to_thread(kernel.run_forward_prefix,**payload,
                                expected_manifest=manifest,observed_through=through.isoformat())
                        except ValueError as exc:
                            current.update(state='GAP',reason=str(exc))
                        else:
                            fact_id='fr-'+input_digest({'payload':payload,'result':result})[:54]
                            await self.repo.put_fact(fact_id,{'payload':payload,'result':result,
                                'observationsHash':input_digest(observations),'source':'NEW_MARKET_OBSERVATIONS'})
                            current.update(observedBars=len(observations),factId=fact_id,
                                state='COMPLETED' if result['windowComplete'] else 'RUNNING',
                                lastObservedAt=observations[-1]['observedAt'])
                if self.clock()>session.session_close+timedelta(minutes=2) and current['state']=='RUNNING':
                    current.update(state='GAP',reason='CLOSED_SESSION_FEED_INCOMPLETE')
            if current['state'] in {'COMPLETED','MISSED_BEFORE_PREPARATION'}:
                day=session.session_date+timedelta(days=1); following=await self.calendar.session(day)
                while following.closed:
                    day+=timedelta(days=1); following=await self.calendar.session(day)
                f['nextSessionDate']=day.isoformat()
            facts=[]
            for row in f['sessions']:
                fact=await self.repo.get(row['factId']) if row.get('factId') else {}
                facts.append({**row,**{k:fact[k] for k in ('payload','result') if k in fact}})
            f['verdict']=forward_verdict(facts,f['protocol'])
            if f['verdict']['status']=='PASSED': f['state']='COMPLETED'
            elif f['verdict']['status']=='FAILED': f['state']='FAILED'
            elif any(s['state'] in {'GAP','ERROR','MISSED_BEFORE_PREPARATION'} for s in f['sessions']): f['state']='FAILED'
        if f!=task['forward']:
            return await self.save(task,'forward-'+input_digest(f)[:48],'forward_progress',
                lambda t:{**t,'forward':f,'state':'FORWARD_'+f['state']})

    async def import_candidate(self,task):
        from .schemas import StrategySpecCreateFromSpecRequest, StrategySpecImportRequest
        from ati_shared_sdk.common.schemas import StrategySpecDocument
        c=task['candidate']; h=c['handoff']; package=await self.svc.spec_repo.get_package(task['packageId'])
        label='opt-'+c['candidateHash'][:20]
        existing=await self.svc.spec_repo.get_version_by_label(task['packageId'],label)
        spec=h['configurations'][h['configurationHash']]['normalizedSpec']
        if existing:
            stored=await self.svc.spec_repo.get_version_bundle_payload(existing['id'])
            if semantic_spec(stored['normalizedSpec'])!=semantic_spec(spec): raise ValueError('CANDIDATE_IMPORT_CONFLICT')
            return existing['id']
        request=StrategySpecCreateFromSpecRequest(packageKey=package['package_key'],versionLabel=label,
            name=package['name'],normalizedSpec=StrategySpecDocument.model_validate(spec),overwriteExisting=True,
            releaseNotes='Optimization '+task['id']+'; frozen native qualification '+h['qualificationId'])
        bundle=self.spec._build_bundle_from_spec(request)
        imported=await self.spec.import_bundle(StrategySpecImportRequest(bundle=bundle,source='inline_json',overwriteExisting=True))
        if not imported.accepted: raise ValueError('CANDIDATE_LOCAL_IMPORT_REJECTED')
        return (await self.svc.spec_repo.get_version_by_label(task['packageId'],label))['id']

    async def apply(self,task,key):
        from .schemas import StrategySpecDeploymentUpdateRequest
        p=task['applyPreview']; c=task['candidate']; identity=c['deploymentId']
        lock=self.spec._deployment_run_locks.setdefault(identity,asyncio.Lock())
        async with lock:
            d=await self.svc.spec_repo.get_deployment(identity)
            # A retry after DB commit reconciles the exact target and applied
            # revision, then restores runtime registration before acknowledgement.
            target=p['targetVersionId']
            if not target and d['deployment_version']==p['deploymentVersion']+1 and task.get('applicationCommit'):
                target=task['applicationCommit']['versionId']
            expected=p['deploymentVersion']
            commit=task.get('applicationCommit')
            commit=commit if commit and commit['commandHash']==key else None
            target_override=copy.deepcopy(p['runtimeOverride'])
            if commit: target_override['_reportOptimization']['cutoverNotBefore']=commit['startedAt']
            already=(d['deployment_version']==expected+1 and d['version_id']==target
                     and d.get('runtime_override',{})==target_override)
            if not already and (d['deployment_version']!=expected or d['version_id']!=p['currentVersionId']
                                or input_digest(d.get('runtime_override',{}))!=p['currentOverrideHash']):
                raise ValueError('APPLICATION_DEPLOYMENT_CHANGED')
            if not already and not await self.svc.spec_repo.deployment_is_flat_for_version_switch(identity):
                # Bounded sample counts are for display. The storage fence checks
                # the complete journal, including unresolved intents and fills.
                groups=await self.svc.spec_repo.list_position_groups(deployment_id=identity,limit=1000)
                orders=await self.svc.spec_repo.list_orders_for_spec(deployment_id=identity,limit=5000)
                terminal={'filled','cancelled','canceled','apicancelled','rejected','inactive','expired'}
                pending=[o for o in orders if str(o.get('status','')).replace(' ','').lower() not in terminal]
                open_groups=[g for g in groups if abs(float(g.get('net_quantity') or 0))>1e-9]
                waiting={'pendingOrderCount':len(pending),'openPositionCount':len(open_groups),
                         'countsTruncated':len(groups)>=1000 or len(orders)>=5000,
                         'unsettledExecution':True,'policy':p['policy']}
                if task.get('applicationWaiting')!=waiting:
                    return await self.save(task,'apply-wait-'+input_digest(waiting)[:45],
                        'application_waiting_flat',lambda t:{**t,'applicationWaiting':waiting})
                return
            if not already:
                if target is None:
                    target=await self.import_candidate(task)
                actual = await preview_content(self.svc, d, target, target_override)
                if actual != p['content']:
                    raise ValueError('APPLICATION_CONTENT_CHANGED')
            if commit is None:
                return await self.save(task,'application-commit-'+key[:40],'application_commit_prepared',
                    lambda t:{**t,'applicationCommit':{'commandHash':key,'startedAt':now(),'versionId':target}})
            if not already and task.get('application'):
                # Freeze the previous cohort at the final flat boundary while
                # the deployment run lock still excludes a new entry. Preserve
                # it before the DB cutover, including restart recovery.
                previous=await self.effect(task,end=self.clock())
                prior={'application':previous['application'],'effect':previous.get('effect'),
                       'reviews':previous.get('reviews',task.get('reviews',[]))}
                task=await self.save(task,'prior-effect-'+input_digest({'command':key,'evidence':prior})[:45],
                    'previous_application_effect_frozen',lambda t:{**t,'applicationCommit':{**t['applicationCommit'],'previous':prior}})
                commit=task['applicationCommit']
            if not already:
                try:
                    await self.spec.update_deployment(identity,StrategySpecDeploymentUpdateRequest(
                        versionId=target,runtimeOverride=target_override,expectedDeploymentVersion=expected),
                        _run_lock_held=True)
                except ValueError as error:
                    if str(error) != 'strategy_deployment_version_has_unsettled_execution':
                        raise
                    # A fact committed during cutover will be read on the next turn.
                    return
                d=await self.svc.spec_repo.get_deployment(identity)
            elif str(d['status']).lower()=='running':
                bundle=await self.spec._get_version_bundle_or_raise(target)
                await self.spec._register_risk_spec_runtime(deployment=d,bundle=bundle)
            if (d['deployment_version'] != expected+1 or d['version_id'] != target
                    or d.get('runtime_override',{}) != target_override):
                raise ValueError('APPLICATION_ACK_MISMATCH')
            application={'id':p['applicationId'],'deploymentId':identity,'versionId':target,
                'deploymentVersion':expected+1,'configurationHash':c['candidateHash'] if not p['rollback'] else 'rollback:'+str(target),
                'rollback':p['rollback'],'savedAt':commit['startedAt'], 'runtimeOverride':target_override, 'runtimeStatus':d['status'],
                'runtimeAcknowledgedAt':now(),'activationAt':None,'status':'WAITING_FIRST_NEW_EPISODE',
                'authorization':task['loopIntent']['envelope']['authorization'],'previousVersionId':p['currentVersionId']}
            prior=commit.get('previous')
            history=[*task.get('applicationHistory',[]),*([prior] if prior else [])]
            applications=[x for x in task.get('applications',[]) if not prior or x['id']!=prior['application']['id']]
            if prior: applications.append(prior['application'])
            return await self.finish(task,key,{'application':application,'effect':None,
                'applications':[*applications,application],'applicationHistory':history,
                'reviews':prior['reviews'] if prior else task.get('reviews',[]), 'applicationWaiting':None,
                'state':'APPLIED_WAITING_ACTIVATION'})

    async def effect(self,task,*,end=None):
        a=copy.deepcopy(task.get('application'))
        if not a: raise ValueError('CONFIGURATION_APPLICATION_REQUIRED')
        ledger=await load_performance_ledger(self.spec._orders_client,matched_reporting=True)
        begin=_utc(a['savedAt']); stop=end or self.clock()
        current=await self.svc.spec_repo.get_deployment(a['deploymentId'])
        if not current or (current['deployment_version']!=a['deploymentVersion'] or current['version_id']!=a['versionId']
                        or current.get('runtime_override',{})!=a['runtimeOverride']):
            # Without an immutable exact cutover receipt, publishing a mixed
            # cohort would be misleading. Preserve the last certified snapshot.
            return {'application':{**a,'status':'CONFIGURATION_DRIFT'},
                    'effect':task.get('effect'), 'state':'EFFECT_CONFIGURATION_CHANGED'}
        owner='spec-deployment:'+str(a['deploymentId'])
        snapshot=encode(ledger.snapshot(start=begin,end=stop,owners={owner},package_id=task['packageId'],version_id=a['versionId']))
        # Entry timestamps from canonical immutable fills, never the DB save time.
        entries=[e for e in ledger.events if e.get('deploymentId')==a['deploymentId'] and e.get('versionId')==a['versionId']
                 and e.get('at') and begin<=e['at']<stop and e.get('entryId') is None and e.get('openOnly')]
        if a['activationAt'] is None and entries:
            a['activationAt']=min(e['at'] for e in entries).isoformat(); a['status']='ACTIVE'
            due=calendar_months(_utc(a['activationAt']),task['plan']['reviewMonths'])
            session=await self.calendar.session(due.date())
            while session.closed or session.session_open<due:
                session=await self.calendar.session(session.session_date+timedelta(days=1))
            a['reviewDueAt']=session.session_open.isoformat()
        observed=(task.get('effect') or {}).get('scope',{}).get('toExclusive')
        if not end and (task.get('effect') or {}).get('snapshot',{}).get('ledgerRevision')==snapshot.get('ledgerRevision') and observed:
            stop=_utc(observed)
            snapshot=copy.deepcopy(task['effect']['snapshot'])
        effect={'scope':{'from':a['activationAt'],'toExclusive':stop.isoformat(),'versionId':a['versionId'],
                         'deploymentId':a['deploymentId'],'applicationId':a['id']},'snapshot':snapshot,
                'evidenceHash':input_digest(snapshot),'strategyTwr':None}
        updates={'application':a,'effect':effect,'applications':[{**row,**a} if row['id']==a['id'] else row for row in task.get('applications',[])]}
        if a.get('activationAt') and task['state']=='APPLIED_WAITING_ACTIVATION': updates['state']='EFFECT_TRACKING'
        if a.get('reviewDueAt') and self.clock()>=_utc(a['reviewDueAt']) and not any(r['applicationId']==a['id'] for r in task.get('reviews',[])):
            due=_utc(a['reviewDueAt'])
            frozen=encode(ledger.snapshot(start=_utc(a['activationAt']),end=due,owners={owner},package_id=task['packageId'],version_id=a['versionId']))
            review={'id':'review-'+input_digest({'application':a['id'],'due':a['reviewDueAt']})[:40],
                'applicationId':a['id'],'from':a['activationAt'],'toExclusive':a['reviewDueAt'],
                'evidence':frozen,'evidenceHash':input_digest(frozen),'state':'REVIEW_READY','createdAt':now()}
            # ReviewRun is a new assessment with its own CAS, evidence and
            # optional future Study; prior research/confirmation is immutable.
            review_task_id='rr-'+input_digest({'sourceTask':task['id'],'review':review['id']})[:50]
            d=await self.svc.spec_repo.get_deployment(a['deploymentId'])
            version_bundle=await self.svc.spec_repo.get_version_bundle_payload(a['versionId'])
            artifact={'versionId':a['versionId'],'bundleHash':input_digest(version_bundle),
                      'specHash':(version_bundle or {}).get('normalizedSpec',{}).get('specHash')}
            evidence={**copy.deepcopy(task['evidence']), 'ledger':frozen,'versionArtifacts':[artifact],
                'specHash':artifact['specHash'],
                'scope':{'grain':'effect','anchorDate':_utc(a['activationAt']).astimezone(NY).date().isoformat(),
                         'from':a['activationAt'],'toExclusive':a['reviewDueAt']},
                'configurations':[{'deploymentId':a['deploymentId'],'versionId':a['versionId'],
                    'deploymentVersion':a['deploymentVersion'],'runtimeOverride':a['runtimeOverride'],
                    'status':a['runtimeStatus']}], 'latestVersionId':a['versionId'],
                'parentEvidenceHash':task['evidenceHash'],'applicationId':a['id']}
            await self.repo.create_review_task(review_task_id,{'state':'ASSESSMENT_READY','name':task['name'],
                'packageId':task['packageId'],'evidence':evidence,'evidenceHash':input_digest(evidence),
                'createdAt':now(),'sourceReviewId':review['id'],'parentTaskId':task['id'],
                'allowedActions':['commit_plan','decision','cancel']})
            child=await self.repo.get(review_task_id)
            review.update(evidence=child['evidence']['ledger'], evidenceHash=input_digest(child['evidence']['ledger']))
            review['reviewTaskId']=review_task_id
            updates.update(reviews=[*task.get('reviews',[]),review],state='REVIEW_DUE')
        return updates

    async def review(self,task,key):
        updates=await self.effect(task)
        if not updates.get('reviews') and not task.get('reviews'):
            raise ValueError('REVIEW_NOT_DUE')
        return await self.finish(task,key,updates)
