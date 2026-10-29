"""Register the already-submitted native child; never send a second stop."""
from datetime import datetime, timezone
from hashlib import sha256

from ati_shared_sdk.common.orders import OrderSide, OrderStatus, OrderType, PositionEffect
from algo_trader_broker_sdk.metadata import empty_adapter_metadata
from ati_shared_sdk.common.options.errors import require
from .models import OrderRecord


async def register_native_protection(service, parent, result):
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
    child = await service._repository.create(child)
    return await service._replay_cached_updates(child, [native_id, client_id])
