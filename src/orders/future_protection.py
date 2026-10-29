"""Register the already-submitted native child; never send a second stop."""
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
    return await service._replay_cached_updates(child, [child.adapter_order_id, child.client_order_id])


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
    client_id = 'fprot-' + sha256(parent.client_order_id.encode()).hexdigest()[:40]
    old = await service._repository.get_by_identifiers(adapter_id=parent.adapter_id,
                                                      adapter_order_id=native_id, client_order_id=client_id)
    if old is not None:
        require(old.parent_order_id == str(parent.id) and old.account == parent.account
                and old.metrics_owner_id == parent.metrics_owner_id,
                'FUTURE_PROTECTION_CONFLICT', 'Native child already belongs to another entry.')
        return old
    side = OrderSide.SELL if parent.side is OrderSide.BUY else OrderSide.BUY
    now = datetime.now(timezone.utc)
    links = [{'order_id': str(parent.id), 'quantity': 1, 'strategy_id': parent.metrics_owner_id}]
    raw = dict(parent.raw_payload or {})
    raw['metadata'] = {**(raw.get('metadata') or {}), 'positionEffect': 'CLOSE', 'reduceOnly': True,
                       'performanceEntryLinks': links, 'nativeFutureParentId': parent.adapter_order_id}
    child = OrderRecord(command_id=client_id, client_order_id=client_id, adapter_id=parent.adapter_id,
        adapter_order_id=native_id, adapter_metadata=empty_adapter_metadata(),
        symbol=parent.symbol, side=side, action=side.value, quantity=1, order_type=OrderType.STOP,
        stop_price=float(proof['stopPrice']), status=OrderStatus.SUBMITTED, order_timestamp=now,
        order_source=parent.order_source, strategy=parent.strategy, strategy_name=parent.strategy_name,
        parent_order_id=str(parent.id), account=parent.account, exchange=parent.exchange, sec_type='FUT',
        local_symbol=parent.local_symbol, contract_fingerprint=parent.contract_fingerprint,
        instrument_id=parent.instrument_id, asset_class=parent.asset_class,
        package_id=parent.package_id, package_version_id=parent.package_version_id,
        deployment_id=parent.deployment_id, position_group_id=parent.position_group_id,
        metrics_owner_id=parent.metrics_owner_id, position_effect=PositionEffect.CLOSE,
        reduce_only=True, entry_order_links=links, source='native_future_protection', raw_payload=raw)
    return await service._repository.create(child)


def native_protection_ref(update):
    if update.adapter_id != 'ibkr_paper':
        return None
    message = update.message if isinstance(update.message, Mapping) else {}
    order = message.get('order')
    ref = order.get('orderRef') if isinstance(order, Mapping) else None
    ref = ref or update.client_order_id
    return ref if isinstance(ref, str) and ref.startswith('fprot-') else None


async def recover_native_protection(service, update):
    """Adopt a confirmed native child after an uncertain response, without a broker write."""
    if update.adapter_id != 'ibkr_paper':
        return None
    message = update.message if isinstance(update.message, Mapping) else {}
    order, contract = message.get('order'), message.get('contract')
    if not isinstance(order, Mapping) or not isinstance(contract, Mapping):
        return None
    if contract.get('secType') != 'FUT' or contract.get('symbol') != 'MNQ':
        return None
    ref = native_protection_ref(update)
    if ref is None:
        return None
    status = message.get('status') if isinstance(message.get('status'), Mapping) else {}
    state = update.status or status.get('status')
    state = getattr(state, 'value', state)
    perm_id = order.get('permId') or status.get('permId')
    if state not in {'Submitted', 'PreSubmitted', 'Filled'} or not str(perm_id or '').isdigit() or int(perm_id) <= 0:
        return None
    parent_id = order.get('parentId') or status.get('parentId')
    native_id = str(update.adapter_order_id or '')
    if not str(parent_id or '').isdigit() or int(parent_id) <= 0 or not native_id.isdigit() or int(native_id) <= 0:
        return None
    parent = await service._repository.get_by_identifiers(adapter_id='ibkr_paper', adapter_order_id=str(parent_id))
    if parent is None:
        return None  # Existing native-event retry wakes when the parent is committed.
    execution = message.get('execution')
    if isinstance(execution, Mapping) and execution.get('acctNumber') not in (None, parent.account):
        return None
    if not (parent.sec_type == 'FUT' and parent.symbol == 'MNQ' and parent.quantity == 1
            and parent.client_order_id and parent.account and parent.metrics_owner_id
            and parent.position_effect is PositionEffect.OPEN
            and str(parent.adapter_order_id) == str(parent_id)
            and str(parent.contract_fingerprint) == 'conid:' + str(contract.get('conId'))
            and order.get('account') == parent.account
            and ref == 'fprot-' + sha256(parent.client_order_id.encode()).hexdigest()[:40]
            and order.get('orderType') == 'STP' and order.get('openClose') == 'C'
            and order.get('action') == ('SELL' if parent.side is OrderSide.BUY else 'BUY')):
        return None
    try:
        qty = Decimal(str(order.get('totalQuantity')))
        stop = Decimal(str(order.get('auxPrice')))
        if qty != 1 or not stop.is_finite() or stop <= 0 or stop % Decimal('.25') != 0:
            return None
    except (ValueError, TypeError, InvalidOperation):
        return None
    result = SimpleNamespace(adapter_metadata={'extensions': {'nativeFuturesProtection': {
        'parentAdapterOrderId': str(parent_id), 'adapterOrderId': native_id, 'stopPrice': str(stop)}}})
    return await register_native_protection(service, parent, result)
