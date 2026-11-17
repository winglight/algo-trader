"""Explicit Copilot entry through native Risk/Orders, with a frozen retry payload."""
from datetime import datetime, timezone
import math
from fastapi import HTTPException
from ati_shared_sdk.common.schemas import OrderIntent
from ati_shared_sdk.common.risk_api import OrderEvaluationRequest


def order_snapshot(order):
    value = order.model_dump(mode='json') if hasattr(order, 'model_dump') else dict(order)
    return {key: value.get(key) for key in ('id', 'status', 'side', 'order_type', 'quantity',
        'filled_quantity', 'avg_fill_price', 'fill_price', 'position_effect', 'exit_reason_semantic', 'notes')}


async def prepare(service, plan, payload, deployment, spec, operation, provenance):
    if service._orders_client is None or service._risk_client is None:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_EXECUTION_UNAVAILABLE'})
    market = await service._ensure_market_data_client()
    if market is None:
        raise HTTPException(503, detail={'code': 'COPILOT_PLAN_PRICE_UNAVAILABLE'})
    quote = await market.fetch_latest_price(plan['symbol'])
    raw = quote.price if hasattr(quote, 'price') else quote.get('price')
    price = float(raw) if raw is not None and not isinstance(raw, bool) else float('nan')
    if not math.isfinite(price) or price <= 0:
        raise HTTPException(409, detail={'code': 'COPILOT_PLAN_PRICE_UNAVAILABLE'})
    entry, stop = float(plan['entryPrice']), float(plan['stopLossPrice'])
    target = float(plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else payload.target_index])
    reached = price >= entry if plan['side'] == 'buy' else price <= entry
    kind = 'market' if reached else 'limit'
    contract = await service._resolve_strategy_runtime_contract_identity(symbol=plan['symbol'])
    stamp = datetime.now(timezone.utc).isoformat()
    signal = dict(symbol=plan['symbol'], side=plan['side'], entryPrice=price if reached else entry,
        timestamp=stamp, referenceLevels=dict(copilotStop=stop, copilotTarget=target))
    if plan.get('partialCloseQuantity'):
        signal['referenceLevels']['copilotPartialTarget'] = float(plan['takeProfitPrices'][0])
    from ati_shared_sdk.common.pretrade_risk import resolve_pretrade_risk_distance
    distance = resolve_pretrade_risk_distance(signal, spec.exit_engine_spec, None)
    intent_id = 'copilot-plan:'+operation
    metadata = dict(packageId=deployment['package_id'], packageVersionId=deployment['version_id'],
        deploymentId=deployment['deployment_id'], workflowId=spec.metadata.workflow_id,
        specHash=spec.spec_hash, metricsOwnerId=f"spec-deployment:{deployment['deployment_id']}",
        strategyId=deployment['package_key'], strategyName=deployment.get('package_name'),
        intentType='ENTRY', positionEffect='OPEN', ibOpenClose='O',
        entrySignal=signal, copilotContext=provenance, **contract)
    intent = OrderIntent(intentId=intent_id, symbol=plan['symbol'], side=plan['side'],
        quantity=payload.quantity, orderType=kind, limitPrice=entry if kind=='limit' else None,
        ts=stamp, source='copilot', localSymbol=contract.get('local_symbol'),
        contractId=contract.get('contract_id'), lastTradeDate=contract.get('last_trade_date'),
        trace=dict(strategyId=deployment['package_key'], workflowId=spec.metadata.workflow_id,
                   correlationId=intent_id, decisionTraceId=intent_id), metadata=metadata)
    return dict(status='prepared', executionMode='direct', intent=intent.model_dump(by_alias=True, mode='json'),
        marketPrice=price, entryPrice=entry, orderType=kind, riskDistance=distance,
        stopLossPrice=plan['stopLossPrice'], takeProfitPrice=plan['takeProfitPrices'][1 if plan.get('partialCloseQuantity') else payload.target_index])


async def submit(service, prepared, deployment, spec):
    intent = prepared['intent']
    # A lost receipt must recover a retained order before re-running Risk.
    retained = await service._orders_client.list_orders({'command_id': intent['intentId'], 'page_size': 2})
    if retained.items:
        return order_snapshot(retained.items[0])
    signal = intent['metadata']['entrySignal']
    decision = await service._risk_client.evaluate_order(OrderEvaluationRequest(
        symbol=intent['symbol'], side=intent['side'].upper(), quantity=intent['quantity'],
        entryPrice=signal['entryPrice'], stopPrice=float(prepared['stopLossPrice']),
        riskDistance=prepared['riskDistance'], referenceLevels=signal['referenceLevels'],
        localSymbol=intent.get('localSymbol'), contractId=intent.get('contractId'),
        workflowId=spec.metadata.workflow_id, strategyId=deployment['package_key'],
        deploymentId=deployment['deployment_id'], specHash=spec.spec_hash,
        decisionTraceId=intent['intentId'], timestamp=datetime.now(timezone.utc).isoformat(),
        riskManagementSpec=spec.risk_management_spec.model_dump(by_alias=True, mode='json'),
        exitEngineSpec=spec.exit_engine_spec.model_dump(by_alias=True, mode='json')))
    if not decision.permitted:
        return dict(status='Rejected', rejectionReason=decision.reason)
    command = await service._orders_client.submit_order_intent(intent)
    order = order_snapshot(command.order)
    await service.repository.record_event(package_id=deployment['package_id'], version_id=deployment['version_id'],
        deployment_id=deployment['deployment_id'], run_id=deployment.get('run_id'),
        event_scope='order', event_type='order', event_name='order.submitted', trace_type='order_intent',
        trace_id=intent['intentId'], order_id=order['id'], correlation_id=intent['intentId'],
        severity='info', payload=dict(orderId=order['id'], orderType=prepared['orderType'],
                                      marketPrice=prepared['marketPrice'], executionMode='direct'))
    return order


async def observe(service, receipt):
    """Bounded native read, used on opening, user refresh, or pushed order events."""
    if not receipt.get('deploymentId'):
        return receipt
    try:
        response = await service._orders_client.list_orders({'deployment_id': receipt['deploymentId'], 'page_size': 20})
        orders = []
        for order in response.items:
            if str(order.status).lower() in {'rejected', 'inactive', 'failed'}:
                order = await service._orders_client.get_order(order.id)
            orders.append(order_snapshot(order))
        return {**receipt, 'orders': orders, 'ordersStatus': 'available'}
    except Exception:
        return {**receipt, 'ordersStatus': 'unavailable'}
