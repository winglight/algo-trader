"""Ordinary cancellation proves the native account and asset, never an option permit."""
from time import monotonic
from algo_trader_broker_sdk import FutureOrderRequest
from ati_shared_sdk.common.options.errors import require


async def verify_cancellation(active, request):
    start = monotonic()
    orders = await active.request_open_orders()
    require(isinstance(orders, list) and monotonic()-start <= 5,
            'ORDER_IDENTITY_UNAVAILABLE', 'Fresh native orders are required for cancellation.')
    matches = [row for row in orders if str(row.adapter_order_id) == str(request.adapter_order_id)]
    require(len(matches) == 1, 'ORDER_IDENTITY_UNAVAILABLE', 'The exact native order must be available.')
    message = matches[0].message or {}
    require((message.get('order') or {}).get('account') == request.account
            and (message.get('contract') or {}).get('secType') in {'STK', 'FUT'},
            'ORDINARY_ORDER_IDENTITY_MISMATCH', 'Cancellation must own a native stock/future order; options use their own controls.')


async def verify_modification(active, request):
    start = monotonic()
    orders = await active.request_open_orders()
    require(isinstance(orders, list) and monotonic()-start <= 5,
            'ORDER_IDENTITY_UNAVAILABLE', 'Fresh native orders are required for modification.')
    matches = [row for row in orders if str(row.adapter_order_id) == str(request.adapter_order_id)]
    require(len(matches) == 1, 'ORDER_IDENTITY_UNAVAILABLE', 'The native order to modify must exist.')
    message = matches[0].message or {}
    order, contract = message.get('order') or {}, message.get('contract') or {}
    side = getattr(request.side, 'value', request.side)
    effect = getattr(request.position_effect, 'value', request.position_effect)
    require(order.get('account') == request.account and order.get('action') == side
            and contract.get('secType') == ('FUT' if type(request) is FutureOrderRequest else 'STK')
            and contract.get('symbol') == request.symbol
            and (request.contract_id is None or str(contract.get('conId')) == str(request.contract_id))
            and order.get('openClose') == ('C' if effect == 'CLOSE' else 'O' if effect == 'OPEN' else None),
            'ORDINARY_ORDER_IDENTITY_MISMATCH', 'Modification cannot change native order account, asset, side or open/close ownership.')
