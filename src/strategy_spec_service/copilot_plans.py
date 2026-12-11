"""Explicit, recoverable submission of one owned Copilot order with protection."""
import hashlib
import json
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.copilot.authorization import ProductAuthority
from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.copilot.contracts import CopilotError
from ati_shared_sdk.common.copilot.trade_plans import (
    CONDITIONAL_TRIGGERS, MINIMUM_RECOMMENDATION_REWARD_RISK, PlanProposal, confirmed_execution_plan, resolve_plans,
)
from ati_shared_sdk.common.orders_api import OrderServiceError, OrderServiceResponseError
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from src.copilot_service.conditional_advice import LEGACY_POLICY, POLICY, conditional_entry_window, conditional_market, price_conditional

router = APIRouter(tags=['copilot-plans'])
SCHEMA = '''CREATE TABLE IF NOT EXISTS strategy_copilot_plan_executions (
 operation_id CHAR(64) PRIMARY KEY, owner CHAR(64) NOT NULL, turn_id VARCHAR(64) NOT NULL,
 plan_id VARCHAR(32) NOT NULL, request_hash CHAR(64) NOT NULL, request_json LONGTEXT NOT NULL, armed_at DOUBLE NOT NULL,
 expires_at DOUBLE NOT NULL, deployment_id BIGINT NULL, state VARCHAR(32) NOT NULL,
 receipt_json LONGTEXT NULL, created_at DOUBLE NOT NULL,
 UNIQUE KEY copilot_plan_once (owner,turn_id,plan_id))'''


class ProtectionChoices(BaseModel):
    model_config = ConfigDict(extra='forbid', populate_by_name=True, allow_inf_nan=False)
    entry_price: float | None = Field(default=None, alias='entryPrice', gt=0)
    stop_loss_price: float | None = Field(default=None, alias='stopLossPrice', gt=0)
    take_profit_prices: list[float] | None = Field(default=None, alias='takeProfitPrices', min_length=1, max_length=2)
    first_take_profit_quantity: float | None = Field(default=None, alias='firstTakeProfitQuantity', gt=0)
    ee_mode: Literal['fixed', 'trail_stop'] = Field(default='fixed', alias='eeMode')


class ExecutePlan(ProtectionChoices):
    turn_id: str = Field(alias='turnId', pattern=r'^[0-9a-f]{32}$')
    plan_id: str = Field(alias='planId', pattern=r'^[A-Za-z][A-Za-z0-9_]{0,31}$')
    quantity: float = Field(gt=0)
    target_index: int = Field(alias='targetIndex', ge=0, le=3)
    expires_at: float = Field(alias='expiresAt', gt=0)
    execution_mode: Literal['conditional', 'direct'] = Field(default='direct', alias='executionMode')

class AmendLimit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    limit_price: float = Field(alias='limitPrice', gt=0, allow_inf_nan=False)


async def authority(request, user, *, write):
    if 'admin' not in user.roles:
        raise HTTPException(403, detail={'code':'COPILOT_PLAN_ADMIN_REQUIRED'})
    access = getattr(request.app.state, 'copilot_plan_authority', None) or ProductAuthority()
    try:
        return await access.authorize(user.username, write=write)
    except CopilotError as error:
        raise HTTPException(error.status, detail={'code':error.code}) from None


async def owned_plan(repository, owner, turn_id, plan_id, *, enforce_disposition=True):
    row = await repository.fetch_one('''SELECT t.id,t.session_id,t.feature,t.input_json,t.result_json,c.payload_json
        FROM copilot_turns t JOIN copilot_sessions s ON s.id=t.session_id
        JOIN copilot_context_snapshots c ON c.id=t.id
        WHERE t.id=? AND s.owner=? AND t.feature IN ('chat','plan.prepare') AND t.state='completed' ''', (turn_id,owner))
    if row is None:
        raise HTTPException(404,detail={'code':'COPILOT_PLAN_NOT_FOUND'})
    result, context = json.loads(row['result_json']), json.loads(row['payload_json'])
    if result.get('contextHash') != context.get('contextHash'):
        raise HTTPException(409,detail={'code':'COPILOT_CONTEXT_CHANGED'})
    matches = [(key, plan) for key in ('tradePlans', 'contingencyPlans')
               for plan in (result.get(key) or []) if isinstance(plan, dict) and plan.get('id') == plan_id]
    if len(matches) != 1:
        raise HTTPException(409,detail={'code':'COPILOT_STRUCTURED_PLAN_REQUIRED'})
    lane, raw = matches[0]
    recommendation = result.get('recommendation')
    trigger = raw.get('trigger')
    policy = result.get('advicePolicy')
    if enforce_disposition and (
        row['feature'] != 'chat'
        or lane != 'tradePlans'
        or not isinstance(trigger, str)
        or trigger == 'immediate' and recommendation != 'IMMEDIATE'
        or trigger in {'close_break', 'close_break_retest'} and (
            recommendation != 'CONDITIONAL'
            or policy not in (LEGACY_POLICY, POLICY)
            or type(raw.get('adviceValidUntil')) not in (int, float)
            or not math.isfinite(raw['adviceValidUntil'])
            or raw['adviceValidUntil'] <= 0
        )
    ):
        raise HTTPException(409,detail={'code':'COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE'})
    try:
        inputs = json.loads(row['input_json'])
        minimum_reward_risk = Decimal(inputs.get('_minimumRewardRisk', MINIMUM_RECOMMENDATION_REWARD_RISK))
        if trigger in CONDITIONAL_TRIGGERS and policy == POLICY:
            market, _ = conditional_market(context)
            if market is None:
                raise ValueError('ATR evidence unavailable')
            plan = price_conditional(raw, result['facts'], context, market, minimum_reward_risk)
            window = conditional_entry_window(plan['side'], plan['entryPrice'], plan['stopLossPrice'],
                plan['takeProfitPrices'], resolve_min_price_increment(plan['symbol'], 'FUT'), minimum_reward_risk)
            if (not window.qualifies or Decimal(raw['entryPriceBoundary']) != window.boundary
                    or any(raw.get(key) != value for key, value in plan.items())):
                raise ValueError('conditional terms changed')
        else:
            plan = resolve_plans([{key:raw[key] for key in PlanProposal.model_fields}], result['facts'], context,
                                 minimum_reward_risk=minimum_reward_risk)[0]
    except (CopilotError, KeyError, TypeError, InvalidOperation, ValueError):
        raise HTTPException(409,detail={'code':'COPILOT_PLAN_REVALIDATION_FAILED'}) from None
    if enforce_disposition and trigger in {'close_break', 'close_break_retest'}:
        plan['adviceValidUntil'] = raw['adviceValidUntil']
        if 'entryPriceBoundary' in raw:
            plan.update(entryPriceBoundary=raw['entryPriceBoundary'], minimumRewardRisk=format(minimum_reward_risk, 'f'))
    question = result.get('originQuestion') or inputs.get('text','')
    provenance = dict(sessionId=row['session_id'],turnId=turn_id,planId=plan_id,
        contextId=result.get('contextId'),contextHash=result['contextHash'],
        question=question[:20000],answer=str(result.get('answer',''))[:24000],
        answerTruncated=len(str(result.get('answer','')))>24000,sourceTurnId=result.get('preparedFrom',turn_id))
    return plan, provenance


def operation_id(owner, turn_id, plan_id):
    return hashlib.sha256(canonical([owner,turn_id,plan_id]).encode()).hexdigest()


def apply_confirmed_choices(plan, payload, provenance):
    """Reuse legacy order protection validation without rewriting authored evidence."""
    if any(value is not None for value in (
        payload.entry_price, payload.stop_loss_price, payload.take_profit_prices, payload.first_take_profit_quantity
    )):
        if payload.entry_price is not None:
            plan = {**plan, 'entryPrice': str(payload.entry_price)}
        try:
            plan = confirmed_execution_plan(plan,stop=payload.stop_loss_price,targets=payload.take_profit_prices,
                first_quantity=payload.first_take_profit_quantity,quantity=payload.quantity)
        except ValueError as error:
            raise HTTPException(422,detail={'code':str(error)}) from None
        provenance = {**provenance,'executionOverrides':{'entryPrice':plan['entryPrice'],'stopLossPrice':plan['stopLossPrice'],
            'takeProfitPrices':plan['takeProfitPrices'],'firstTakeProfitQuantity':payload.first_take_profit_quantity,'source':'user_confirmed'}}
    if payload.target_index >= len(plan['takeProfitPrices']):
        raise HTTPException(422,detail={'code':'COPILOT_PLAN_TARGET_INVALID'})
    return plan, provenance


def execution_disposition(plan):
    trigger = plan.get("trigger")
    if trigger == "immediate":
        return "immediate"
    if trigger in ("close_break", "close_break_retest"):
        return "conditional"
    return "unavailable"


def conditional_rollout_enabled(service):
    # This latch can pause the watcher but never switches the meaning of a
    # typed recommendation. The watcher itself does not enable Paper.
    return getattr(service, "_copilot_conditional_rollout", True) is True


async def execute_plan(service, payload, identity, username):
    repository = service.repository
    operation = operation_id(identity['owner'],payload.turn_id,payload.plan_id)
    request_values = payload.model_dump()
    for key in ('entry_price','stop_loss_price','take_profit_prices','first_take_profit_quantity'):
        if request_values[key] is None:
            request_values.pop(key)
    if payload.execution_mode == 'conditional':
        request_values.pop('execution_mode')  # Preserve legacy request hashes.
    if payload.ee_mode == 'fixed':
        request_values.pop('ee_mode')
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
            previous = json.loads(prior["receipt_json"]) if prior and prior.get("receipt_json") else None
            if prior and (prior["state"] == "conditional"
                          or (previous or {}).get("executionMode") == "conditional"):
                raise HTTPException(409, detail={"code":"COPILOT_CONDITIONAL_ARM_REQUIRED"})
            if prior and prior['state']=='started':
                return previous
            if payload.execution_mode != 'direct' or (prior and prior.get('deployment_id')):
                # Preserve legacy receipts; never create/restart their runners.
                raise HTTPException(409, detail={'code':'COPILOT_PLAN_DIRECT_EXECUTION_REQUIRED'})
            prior_direct = (prior and prior["state"] == "pending"
                            and (previous or {}).get("executionMode") == "direct")
            plan, provenance = await owned_plan(
                repository, identity["owner"], payload.turn_id, payload.plan_id,
                enforce_disposition=not prior_direct,
            )
            plan, provenance = apply_confirmed_choices(plan, payload, provenance)
            if not prior_direct:
                disposition = execution_disposition(plan)
                if disposition == "conditional":
                    raise HTTPException(409, detail={"code":"COPILOT_CONDITIONAL_ARM_REQUIRED"})
                if disposition != "immediate":
                    raise HTTPException(409, detail={"code":"COPILOT_AUTHORED_DISPOSITION_UNAVAILABLE"})
            from .copilot_order_protection import build, restore
            from .copilot_direct import prepare, submit
            now = time.time()
            prepared = previous
            protection = prepared['orderProtection'] if prepared else build(
                plan, operation, provenance, ee_mode=payload.ee_mode, target_index=payload.target_index,
            )
            execution_spec = restore(protection)
            owner = dict(package_key='copilot', package_name='copilot', metrics_owner_id='copilot-plan:'+operation)
            if prepared is None:
                if payload.expires_at <= now:
                    raise HTTPException(409 if prior else 422,detail={'code':'COPILOT_PLAN_EXPIRED'})
                prepared = await prepare(service, plan, payload, owner, execution_spec, operation, provenance)
                prepared.update(orderProtection=protection, expiresAt=payload.expires_at)
                # Persist exact intent and protection BEFORE submitting an order.
                if prior is None:
                    await repository.execute('''INSERT INTO strategy_copilot_plan_executions
                        (operation_id,owner,turn_id,plan_id,request_hash,request_json,armed_at,expires_at,state,receipt_json,created_at)
                        VALUES (?,?,?,?,?,?,?,?,'pending',?,?)''',
                        (operation,identity['owner'],payload.turn_id,payload.plan_id,request_hash,
                         canonical(payload.model_dump(by_alias=True)),now,payload.expires_at,canonical(prepared),now))
                else:
                    await repository.execute('UPDATE strategy_copilot_plan_executions SET receipt_json=? WHERE operation_id=?',
                        (canonical(prepared), operation))
            receipt = dict(operationId=operation,turnId=payload.turn_id,planId=payload.plan_id,
                orderSource='copilot', orderProtection=protection,
                quantity=payload.quantity,stopLossPrice=plan['stopLossPrice'],
                takeProfitPrice=plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else payload.target_index],expiresAt=payload.expires_at,
                confirmedStopLossPrice=plan['stopLossPrice'],confirmedTakeProfitPrices=(plan['takeProfitPrices'] if plan.get('partialCloseQuantity') else [plan['takeProfitPrices'][payload.target_index]]),
                firstTakeProfitQuantity=plan.get('partialCloseQuantity'),
                context=provenance,orderOutcome='not_observed')
            order = await submit(service, prepared, owner, execution_spec)
            if execution_spec.trailing_points:
                receipt.update(eeMode='trail_stop', trailingPoints=execution_spec.trailing_points)
            receipt.update(executionMode='direct', status='submitted' if order.get('id') else 'rejected',
                order=order, orderOutcome=order['status'], orderType=prepared['orderType'],
                marketPrice=prepared['marketPrice'], entryPrice=prepared['entryPrice'])
            await repository.execute("UPDATE strategy_copilot_plan_executions SET state='started',receipt_json=? WHERE operation_id=?",(canonical(receipt),operation))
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
    service = request.app.state.strategy_spec_service
    repository = service.repository
    enabled = conditional_rollout_enabled(service)
    await repository.execute(SCHEMA)
    row = await repository.fetch_one('SELECT * FROM strategy_copilot_plan_executions WHERE operation_id=?',
        (operation_id(identity['owner'],turn_id,plan_id),))
    try:
        plan, _ = await owned_plan(repository, identity["owner"], turn_id, plan_id)
        disposition = execution_disposition(plan)
    except HTTPException:
        if row is None:
            raise
        # An admitted order belongs to this authenticated owner's journal. It
        # stays observable without treating an old/invalid card as new authority.
        disposition = "unavailable"
    if row is None:
        return dict(status='not_started', conditionalRolloutEnabled=enabled, executionDisposition=disposition)
    stored = json.loads(row['receipt_json']) if row.get('receipt_json') else {}
    if stored.get('executionMode') == 'conditional':
        from .copilot_conditional import _now, public, reconcile_standard_outcome
        row = await reconcile_standard_outcome(service, row)
        stored = json.loads(row["receipt_json"])
        from .copilot_conditional_state import expire
        current = public(expire(stored, _now()))
        if stored.get("dispatchMode") == "standard" and stored.get("status") in {"submitted", "rejected"}:
            from .copilot_direct import observe
            current = await observe(service, current)
        return {**current, "conditionalRolloutEnabled":enabled, "executionDisposition":"conditional"}
    receipt = json.loads(row['receipt_json']) if row.get('receipt_json') and row['state']=='started' else dict(status='pending',operationId=row['operation_id'],deploymentId=row.get('deployment_id'),request=json.loads(row['request_json']))
    if row.get('deployment_id'):
        deployment = await repository.get_deployment(row['deployment_id'])
        receipt['deploymentStatus'] = deployment['status'] if deployment else 'unavailable'
    from .copilot_direct import observe
    return {**(await observe(service, receipt)), "conditionalRolloutEnabled":enabled,
            "executionDisposition":disposition}


@router.patch('/spec/copilot/plans/{turn_id}/{plan_id}/order')
@router.delete('/spec/copilot/plans/{turn_id}/{plan_id}/order')
async def manage_limit(turn_id: str, plan_id: str, request: Request, payload: AmendLimit | None = None,
                       user=Depends(get_current_user)):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
    plan, _ = await owned_plan(service.repository, identity['owner'], turn_id, plan_id,
                               enforce_disposition=False)
    operation = operation_id(identity['owner'], turn_id, plan_id)
    await service.repository.execute(SCHEMA)
    from .copilot_conditional import read_row, reconcile_standard_outcome
    row = await reconcile_standard_outcome(service, await read_row(service.repository, operation))
    receipt = json.loads(row['receipt_json']) if row and row["state"] == "started" and row['receipt_json'] else {}
    order_id = (receipt.get('order') or {}).get('id')
    standard_conditional = receipt.get("executionMode") == "conditional" and receipt.get("dispatchMode") == "standard"
    if (receipt.get('executionMode') != 'direct' and not standard_conditional) or not order_id:
        raise HTTPException(409, detail={'code': 'COPILOT_PLAN_LIMIT_NOT_WORKING'})

    from .copilot_direct import evaluate, order_snapshot, validate_future_limit
    if service._orders_client is None:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_EXECUTION_UNAVAILABLE'})
    try:
        retained_order = await service._orders_client.get_order(order_id)
        current = order_snapshot(retained_order)
        if standard_conditional:
            from .copilot_conditional_handoff import matches_order
            if current["id"] != order_id or not matches_order(receipt, retained_order):
                raise HTTPException(409, detail={"code":"COPILOT_PLAN_LIMIT_NOT_WORKING"})
        if (retained_order.metrics_owner_id != 'copilot-plan:'+operation
                or current['order_type'] != 'LMT' or current['status'] not in {'Submitted', 'PreSubmitted'}
                or current['broker_native_status'] in {'PendingCancel', 'PendingCxl', 'CancelSubmitted'}):
            raise HTTPException(409, detail={'code': 'COPILOT_PLAN_LIMIT_NOT_WORKING'})
        if request.method == 'DELETE':
            order = await service._orders_client.cancel_order(order_id)
        else:
            if payload is None:
                raise HTTPException(422, detail={'code': 'COPILOT_PLAN_PRICES_INVALID'})
            if current['adapter_id'] != 'ibkr_paper':
                raise HTTPException(409, detail={'code': 'COPILOT_PLAN_LIMIT_MODIFICATION_UNAVAILABLE'})
            if service._risk_client is None:
                raise HTTPException(503, detail={'code': 'COPILOT_PLAN_EXECUTION_UNAVAILABLE'})
            from .copilot_order_protection import restore
            from ati_shared_sdk.common.pretrade_risk import resolve_pretrade_risk_distance
            entry, stop = payload.limit_price, float(receipt['confirmedStopLossPrice'])
            if standard_conditional:
                boundary = float(receipt["conditionalPlan"]["entryPriceBoundary"])
                if (plan["side"] == "buy" and entry > boundary or plan["side"] == "sell" and entry < boundary):
                    raise HTTPException(422, detail={"code":"COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"})
            record = retained_order.model_dump(mode='json')
            validate_future_limit(plan['symbol'], record.get('sec_type'), entry)
            targets = [float(price) for price in receipt['confirmedTakeProfitPrices']]
            direction = 1 if plan['side'] == 'buy' else -1
            spec = restore(receipt['orderProtection'])
            if spec.trailing_points:
                from .copilot_order_protection import entry_references
                references = entry_references(entry, plan['side'], spec.trailing_points)
                stop = references['copilotStop']
            else:
                references = dict(copilotStop=stop, copilotTarget=targets[-1])
                if len(targets) == 2:
                    references['copilotPartialTarget'] = targets[0]
            if (stop <= 0 or any(value <= 0 for value in references.values())
                    or (entry - stop) * direction <= 0
                    or any((price - entry) * direction <= 0
                           for name, price in references.items() if name != 'copilotStop')):
                raise HTTPException(422, detail={'code': 'COPILOT_PLAN_PRICES_INVALID'})
            remaining = float(current['quantity'] or 0) - float(current['filled_quantity'] or 0)
            if remaining <= 0:
                raise HTTPException(409, detail={'code': 'COPILOT_PLAN_LIMIT_NOT_WORKING'})
            signal = dict(entryPrice=entry, referenceLevels=references, side=plan['side'], symbol=plan['symbol'])
            fingerprint = str(record.get('contract_fingerprint') or '')
            contract_id = fingerprint.removeprefix('conid:')
            intent = dict(intentId='copilot-plan:'+operation, symbol=plan['symbol'], side=plan['side'],
                          localSymbol=record.get('local_symbol'), contractId=int(contract_id) if contract_id.isdigit() else None,
                          quantity=remaining, metadata=dict(entrySignal=signal))
            decision = await evaluate(service, dict(intent=intent, stopLossPrice=stop,
                riskDistance=resolve_pretrade_risk_distance(signal, spec.exit_engine_spec, None)),
                dict(package_key='copilot'), spec)
            if not decision.permitted:
                raise HTTPException(409, detail={'code': 'COPILOT_PLAN_LIMIT_CHANGE_RISK_REJECTED'})
            order = await service._orders_client.modify_copilot_entry_limit(order_id, entry)
    except OrderServiceResponseError as error:
        code = error.detail if isinstance(error.detail, str) and error.detail.startswith('COPILOT_PLAN_') else 'COPILOT_PLAN_OUTCOME_UNKNOWN'
        raise HTTPException(409, detail={'code': code}) from error
    except OrderServiceError as error:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_OUTCOME_UNKNOWN'}) from error
    return {**receipt, 'order': order_snapshot(order)}
