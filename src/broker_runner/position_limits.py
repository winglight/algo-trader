"""Serialize product quantity checks against real native positions and orders."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from time import monotonic

from algo_trader_broker_sdk import FutureOrderRequest, StockOrderRequest
from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.position_limits import PositionQuantityLimits


def ib_live_mnq_limits(value: str | None) -> PositionQuantityLimits | None:
    if not value or not value.strip():
        return None
    value = value.strip()
    quantity = int(value) if value.isascii() and value.isdecimal() else 0
    if quantity <= 0:
        raise ValueError('BROKER_RUNNER_LIVE_MNQ_MAX_QUANTITY must be a positive whole number.')
    return PositionQuantityLimits('ibkr_paper', 'LIVE', {'MNQ': quantity})


def amount(value):
    try:
        result=Decimal(str(value))
    except (ValueError,TypeError,InvalidOperation):
        result=Decimal('NaN')
    require(result.is_finite(), 'POSITION_QUANTITY_UNAVAILABLE', 'Native quantity is invalid.')
    return result


async def verify_quantity(control, active, request):
    """The enclosing Runner writer lock stays held through native acknowledgement."""
    policy, runtime = control.position_limits, control.ordinary_context
    if type(request) not in {FutureOrderRequest,StockOrderRequest}:
        return None
    sec_type='FUT' if type(request) is FutureOrderRequest else 'STK'
    closing = getattr(request.position_effect,'value',request.position_effect) == 'CLOSE'
    environment = active.manifest().environment
    covered = policy is not None and policy.covers(runtime.active_profile(),environment,request.symbol,sec_type)
    live_ib_futures = sec_type == 'FUT' and environment == 'LIVE' and active.adapter_id == 'ibkr_paper'
    if live_ib_futures:
        require(covered, 'FUTURE_LIVE_LIMIT_REQUIRED', 'Guarded LIVE futures require the configured MNQ limit.')
    if not covered and not closing:
        return None
    target=await runtime.current_target()
    scope=runtime.scope(target)
    selected,native=await runtime.guard(scope)
    require(selected is active and (not covered or target.profile_id==policy.profile_id and target.environment==policy.environment),
            'EXECUTION_TARGET_CHANGED', 'Quantity control must retain the selected broker account.')
    require(request.account in {None,'',native,target.account_id}, 'EXECUTION_TARGET_CHANGED', 'Order overrides the selected account.')
    quantity=amount(request.quantity)
    limit=policy.quantities[request.symbol] if covered else None
    require(quantity > 0 and (not covered and sec_type=='STK' or quantity == quantity.to_integral_value())
            and (closing or quantity <= limit),
            'MAX_ORDER_QUANTITY', 'Order quantity exceeds the configured instrument maximum.')
    request.account=native
    read_open_orders = active.request_open_orders_for_quantity_limit if live_ib_futures else active.request_open_orders
    if closing and sec_type == 'FUT':
        from .future_reduction import verify_future_reduction
        await verify_future_reduction(active, request, read_open_orders=read_open_orders if live_ib_futures else None)
        return target
    started=monotonic()
    orders=await read_open_orders()
    positions=await active.get_positions()
    require(isinstance(positions,list) and isinstance(orders,list), 'POSITION_QUANTITY_UNAVAILABLE', 'Complete native snapshots are required.')
    held,signed=Decimal(0),Decimal(0)
    for row in positions:
        if row.symbol != request.symbol or row.account not in {None,'',native}:
            continue
        require(row.sec_type not in {None,''}, 'POSITION_QUANTITY_UNAVAILABLE', 'Native asset type is unavailable.')
        if row.sec_type==sec_type:
            held+=abs(amount(row.position))
            signed+=amount(row.position)
    already_filled=Decimal(0)
    for update in orders:
        message=update.message or {}
        order,contract=message.get('order') or {},message.get('contract') or {}
        if contract.get('symbol')!=request.symbol or order.get('account') not in {None,'',native}:
            continue
        if request.adapter_order_id is not None and str(update.adapter_order_id)==str(request.adapter_order_id):
            if live_ib_futures:
                from .future_reduction import verify_live_amendment_identity
                verify_live_amendment_identity(active, request, order)
            already_filled=amount(update.filled or 0)
            require(0 <= already_filled <= quantity, 'POSITION_QUANTITY_UNAVAILABLE', 'Modification cannot discard an existing fill.')
            continue
        require(contract.get('secType') not in {None,''}, 'POSITION_QUANTITY_UNAVAILABLE', 'Native working-order asset type is unavailable.')
        require(contract.get('secType') != sec_type, 'MAX_SYMBOL_POSITION', 'An existing native order still occupies this instrument slot.')
    if closing:
        side=getattr(request.side,'value',request.side)
        require(0 < quantity <= abs(signed) and ((side=='SELL' and signed>0) or (side=='BUY' and signed<0)),
                'POSITION_REDUCTION_UNCONFIRMED', 'Closing stock order must reduce the actual native position.')
    else:
        require(held+quantity-already_filled <= limit, 'MAX_SYMBOL_POSITION', 'Combined native position and new order exceed the instrument maximum.')
    checked,after_native=await runtime.guard(scope)
    require(checked is active and after_native==native and monotonic()-started<=5,
            'POSITION_QUANTITY_UNAVAILABLE', 'Native quantity evidence expired or changed.')
    request.account=native
    return target


async def place_guarded(control, active, request, target, *, before_native_send=None):
    runtime=control.ordinary_context
    prepared=deepcopy(request)
    prepared.account=target.account_id
    async def authorize():
        checked=await control.verify_ordinary(active,request)
        require(checked==target, 'EXECUTION_TARGET_CHANGED', 'Position scope changed during native preparation.')
    if type(request) is FutureOrderRequest:
        return await runtime.guarded_future_order(
            runtime.scope(target), prepared, authorize=authorize, before_native_send=before_native_send,
        )
    return await runtime.guarded_stock_order(runtime.scope(target),prepared,authorize=authorize)
