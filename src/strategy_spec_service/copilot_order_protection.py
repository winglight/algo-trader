"""Frozen order protection; no saved strategy, package, deployment or runner."""
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json

from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec, RiskManagementSpec
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit, compile_strategy_v3_risk


@dataclass
class OrderProtection:
    workflow_id: str
    spec_hash: str
    risk_management_spec: RiskManagementSpec
    exit_engine_spec: ExitEngineSpec
    trailing_points: dict[str, float] = field(default_factory=dict)


def build(plan, operation, provenance, *, ee_mode='fixed', target_index=0, fill_policy=None):
    rules = [dict(ruleId='copilot-stop', layer='risk', semantic='hard_stop.reference_price', enabled=True,
                  triggerParams=dict(mode='reference_price', reference='copilotStop')),
             dict(ruleId='copilot-target', layer='profit', semantic='take_profit.reference_price', enabled=True,
                  triggerParams=dict(mode='reference_price', reference='copilotTarget'))]
    if plan.get('partialCloseQuantity'):
        rules.append(dict(ruleId='copilot-partial-target', layer='profit', semantic='partial_take_profit.reference_price',
                          enabled=True, triggerParams=dict(mode='reference_price', reference='copilotPartialTarget',
                                                          closeQuantity=plan['partialCloseQuantity'])))
    risk = RiskManagementSpec.model_validate(compile_strategy_v3_risk({}))
    ee = compile_strategy_v3_exit(dict(schemaVersion='strategy-exit-lifecycle.v3', rules=rules), timeframe=plan['timeframe'])
    value = dict(workflowId='copilot-order:'+operation, strategyId='copilot', status='running',
                 riskManagementSpec=risk.model_dump(by_alias=True, mode='json'),
                 exitEngineSpec=ee.model_dump(by_alias=True, mode='json'),
                 metadata=dict(kind='copilot_order_protection', symbol=plan['symbol'], symbols=[plan['symbol']],
                               metricsOwnerId='copilot-plan:'+operation, strategyName='copilot',
                               copilotContext=provenance, orderContextNotes=context_notes(provenance)))
    if ee_mode == 'trail_stop':
        entry = Decimal(plan['entryPrice'])
        targets = plan['takeProfitPrices']
        partial = plan.get('partialCloseQuantity')
        prices = {'copilotStop': plan['stopLossPrice'], 'copilotTarget': targets[1 if partial else target_index]}
        if partial:
            prices['copilotPartialTarget'] = targets[0]
        value['metadata']['trailingPoints'] = {
            name: float(abs(entry - Decimal(price))) for name, price in prices.items()
        }
    if fill_policy is not None:
        value['metadata']['fillProtection'] = fill_policy
    value['specHash'] = hashlib.sha256(canonical(value).encode()).hexdigest()
    return value


def restore(value):
    return OrderProtection(value['workflowId'], value['specHash'],
                           RiskManagementSpec.model_validate(value['riskManagementSpec']),
                           ExitEngineSpec.model_validate(value['exitEngineSpec']),
                           value.get('metadata', {}).get('trailingPoints', {}))


def entry_references(entry, side, points):
    direction = 1 if side == 'buy' else -1
    anchor = Decimal(str(entry))
    return {name: float(anchor + (-direction if name == 'copilotStop' else direction) * Decimal(str(distance)))
            for name, distance in points.items()}


def context_notes(provenance):
    return ('copilot | turn='+str(provenance.get('turnId', ''))+' | plan='+str(provenance.get('planId', ''))+
            ' | question='+str(provenance.get('question', ''))[:240]+
            ' | answer='+str(provenance.get('answer', ''))[:560])[:1024]


async def active_records(service, symbol):
    """Restore only surviving native order owners, including after service restart."""
    # This journal already exists in the canonical schema. Reading never creates
    # a table or writes a strategy/runtime object.
    rows = await service.repository.fetch_all('''SELECT receipt_json FROM strategy_copilot_plan_executions
        WHERE deployment_id IS NULL AND state IN ('pending','started') AND
        JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.orderProtection.metadata.symbol'))=?''', (symbol,))
    if not rows:
        return []
    packet = await service._orders_client.get_current_strategy_positions(symbol)
    if packet.get('schemaVersion') != 'strategy-positions.v1' or not isinstance(packet.get('positions'), list):
        raise ValueError('copilot_order_ownership_unavailable')
    owners = {row['ownerId'] for row in packet['positions'] if not row.get('issues')}
    records = []
    for row in rows:
        value = json.loads(row['receipt_json'])['orderProtection']
        if value['metadata']['metricsOwnerId'] in owners:
            restore(value)  # Validate before publishing an authoritative snapshot.
            records.append(value)
    return records
