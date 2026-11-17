"""Explicit, recoverable activation of one owned Copilot conditional plan."""
import hashlib
import json
import time
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.copilot.authorization import ProductAuthority
from ati_shared_sdk.common.copilot.compiler import compile_workflow
from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.copilot.contracts import CopilotError
from ati_shared_sdk.common.copilot.trade_plans import PlanProposal, resolve_plans, plan_workflow, confirmed_execution_plan
from .copilot_adoption import AdoptCandidate, NativeCandidateAdopter
from .schemas import StrategySpecDeploymentCreateRequest

router = APIRouter(tags=['copilot-plans'])
SCHEMA = '''CREATE TABLE IF NOT EXISTS strategy_copilot_plan_executions (
 operation_id CHAR(64) PRIMARY KEY, owner CHAR(64) NOT NULL, turn_id VARCHAR(64) NOT NULL,
 plan_id VARCHAR(32) NOT NULL, request_hash CHAR(64) NOT NULL, request_json LONGTEXT NOT NULL, armed_at DOUBLE NOT NULL,
 expires_at DOUBLE NOT NULL, deployment_id BIGINT NULL, state VARCHAR(32) NOT NULL,
 receipt_json LONGTEXT NULL, created_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_plan_once (owner,turn_id,plan_id))'''


class ExecutePlan(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, allow_inf_nan=False)
    turn_id: str = Field(alias='turnId', pattern=r'^[0-9a-f]{32}$')
    plan_id: str = Field(alias='planId', pattern=r'^[A-Za-z][A-Za-z0-9_]{0,31}$')
    quantity: float = Field(gt=0)
    target_index: int = Field(alias='targetIndex', ge=0, le=3)
    expires_at: float = Field(alias='expiresAt', gt=0)
    stop_loss_price: float | None = Field(default=None, alias='stopLossPrice', gt=0)
    take_profit_prices: list[float] | None = Field(default=None, alias='takeProfitPrices', min_length=1, max_length=2)
    first_take_profit_quantity: float | None = Field(default=None, alias='firstTakeProfitQuantity', gt=0)
    execution_mode: Literal['conditional', 'direct'] = Field(default='conditional', alias='executionMode')


async def authority(request, user, *, write):
    if 'admin' not in user.roles:
        raise HTTPException(403, detail={'code':'COPILOT_PLAN_ADMIN_REQUIRED'})
    access = getattr(request.app.state, 'copilot_plan_authority', None) or ProductAuthority()
    try:
        return await access.authorize(user.username, write=write)
    except CopilotError as error:
        raise HTTPException(error.status, detail={'code':error.code}) from None


async def owned_plan(repository, owner, turn_id, plan_id):
    row = await repository.fetch_one('''SELECT t.id,t.session_id,t.input_json,t.result_json,c.payload_json
        FROM copilot_turns t JOIN copilot_sessions s ON s.id=t.session_id
        JOIN copilot_context_snapshots c ON c.id=t.id
        WHERE t.id=? AND s.owner=? AND t.feature IN ('chat','plan.prepare') AND t.state='completed' ''', (turn_id,owner))
    if row is None:
        raise HTTPException(404,detail={'code':'COPILOT_PLAN_NOT_FOUND'})
    result, context = json.loads(row['result_json']), json.loads(row['payload_json'])
    if result.get('contextHash') != context.get('contextHash'):
        raise HTTPException(409,detail={'code':'COPILOT_CONTEXT_CHANGED'})
    raw = next((plan for plan in result.get('tradePlans',[]) if plan.get('id')==plan_id),None)
    if raw is None:
        raise HTTPException(409,detail={'code':'COPILOT_STRUCTURED_PLAN_REQUIRED'})
    try:
        plan = resolve_plans([{key:raw[key] for key in PlanProposal.model_fields}], result['facts'],context)[0]
    except (CopilotError,KeyError):
        raise HTTPException(409,detail={'code':'COPILOT_PLAN_REVALIDATION_FAILED'}) from None
    question = result.get('originQuestion') or json.loads(row['input_json']).get('text','')
    provenance = dict(sessionId=row['session_id'],turnId=turn_id,planId=plan_id,
        contextId=result.get('contextId'),contextHash=result['contextHash'],
        question=question[:20000],answer=str(result.get('answer',''))[:24000],
        answerTruncated=len(str(result.get('answer','')))>24000,sourceTurnId=result.get('preparedFrom',turn_id))
    return plan, provenance


def operation_id(owner, turn_id, plan_id):
    return hashlib.sha256(canonical([owner,turn_id,plan_id]).encode()).hexdigest()


async def execute_plan(service, payload, identity, username):
    repository = service.repository
    plan, provenance = await owned_plan(repository,identity['owner'],payload.turn_id,payload.plan_id)
    if any(value is not None for value in (payload.stop_loss_price,payload.take_profit_prices,payload.first_take_profit_quantity)):
        try:
            plan = confirmed_execution_plan(plan,stop=payload.stop_loss_price,targets=payload.take_profit_prices,
                first_quantity=payload.first_take_profit_quantity,quantity=payload.quantity)
        except ValueError as error:
            raise HTTPException(422,detail={'code':str(error)}) from None
        provenance = {**provenance,'executionOverrides':{'stopLossPrice':plan['stopLossPrice'],
            'takeProfitPrices':plan['takeProfitPrices'],'firstTakeProfitQuantity':payload.first_take_profit_quantity,'source':'user_confirmed'}}
    if payload.target_index >= len(plan['takeProfitPrices']):
        raise HTTPException(422,detail={'code':'COPILOT_PLAN_TARGET_INVALID'})
    operation = operation_id(identity['owner'],payload.turn_id,payload.plan_id)
    request_values = payload.model_dump()
    for key in ('stop_loss_price','take_profit_prices','first_take_profit_quantity'):
        if request_values[key] is None:
            request_values.pop(key)
    if payload.execution_mode == 'conditional':
        request_values.pop('execution_mode')  # Preserve legacy request hashes.
    request_hash = hashlib.sha256(canonical(request_values).encode()).hexdigest()
    await repository.execute(SCHEMA)
    async with repository.session_factory() as session:
        rows = await repository._consume(await session.execute('SELECT GET_LOCK(?,0) AS acquired',('copilot_plan_'+operation[:48],)),many=False)
        if not rows or rows[0]['acquired'] != 1:
            raise HTTPException(409,detail={'code':'COPILOT_PLAN_IN_PROGRESS'})
        try:
            prior = await repository.fetch_one('SELECT * FROM strategy_copilot_plan_executions WHERE operation_id=?',(operation,))
            if prior and prior['request_hash'] != request_hash:
                raise HTTPException(409,detail={'code':'COPILOT_PLAN_ALREADY_ARMED'})
            if prior and prior['state']=='started':
                return json.loads(prior['receipt_json'])
            if prior is None:
                now = time.time()
                if payload.expires_at <= now:
                    raise HTTPException(422,detail={'code':'COPILOT_PLAN_EXPIRED'})
                await repository.execute('''INSERT INTO strategy_copilot_plan_executions
                    (operation_id,owner,turn_id,plan_id,request_hash,request_json,armed_at,expires_at,state,created_at)
                    VALUES (?,?,?,?,?,?,?,?,'pending',?)''',
                    (operation,identity['owner'],payload.turn_id,payload.plan_id,request_hash,canonical(payload.model_dump(by_alias=True)),now,payload.expires_at,now))
                prior = dict(armed_at=now,expires_at=payload.expires_at,deployment_id=None)
            workflow = plan_workflow(plan,identity=operation[:24],armed_at=prior['armed_at'],
                expires_at=prior['expires_at'],target_index=payload.target_index,
                direct=payload.execution_mode=='direct')
            compiled = compile_workflow(workflow)
            if not compiled['adoptionEligible']:
                raise HTTPException(422,detail={'code':'COPILOT_PLAN_NOT_EXECUTABLE'})
            version_hash = hashlib.sha256(canonical([compiled['normalizedSpec'],provenance]).encode()).hexdigest()
            adopted = await NativeCandidateAdopter(service).adopt(AdoptCandidate(
                requestId='plan:'+operation,candidateId=operation[:32],version=1,
                versionHash=version_hash,normalizedSpec=compiled['normalizedSpec'],productBinding=identity['binding']),username)
            # A stable native package/version recovers a crash after deployment
            # creation but before its receipt was saved. Never create another.
            existing = await repository.fetch_one('SELECT id FROM strategy_deployments WHERE package_id=? AND version_id=? ORDER BY id LIMIT 1',
                (adopted['packageId'],adopted['versionId']))
            if existing:
                deployment_id = existing['id']
            else:
                if prior['expires_at'] <= time.time():
                    raise HTTPException(409,detail={'code':'COPILOT_PLAN_EXPIRED'})
                deployment = await service.create_deployment(StrategySpecDeploymentCreateRequest(
                    packageId=adopted['packageId'],versionId=adopted['versionId'],symbolOverride=plan['symbol'],
                    runtimeOverride=dict(quantity=payload.quantity,_copilotPlan=provenance)))
                deployment_id = deployment.deployment_id
            await repository.execute('UPDATE strategy_copilot_plan_executions SET deployment_id=? WHERE operation_id=?',(deployment_id,operation))
            current = await repository.get_deployment(deployment_id)
            prepared = None
            execution_spec = compiled['normalizedSpec']
            if payload.execution_mode == 'direct':
                from .copilot_direct import prepare, submit
                bundle = await service._get_version_bundle_or_raise(adopted['versionId'])
                execution_spec = service._effective_spec_for_deployment(bundle, current)
                prepared = json.loads(prior.get('receipt_json') or 'null')
                if prepared is None:
                    prepared = await prepare(service, plan, payload, current, execution_spec, operation, provenance)
                    # Freeze the exact native intent before any order can be sent.
                    await repository.execute('UPDATE strategy_copilot_plan_executions SET receipt_json=? WHERE operation_id=?',
                        (canonical(prepared), operation))
            if current['status'] == 'draft':
                if prior['expires_at'] <= time.time():
                    raise HTTPException(409,detail={'code':'COPILOT_PLAN_EXPIRED','deploymentId':deployment_id})
                await service.start_deployment(deployment_id)
            elif current['status'] != 'running':
                # A stopped/completed plan must never be restarted by recovery.
                raise HTTPException(409,detail={'code':'COPILOT_PLAN_STOPPED','deploymentId':deployment_id})
            receipt = dict(operationId=operation,turnId=payload.turn_id,planId=payload.plan_id,
                deploymentId=deployment_id,status='armed',orderSource='copilot',
                quantity=payload.quantity,stopLossPrice=plan['stopLossPrice'],
                takeProfitPrice=plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else payload.target_index],expiresAt=payload.expires_at,
                confirmedStopLossPrice=plan['stopLossPrice'],confirmedTakeProfitPrices=(plan['takeProfitPrices'] if plan.get('partialCloseQuantity') else [plan['takeProfitPrices'][payload.target_index]]),
                firstTakeProfitQuantity=plan.get('partialCloseQuantity'),
                context=provenance,orderOutcome='not_observed')
            if prepared is not None:
                order = await submit(service, prepared, current, execution_spec)
                receipt.update(executionMode='direct', status='submitted' if order.get('id') else 'rejected',
                    order=order, orderOutcome=order['status'], orderType=prepared['orderType'],
                    marketPrice=prepared['marketPrice'], entryPrice=prepared['entryPrice'])
            await repository.execute("UPDATE strategy_copilot_plan_executions SET state='started',receipt_json=? WHERE operation_id=?",(canonical(receipt),operation))
            if prepared is not None:
                await service._publish_runtime_update(current, reason='copilot.plan.submitted')
            return receipt
        finally:
            await session.execute('SELECT RELEASE_LOCK(?)',('copilot_plan_'+operation[:48],))


@router.post('/spec/copilot/plans/execute')
async def execute(payload:ExecutePlan,request:Request,user=Depends(get_current_user)):
    identity = await authority(request,user,write=True)
    try:
        return await execute_plan(request.app.state.strategy_spec_service,payload,identity,user.username)
    except HTTPException:
        raise
    except (ValueError,KeyError) as error:
        raise HTTPException(422,detail={'code':'COPILOT_PLAN_NATIVE_VALIDATION_FAILED'}) from error


@router.get('/spec/copilot/plans/{turn_id}/{plan_id}')
async def read(turn_id:str,plan_id:str,request:Request,user=Depends(get_current_user)):
    identity = await authority(request,user,write=False)
    repository = request.app.state.strategy_spec_service.repository
    await owned_plan(repository,identity['owner'],turn_id,plan_id)
    await repository.execute(SCHEMA)
    row = await repository.fetch_one('SELECT * FROM strategy_copilot_plan_executions WHERE operation_id=?',
        (operation_id(identity['owner'],turn_id,plan_id),))
    if row is None:
        return dict(status='not_started')
    receipt = json.loads(row['receipt_json']) if row.get('receipt_json') and row['state']=='started' else dict(status='pending',deploymentId=row.get('deployment_id'),request=json.loads(row['request_json']))
    if row.get('deployment_id'):
        deployment = await repository.get_deployment(row['deployment_id'])
        receipt['deploymentStatus'] = deployment['status'] if deployment else 'unavailable'
    from .copilot_direct import observe
    return await observe(request.app.state.strategy_spec_service, receipt)
