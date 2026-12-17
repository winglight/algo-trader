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
    update = matches[0]
    message = update.message or {}
    order, contract = message.get('order') or {}, message.get('contract') or {}
    future = type(request) is FutureOrderRequest
    side = getattr(request.side, 'value', request.side)
    effect = getattr(request.position_effect, 'value', request.position_effect)
    native_open_close = order.get('openClose') or ((update.adapter_metadata or {}).get('native') or {}).get('openClose')
    expected_open_close = 'C' if effect == 'CLOSE' else 'O' if effect == 'OPEN' else None
    reference = order.get('orderRef')
    # IBKR Paper can omit the flag on a working futures stop. Require the
    # original managed reference and exact contract, then verify the native
    # reducing side and available quantity through the normal writer checks.
    managed_stop_without_flag = (
        native_open_close in (None, '') and future and effect == 'CLOSE'
        and active.adapter_id == 'ibkr_paper' and active.manifest().environment == 'PAPER'
        and request.adapter_parameters.get('managedStopAmendment') in {'strategy', 'user'}
        and request.order_type == 'STP' and order.get('orderType') == 'STP'
        and request.contract_id is not None and request.contract_id > 0
        and update.status in {'PreSubmitted', 'Submitted'}
        and isinstance(reference, str) and reference.startswith('stp-') and reference == request.client_order_id
    )
    require(order.get('account') == request.account and order.get('action') == side
            and contract.get('secType') == ('FUT' if future else 'STK')
            and contract.get('symbol') == request.symbol
            and (request.contract_id is None or str(contract.get('conId')) == str(request.contract_id))
            and (native_open_close == expected_open_close or managed_stop_without_flag),
            'ORDINARY_ORDER_IDENTITY_MISMATCH', 'Modification cannot change native order account, asset, side or open/close ownership.')
