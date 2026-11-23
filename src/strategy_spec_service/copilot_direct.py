"""Explicit Copilot entry through native Risk/Orders, with a frozen retry payload."""
from datetime import datetime, timezone
from decimal import Decimal
import math
import time
from fastapi import HTTPException
from ati_shared_sdk.common.schemas import OrderIntent
from ati_shared_sdk.common.risk_api import OrderEvaluationRequest
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment


def workflow_id(spec):
    return spec.workflow_id if hasattr(spec, 'workflow_id') else spec.metadata.workflow_id

def validate_future_limit(symbol, sec_type, price):
    tick = resolve_min_price_increment(symbol, 'FUT') if sec_type == 'FUT' else None
    if tick is not None and Decimal(str(price)) % Decimal(str(tick)):
        raise HTTPException(422, detail={'code': 'COPILOT_PLAN_LIMIT_TICK_INVALID'})



def order_snapshot(order):
    value = order.model_dump(mode='json') if hasattr(order, 'model_dump') else dict(order)
    return {key: value.get(key) for key in ('id', 'status', 'side', 'order_type', 'limit_price', 'quantity',
        'filled_quantity', 'avg_fill_price', 'fill_price', 'position_effect', 'exit_reason_semantic',
        'notes', 'broker_native_status', 'rejection_reason', 'adapter_id')}


async def prepare(service, plan, payload, deployment, spec, operation, provenance):
    if service._orders_client is None or service._risk_client is None:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_EXECUTION_UNAVAILABLE'})
    market = await service._ensure_market_data_client()
    if market is None:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_PRICE_UNAVAILABLE'})
    quote = await market.fetch_latest_price(plan['symbol'])
    raw = quote.get('price') if isinstance(quote, dict) else getattr(quote, 'price', None)
    price = float(raw) if raw is not None and not isinstance(raw, bool) else float('nan')
    if not math.isfinite(price) or price <= 0:
        raise HTTPException(409, detail={'code': 'COPILOT_PLAN_PRICE_UNAVAILABLE'})
    entry = float(plan['entryPrice'])
    use_market = price <= entry if plan['side'] == 'buy' else price >= entry
    kind = 'market' if use_market else 'limit'
    contract = await service._resolve_strategy_runtime_contract_identity(symbol=plan['symbol'])
    return prepare_native_intent(plan, payload, deployment, spec, operation, provenance,
        price=price, entry=entry, kind=kind, contract=contract)


def prepare_native_intent(plan, payload, deployment, spec, operation, provenance, *, price, entry, kind, contract):
    """Shared native intent and Risk-owned protection reference serialization."""
    if kind == 'limit':
        validate_future_limit(plan['symbol'], contract.get('sec_type'), entry)
    stop = float(plan['stopLossPrice'])
    target_price = plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else payload.target_index]
    target = float(target_price)
    stamp = datetime.now(timezone.utc).isoformat()
    expected_entry = price if kind == 'market' else entry
    signal = dict(symbol=plan['symbol'], side=plan['side'], entryPrice=expected_entry,
        timestamp=stamp, referenceLevels=dict(copilotStop=stop, copilotTarget=target))
    if plan.get('partialCloseQuantity'):
        signal['referenceLevels']['copilotPartialTarget'] = float(plan['takeProfitPrices'][0])
    points = getattr(spec, 'trailing_points', {})
    if points:
        from .copilot_order_protection import entry_references
        signal['referenceLevels'] = entry_references(expected_entry, plan['side'], points)
        if any(level <= 0 for level in signal['referenceLevels'].values()):
            raise HTTPException(422, detail={'code': 'COPILOT_PLAN_PRICES_INVALID'})
        stop = signal['referenceLevels']['copilotStop']
    from ati_shared_sdk.common.pretrade_risk import resolve_pretrade_risk_distance
    distance = resolve_pretrade_risk_distance(signal, spec.exit_engine_spec, None)
    intent_id = 'copilot-plan:'+operation
    from .copilot_order_protection import context_notes
    metadata = dict(workflowId=workflow_id(spec),
        specHash=spec.spec_hash, metricsOwnerId=deployment.get('metrics_owner_id') or f"spec-deployment:{deployment['deployment_id']}",
        strategyId=deployment['package_key'], strategyName=deployment.get('package_name'),
        intentType='ENTRY', positionEffect='OPEN', ibOpenClose='O',
        entrySignal=signal, copilotContext=provenance, notes=context_notes(provenance), **contract)
    intent = OrderIntent(intentId=intent_id, symbol=plan['symbol'], side=plan['side'],
        quantity=payload.quantity, orderType=kind, limitPrice=entry if kind=='limit' else None,
        ts=stamp, source='copilot', localSymbol=contract.get('local_symbol'),
        contractId=contract.get('contract_id'), lastTradeDate=contract.get('last_trade_date'),
        trace=dict(strategyId=deployment['package_key'], workflowId=workflow_id(spec),
                   correlationId=intent_id, decisionTraceId=intent_id), metadata=metadata)
    return dict(status='prepared', executionMode='direct', intent=intent.model_dump(by_alias=True, mode='json'),
        marketPrice=price, entryPrice=entry, orderType=kind, riskDistance=distance,
        stopLossPrice=stop if points else plan['stopLossPrice'],
        takeProfitPrice=signal['referenceLevels']['copilotTarget'] if points else target_price)


async def submit(service, prepared, deployment, spec):
    intent = prepared['intent']
    # A lost receipt must recover a retained order before re-running Risk.
    retained = await service._orders_client.list_orders({'command_id': intent['intentId'], 'page_size': 2})
    if retained.items:
        return order_snapshot(retained.items[0])
    if prepared.get('expiresAt', float('inf')) <= time.time():
        raise HTTPException(409, detail={'code':'COPILOT_PLAN_EXPIRED'})
    decision = await evaluate(service, prepared, deployment, spec)
    if not decision.permitted:
        return dict(status='Rejected', rejectionReason=decision.reason)
    return order_snapshot(await submit_native_intent(service, prepared))


async def submit_native_intent(service, prepared):
    command = await service._orders_client.submit_order_intent(prepared['intent'])
    return command.order


async def evaluate(service, prepared, deployment, spec):
    intent = prepared['intent']
    signal = intent['metadata']['entrySignal']
    return await service._risk_client.evaluate_order(OrderEvaluationRequest(
        symbol=intent['symbol'], side=intent['side'].upper(), quantity=intent['quantity'],
        entryPrice=signal['entryPrice'], stopPrice=float(prepared['stopLossPrice']),
        riskDistance=prepared['riskDistance'], referenceLevels=signal['referenceLevels'],
        localSymbol=intent.get('localSymbol'), contractId=intent.get('contractId'),
        workflowId=workflow_id(spec), strategyId=deployment['package_key'],
        deploymentId=deployment.get('deployment_id'), specHash=spec.spec_hash,
        decisionTraceId=intent['intentId'], timestamp=datetime.now(timezone.utc).isoformat(),
        riskManagementSpec=spec.risk_management_spec.model_dump(by_alias=True, mode='json'),
        exitEngineSpec=spec.exit_engine_spec.model_dump(by_alias=True, mode='json')))


async def observe(service, receipt):
    """Bounded native read, used on opening, user refresh, or pushed order events."""
    if not receipt.get('deploymentId') and not receipt.get('operationId'):
        return receipt
    try:
        scope = ({'deployment_id':receipt['deploymentId']} if receipt.get('deploymentId') else
                 {'metrics_owner_id':'copilot-plan:'+receipt['operationId']})
        response = await service._orders_client.list_orders({**scope, 'page_size': 20})
        orders = []
        for order in response.items:
            if str(order.status).lower() in {'rejected', 'inactive', 'failed'}:
                order = await service._orders_client.get_order(order.id)
            orders.append(order_snapshot(order))
        return {**receipt, 'orders': orders, 'ordersStatus': 'available'}
    except Exception:
        return {**receipt, 'ordersStatus': 'unavailable'}
