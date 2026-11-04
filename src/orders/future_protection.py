"""Ingest historical attached-stop receipts; this module never submits orders."""
from datetime import datetime, timezone
from hashlib import sha256
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from collections.abc import Mapping

from ati_shared_sdk.common.orders import OrderSide, OrderStatus, OrderType, PositionEffect
from algo_trader_broker_sdk.metadata import empty_adapter_metadata
from ati_shared_sdk.common.options.errors import require
from .models import OrderRecord


async def register_native_protection(service, parent, result):
    # The submission response and late native events may arrive concurrently.
    async with service._native_future_protection_lock:
        child = await _register_native_protection_locked(service, parent, result)
    if child is None:
        return None
    return await service._replay_cached_updates(child, [child.adapter_order_id, child.client_order_id, child.adapter_order_ref])


async def _register_native_protection_locked(service, parent, result):
    metadata = getattr(result, 'adapter_metadata', None) or {}
    proof = (metadata.get('extensions') or {}).get('nativeFuturesProtection')
    if proof is None:
        return
    require(parent.adapter_id == 'ibkr_paper' and parent.sec_type == 'FUT'
            and str(proof['parentAdapterOrderId']) == str(parent.adapter_order_id)
            and parent.quantity == 1 and parent.client_order_id and parent.account,
            'FUTURE_PROTECTION_CONFLICT', 'Native protective child differs from the exact admitted entry.')
    native_id = str(proof['adapterOrderId'])
    permanent_id = proof.get('adapterOrderRef')
    client_id = 'fprot-' + sha256(parent.client_order_id.encode()).hexdigest()[:40]
    old = await service._repository.get_by_identifiers(adapter_id=parent.adapter_id,
                                                      adapter_order_id=native_id, adapter_order_ref=permanent_id,
                                                      client_order_id=client_id)
    if old is not None:
        require(old.parent_order_id == str(parent.id) and old.account == parent.account
                and old.metrics_owner_id == parent.metrics_owner_id
                and (not permanent_id or old.adapter_order_ref in (None, str(permanent_id))),
                'FUTURE_PROTECTION_CONFLICT', 'Native child already belongs to another entry.')
        return old
    side = OrderSide.SELL if parent.side is OrderSide.BUY else OrderSide.BUY
    now = getattr(result, 'event_time', None) or datetime.now(timezone.utc)
    links = [{'order_id': str(parent.id), 'quantity': 1, 'strategy_id': parent.metrics_owner_id}]
    raw = dict(parent.raw_payload or {})
    # The child inherits attribution, never the parent's ENTRY/OPEN intent.
    # Readers inspect top-level aliases before nested metadata.
    raw.update(position_effect='CLOSE', positionEffect='CLOSE', intent_type='EXIT', intentType='EXIT',
               reduce_only=True, reduceOnly=True, execution_kind='exit')
    raw['metadata'] = {**(raw.get('metadata') or {}), 'position_effect': 'CLOSE', 'positionEffect': 'CLOSE',
                       'intent_type': 'EXIT', 'intentType': 'EXIT', 'execution_kind': 'exit',
                       'reduce_only': True, 'reduceOnly': True, 'close_position': True, 'ibOpenClose': 'C',
                       'performanceEntryLinks': links, 'nativeFutureParentId': parent.adapter_order_id}
    if proof.get('nativeEvidence'):
        raw['nativeProtectionEvidence'] = proof['nativeEvidence']
    child = OrderRecord(command_id=client_id, client_order_id=client_id, adapter_id=parent.adapter_id,
        adapter_order_id=native_id, adapter_order_ref=str(permanent_id) if permanent_id else None,
        adapter_metadata=empty_adapter_metadata(),
        symbol=parent.symbol, side=side, action=side.value, quantity=1, order_type=OrderType.STOP,
        stop_price=float(proof['stopPrice']), status=OrderStatus.SUBMITTED, order_timestamp=now,
        order_source=parent.order_source, strategy=parent.strategy, strategy_name=parent.strategy_name,
        parent_order_id=str(parent.id), account=parent.account, exchange=parent.exchange, sec_type='FUT',
        local_symbol=parent.local_symbol, contract_fingerprint=parent.contract_fingerprint,
        instrument_id=parent.instrument_id, asset_class=parent.asset_class,
        package_id=parent.package_id, package_version_id=parent.package_version_id,
        workflow_id=parent.workflow_id, spec_hash=parent.spec_hash,
        deployment_id=parent.deployment_id, position_group_id=parent.position_group_id,
        metrics_owner_id=parent.metrics_owner_id, position_effect=PositionEffect.CLOSE,
        reduce_only=True, entry_order_links=links, source='native_future_protection', raw_payload=raw)
    return await service._repository.create(child)


def _execution(message):
    execution = message.get('execution')
    if not isinstance(execution, Mapping):
        fill = message.get('fill')
        execution = fill.get('execution') if isinstance(fill, Mapping) else None
    return execution if isinstance(execution, Mapping) else {}


def native_protection_ref(update):
    if update.adapter_id != 'ibkr_paper':
        return None
    message = update.message if isinstance(update.message, Mapping) else {}
    order = message.get('order')
    ref = order.get('orderRef') if isinstance(order, Mapping) else None
    ref = ref or _execution(message).get('orderRef') or update.client_order_id
    return ref if isinstance(ref, str) and ref.startswith('fprot-') else None


def _positive_id(value):
    return str(value) if str(value or '').isdigit() and int(value) > 0 else None


def _admitted_protection(parent):
    raw = parent.raw_payload if isinstance(parent.raw_payload, Mapping) else {}
    metadata = raw.get('metadata')
    if not isinstance(metadata, Mapping):
        return False
    protection = metadata.get('entryProtection')
    if not isinstance(protection, Mapping):
        return False
    try:
        distance = Decimal(str(protection.get('distancePoints')))
        return (metadata.get('ibOpenClose') == 'O' and distance.is_finite() and distance > 0
                and str(parent.metrics_owner_id or '').startswith('spec-deployment:'))
    except (ValueError, TypeError, InvalidOperation):
        return False


async def recover_native_protection(service, update):
    """Adopt a proven native stop, including completed-order replay after restart.

    A completed IB row can have parentId/orderId/totalQuantity all zero. Join it
    to the actual execution by permanent id plus account, contract and fprot ref;
    never infer a fill or submit a replacement stop from the completed row.
    """
    if update.adapter_id != 'ibkr_paper':
        return None
    message = update.message if isinstance(update.message, Mapping) else {}
    contract = message.get('contract')
    ref = native_protection_ref(update)
    if (not isinstance(contract, Mapping) or contract.get('secType') != 'FUT'
            or contract.get('symbol') != 'MNQ' or ref is None
            or not _positive_id(contract.get('conId'))):
        return None
    order = message.get('order') if isinstance(message.get('order'), Mapping) else {}
    execution = _execution(message)
    status = message.get('status') if isinstance(message.get('status'), Mapping) else {}
    perm_id = _positive_id(order.get('permId') or status.get('permId') or execution.get('permId'))
    if not perm_id or (getattr(update, 'adapter_order_ref', None) not in (None, perm_id)):
        return None
    # Keep at most one order proof and execution per permanent id. Both are
    # replayed by IB after reconnect; only the joined evidence authorizes adoption.
    evidence = getattr(service, '_native_future_protection_evidence', None)
    if evidence is None:
        evidence = service._native_future_protection_evidence = {}
    previous = evidence.get(perm_id, {})
    account = order.get('account') or execution.get('acctNumber')
    identity = (ref, str(contract['conId']), account)
    if not account or (previous and previous['identity'] != identity):
        return None
    state = getattr(update.status or status.get('status'), 'value', update.status or status.get('status'))
    if order and state not in {'Submitted', 'PreSubmitted', 'Filled'}:
        return None
    joined = dict(previous or {'identity': identity, 'contract': dict(contract)})
    if order:
        joined.update(order=dict(order), state=state, source=message.get('source'), status=dict(status))
    if execution:
        joined.update(execution=dict(execution), event_time=getattr(update, 'event_time', None))
    evidence[perm_id] = joined
    if len(evidence) > 1024:
        evidence.pop(next(iter(evidence)))
    order, execution = joined.get('order', {}), joined.get('execution', {})
    if not order:
        return None
    parent_id = _positive_id(order.get('parentId') or joined['status'].get('parentId'))
    order_native_id = _positive_id(order.get('orderId'))
    execution_native_id = _positive_id(execution.get('orderId'))
    if order_native_id and execution_native_id and order_native_id != execution_native_id:
        return None
    native_id = order_native_id or execution_native_id
    if native_id is None and parent_id is not None:
        native_id = _positive_id(update.adapter_order_id)
    if native_id is None:
        return None
    historical = parent_id is None
    if historical:
        if joined['state'] != 'Filled' or joined.get('source') != 'poll.completed_orders' or not execution:
            return None
        parent = await service._repository.find_native_future_protection_parent(
            account=account, contract_fingerprint='conid:' + str(contract['conId']), client_order_ref=ref)
    else:
        parent = await service._repository.get_by_identifiers(adapter_id='ibkr_paper', adapter_order_id=parent_id)
    if parent is None:
        return None  # Native-event retry wakes when the parent is committed.
    if not (parent.sec_type == 'FUT' and parent.symbol == 'MNQ' and parent.quantity == 1
            and parent.client_order_id and parent.account and parent.metrics_owner_id
            and _positive_id(parent.adapter_order_id)
            and parent.position_effect is PositionEffect.OPEN
            and (historical or str(parent.adapter_order_id) == parent_id)
            and str(parent.contract_fingerprint) == 'conid:' + str(contract['conId'])
            and order.get('account') == parent.account
            and ref == 'fprot-' + sha256(parent.client_order_id.encode()).hexdigest()[:40]
            and order.get('orderType') == 'STP' and order.get('openClose') == 'C'
            and order.get('action') == ('SELL' if parent.side is OrderSide.BUY else 'BUY')
            and (not historical or _admitted_protection(parent))):
        return None
    try:
        qty = Decimal(str(order.get('totalQuantity')))
        stop = Decimal(str(order.get('auxPrice')))
        if not stop.is_finite() or stop <= 0 or stop % Decimal('.25') != 0:
            return None
        if execution:
            execution_price = Decimal(str(execution.get('price')))
            if not (execution_price.is_finite() and execution_price > 0
                    and execution.get('acctNumber') == parent.account
                    and _positive_id(execution.get('permId')) == perm_id
                    and execution.get('orderRef') == ref
                    and execution.get('side') == ('SLD' if parent.side is OrderSide.BUY else 'BOT')
                    and execution.get('execId')
                    and Decimal(str(execution.get('shares'))) == 1
                    and Decimal(str(execution.get('cumQty'))) == 1):
                return None
        if qty != 1 and not (historical and qty == 0 and execution):
            return None
    except (ValueError, TypeError, InvalidOperation):
        return None
    result = SimpleNamespace(event_time=joined.get('event_time'), adapter_metadata={'extensions': {'nativeFuturesProtection': {
        'parentAdapterOrderId': str(parent.adapter_order_id), 'adapterOrderId': native_id,
        'adapterOrderRef': perm_id, 'stopPrice': str(stop),
        'nativeEvidence': {'source': joined.get('source'), 'state': joined['state'],
                           'order': order, 'execution': execution, 'contract': joined['contract']}}}})
    return await register_native_protection(service, parent, result)
