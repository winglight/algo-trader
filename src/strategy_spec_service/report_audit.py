"""Owner-scoped handoff to the original Audit controller. No Study writes."""
from urllib.parse import quote

from pydantic import Field

from .combination_jobs import input_digest
from .report_optimization import Mutation, now


class LinkAudit(Mutation):
    deploymentId: int = Field(gt=0)
    projectId: str | None = Field(None, pattern=r'^[A-Za-z0-9_-]{1,191}$')


class AuditCandidate(Mutation):
    branchId: str | None = Field(None, pattern=r'^[A-Za-z0-9_-]{1,191}$')
    candidateId: str = Field(pattern=r'^[A-Za-z0-9_-]{1,191}$')


async def deployment_contract(svc, task, deployment_id):
    contract = await svc.loop.strategy_contract(deployment_id)
    if contract['packageId'] != task['packageId'] or not any(
            all(contract[k] == d[k] for k in ('deploymentId','deploymentVersion','versionId'))
            and contract['runtimeOverride'] == d.get('runtimeOverride', {})
            for d in task['evidence']['configurations']):
        raise ValueError('ASSESSMENT_DEPLOYMENT_CHANGED')
    return contract


async def link(svc, task, client, payload):
    contract = await deployment_contract(svc, task, payload.deploymentId)
    project = payload.projectId
    if project:
        detail = await client.audit('projects/'+project)
        if detail.get('readOnly') or detail['projectId'] != project:
            raise ValueError('AUDIT_OWNER_REQUIRED')
        branch = detail['activeBranchId']
        title, branch_title = detail['title'], None
        campaign = None
    else:
        key = 'report-' + task['id']
        title = (task['name'] + ' · ' + task['evidence']['scope']['from'][:10])[:255]
        plan = task['plan']
        campaign = (await client.audit('audit-campaigns', {
            'idempotencyKey':key, 'title':title, 'objective':plan['objective'], 'goals':plan}))['campaign']
        created = await client.audit('projects', dict(
            campaignId=campaign['campaignId'], expectedCampaignVersion=campaign['version'],
            clientTaskId=key, title=title, hypothesis=plan['objective'],
            brief='\n'.join([plan['objective'], plan['stopCondition'],task['id'],task['planHash'],
                             contract['contractHash']]), sourceLabel='ATI Trading System'))
        branch_title = created['rootBranch'].get('title')
        project, branch = created['project']['projectId'], created['rootBranch']['branchId']
    if not branch:
        raise ValueError('AUDIT_BRANCH_REQUIRED')
    return dict(projectId=project, branchId=branch, title=title, branchTitle=branch_title, campaignId=campaign and campaign['campaignId'],
                contractHash=contract['contractHash'], deploymentId=payload.deploymentId,
                createdHere=payload.projectId is None)


async def _branch_state(client, branch_id):
    branch = 'branches/'+quote(branch_id,safe='')
    latest = (await client.audit(branch+'/plans/latest')).get('plan')
    runs = (await client.audit(branch+'/runs'))['items']
    current = next((r for r in sorted(runs,key=lambda x:x['createdAt'],reverse=True)
                    if latest and r['planRevisionId']==latest['planRevisionId']), None)
    progress = {}
    if current:
        detail = await client.audit('runs/'+quote(current['runId'], safe='')+'/task')
        progress = {k:detail.get(k) for k in ('stageKey','status','allowedActions')}
        if detail.get('stageRunId') and detail.get('status') in ('WAITING_REVIEW','FAILED','COMPLETED','BRANCHED','STOPPED','TERMINATED','DECIDED'):
            result = await client.audit('stages/'+quote(detail['stageRunId'],safe='')+'/result')
            progress['gate'] = (result.get('gate') or {}).get('result')
            progress['reason'] = (result.get('dataDiagnostics') or {}).get('error')
    return {'plan':{k:latest[k] for k in ('planRevisionId','status','contentHash')} if latest else None,
            'run':current, 'progress':progress}


async def status(client, audit):
    project = await client.audit('projects/'+quote(audit['projectId'],safe=''))
    if project['projectId'] != audit['projectId'] or project.get('readOnly'):
        raise ValueError('AUDIT_OWNER_REQUIRED')
    root = await _branch_state(client, audit['branchId'])
    replay = None
    branches = []
    if project.get('activeBranchId') != audit['branchId']:
        tree = await client.audit('projects/'+quote(audit['projectId'],safe='')+'/branches')
        branches = [{k:b[k] for k in ('branchId','title','status')} for b in tree['items']
                    if audit['branchId'] in b.get('lineagePath',[]) and b['branchId']!=audit['branchId']]
        active = next((b for b in branches if b['branchId']==project.get('activeBranchId')), None)
        if active:
            state = await _branch_state(client, active['branchId'])
            # A diagnostic sub-window can explain an error, but can never
            # substitute for the original trial or supply its candidate.
            expected = root['plan'] or {}
            actual = state['plan'] or {}
            same = bool(expected.get('contentHash') and expected.get('status') == actual.get('status') == 'FROZEN'
                        and expected['contentHash'] == actual.get('contentHash'))
            replay = {**active, **state, 'samePlan':same}
    return {'title':project['title'], 'status':project['status'], 'branches':branches,
            'activeReplay':replay, **root}


async def candidate_scopes(client, audit):
    info = await status(client, audit)
    scopes = {audit['branchId']: audit}
    replay = info.get('activeReplay')
    if replay and replay['samePlan'] and replay['run']:
        scopes[replay['branchId']] = {**audit, 'branchId':replay['branchId'],
            'branchTitle':replay['title'], 'runId':replay['run']['runId'],
            'replayPlanHash':replay['plan']['contentHash']}
    return scopes


async def audit_candidates(client, audit):
    scopes = await candidate_scopes(client, audit)
    data = await client.audit('projects/'+quote(audit['projectId'], safe='')+'/candidates')
    result, stages = [], {}
    for item in data['items']:
        branch = item['branchId']
        if branch not in scopes or item.get('registrationKind') != 'STAGE':
            continue
        scope = scopes[branch]
        # A retry receives an opaque stage ID. Only the owner's stage list
        # establishes membership in this particular frozen replay.
        if branch != audit['branchId']:
            run = scope['runId']
            if run not in stages:
                rows = await client.audit('runs/'+quote(run, safe='')+'/stages')
                stages[run] = {row['stageRunId'] for row in rows['items']
                               if row.get('runId') == run and row.get('stageRunId')}
            if item.get('sourceStageRunId') not in stages[run]:
                continue
        result.append({**{k:item[k] for k in ('candidateId','label','status','branchId')},
                       'branchTitle':scope.get('branchTitle')})
    return {'items':result}


async def run_command(svc, identity, name, p, headers):
    task = await svc.repo.get(identity)
    key = 'audit-'+p.requestId[:52]
    if any(t.get('requestId') == key for t in task.get('timeline',[])):
        if not any(t.get('requestId') == key and t.get('hash')==input_digest([name,p.model_dump()])
                   for t in task['timeline']):
            raise ValueError('IDEMPOTENCY_KEY_CONFLICT')
        return task
    if (task['kind']!='TASK' or not task.get('plan') or task.get('route')=='local'
            or task.get('studyId') or task.get('candidate') or task.get('pendingNative')
            or task['state'] in {'KEEP','REJECT','CANCELLED'}):
        raise ValueError('AUDIT_HANDOFF_NOT_ALLOWED')
    if name == 'link_audit' and task.get('audit'):
        raise ValueError('AUDIT_BINDING_IMMUTABLE')
    if name != 'link_audit' and not task.get('audit'):
        raise ValueError('AUDIT_REQUIRED')
    envelope = {'command':name, **p.model_dump(mode='json')}
    digest = input_digest(envelope)
    await svc.repo.command(identity,request_id=p.requestId,expected_revision=p.expectedRevision,
        payload=envelope,transform=lambda t:svc.loop.reserve(t,name,envelope,digest))
    # A replayed reservation receipt may predate a failure or an explicit abort.
    task = await svc.repo.get(identity)
    if (task.get('loopIntent') or {}).get('hash') != digest:
        raise ValueError('OPTIMIZATION_OPERATION_CHANGED')
    try:
        client = svc.studio_factory(svc.spec,headers)
        if name == 'link_audit':
            updates = {'audit':await link(svc,task,client,p), 'state':'AUDIT_BOUND'}
        elif name == 'adopt_audit':
            updates = await adopt(svc,task,client,p.candidateId,p.branchId)
        else:
            audit = task['audit']
            path = 'branches/'+quote(audit['branchId'],safe='')
            if name == 'save_audit_draft':
                contract = await deployment_contract(svc,task,audit['deploymentId'])
                if not audit['createdHere'] or contract['contractHash'] != audit['contractHash']:
                    raise ValueError('AUDIT_BASELINE_CHANGED')
                cfg = await client.audit(path+'/setup/R02/configuration')
                if cfg.get('acceptedPlan'):
                    raise ValueError('AUDIT_PLAN_EXISTS_REFRESH')
                saved = await client.audit(path+'/setup/R02/strategy', {
                    'expectedConfigurationHash':cfg['configurationHash'], 'workflow':contract['workflow']},method='PUT')
                updates = {'audit':{**audit,'draftId':saved['plan']['planRevisionId']},'state':'AUDIT_DRAFT'}
            elif name == 'start_audit':
                info = await status(client,audit)
                if not info['plan'] or info['plan']['status']!='FROZEN' or info['run']:
                    raise ValueError('AUDIT_FROZEN_PLAN_REQUIRED')
                if info['plan']['planRevisionId'] != p.planRevisionId:
                    raise ValueError('AUDIT_PLAN_CHANGED')
                created = await client.audit(path+'/runs',{'planRevisionId':p.planRevisionId})
                updates = {'audit':{**audit,'runId':created['run']['runId']},'state':'AUDIT_STARTED'}
    except (KeyError, ValueError) as exc:
        await svc.loop.finish(task,digest,{'lastRejectedOperation':{'name':name,'code':str(exc)[:180],'at':now()}})
        raise
    def finish(current):
        if (current.get('loopIntent') or {}).get('hash') != digest:
            raise ValueError('OPTIMIZATION_OPERATION_CHANGED')
        return {**current,**updates,'loopIntent':None,'operationError':None,
            'timeline':[*current.get('timeline',[]),{'event':name,'at':now(),'requestId':key,
                'hash':input_digest([name,p.model_dump()])}]}
    return await svc.repo.command(identity,request_id='done-'+digest[:48],expected_revision=task['revision'],
        payload=envelope,transform=finish)


class StartAudit(Mutation):
    planRevisionId: str = Field(min_length=1,max_length=191)


AUDIT_MODELS = dict(link_audit=LinkAudit, save_audit_draft=Mutation, start_audit=StartAudit,
                    adopt_audit=AuditCandidate)


async def adopt(svc, task, client, candidate_id, branch_id=None):
    from ati_shared_sdk.common.historical_runtime import prepared as kernel
    from ati_shared_sdk.common.execution_templates import resolve_fee_profile
    from ati_shared_sdk.common.session_risk import no_overnight_rule_params
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk
    from .report_optimization_loop import frozen_execution

    audit = task['audit']
    if branch_id and branch_id != audit['branchId']:
        audit = (await candidate_scopes(client, audit)).get(branch_id)
        if not audit:
            raise ValueError('AUDIT_APPROVAL_MISMATCH')
    contract = await deployment_contract(svc,task,audit['deploymentId'])
    if contract['contractHash'] != audit['contractHash']:
        raise ValueError('AUDIT_BASELINE_CHANGED')
    path = 'projects/{}/branches/{}/optimization-handoff?candidateId={}'.format(
        quote(audit['projectId'],safe=''), quote(audit['branchId'],safe=''), candidate_id)
    result = await client.audit(path)
    proof = result['approval']
    if (result['projectId']!=audit['projectId'] or result['branchId']!=audit['branchId']
            or result['candidateId']!=candidate_id or proof['runId']!=result['contract']['runId']
            or not all(proof.get(k) for k in ('reportArtifactHash','gateDecisionId','runDecisionId','planContentHash'))
            or (audit.get('replayPlanHash') and audit['replayPlanHash']!=proof.get('planContentHash'))
            or (audit.get('runId') and audit['runId']!=proof['runId'])):
        raise ValueError('AUDIT_APPROVAL_MISMATCH')
    fields, policy = result['contract']['fields'], result['policy']
    qty = fields['defaultQuantity']
    if fields.get('session')!='RTH' or type(qty) not in (int,float) or qty <= 0 or int(qty)!=qty:
        raise ValueError('AUDIT_FIXED_RTH_QUANTITY_REQUIRED')
    profile = resolve_fee_profile(fields['feeScheduleRef'])
    workflow = result['definition']
    flat = no_overnight_rule_params(compile_strategy_v3_risk(workflow['runtimeSpecs']['riskSpec']))
    if flat is None:
        raise ValueError('FORWARD_REQUIRES_USD_RTH_INTRADAY_FLAT')
    if policy.get('commissionModel','IBKR_DEFAULT')!='IBKR_DEFAULT':
        raise ValueError('AUDIT_FEE_PROFILE_UNSUPPORTED')
    economics=dict(currency=policy['currency'],initialCash=policy['initialCash'],quantity=qty,
        fees={'feeProfileId':profile.fee_profile_id,'snapshot':profile.model_dump(mode='json',by_alias=True,exclude_none=True)},
        feeScheduleRef=fields['feeScheduleRef'], slippage=policy.get('slippageModel',{}),
        sessionPolicy={'marketSession':'RTH'},intradayFlatPolicy={**flat,'enabled':True},
        riskLimits=policy.get('hardLimits') or {}, executionOptions={k:policy[k] for k in
        ('fillModel','flattenAtEnd','allowPyramiding','maxHoldingBars','commissionPerContract') if k in policy})
    config = dict(definition=workflow, normalizedSpec=result['normalizedSpec'], economics=economics)
    original = dict(definition=contract['workflow'], economics=economics)
    execution = frozen_execution(config)
    if frozen_execution(original)!=execution:
        raise ValueError('BASELINE_CANDIDATE_ECONOMICS_DIFFER')
    d = await svc.spec_repo.get_deployment(audit['deploymentId'])
    if d['deployment_version']!=contract['deploymentVersion']:
        raise ValueError('ASSESSMENT_DEPLOYMENT_CHANGED')
    baseline, target = input_digest(original), input_digest(config)
    h = dict(configurationHash=target,baselineHash=baseline,configurations={baseline:original,target:config},
             qualificationId=proof['gateDecisionId'],approval=proof,candidateId=candidate_id,
             projectId=audit['projectId'],branchId=audit['branchId'],artifactHash=result['artifactHash'])
    c = dict(deploymentId=audit['deploymentId'],deploymentVersion=d['deployment_version'],
        oldVersionId=d['version_id'],oldRuntimeOverride=d.get('runtime_override',{}),
        packageId=task['packageId'],runtimeProfileKey=d['runtime_profile_key'],symbolOverride=d.get('symbol_override'),
        handoff=h,execution=execution,engineDigest=kernel.engine_digest())
    c['candidateHash'] = input_digest(c)
    return {'candidate':c,'state':'CANDIDATE_FROZEN'}
