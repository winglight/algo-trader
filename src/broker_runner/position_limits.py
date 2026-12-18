"""Serialize product quantity checks against real native positions and orders."""
import json
import re
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from time import monotonic

from algo_trader_broker_sdk import FutureOrderRequest, StockOrderRequest
from ati_shared_sdk.common.account_risk_scope import account_risk_settings_key
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.position_limits import POSITION_QUANTITY_ASSET_TYPES, PositionQuantityCaps
from pydantic import TypeAdapter
from redis.exceptions import RedisError
from .asset_position_limits import load_asset_position_limits


_CAPS = TypeAdapter(PositionQuantityCaps)
TERMINAL_NATIVE_ORDERS = {"Filled", "Cancelled", "ApiCancelled"}
MANAGED_STOP_REF = re.compile(r"stp-[0-9a-f]{32}")


async def load_quantity_limits(redis_manager, target) -> PositionQuantityCaps:
    if redis_manager is None:
        return {}
    try:
        client = await redis_manager.get_client()
        raw = await client.get(account_risk_settings_key(target.account_id))
        settings = json.loads(raw) if raw is not None else {}
        if not isinstance(settings, dict):
            raise ValueError("Account risk settings must be a JSON object.")
        caps = _CAPS.validate_python(settings.get("position_quantity_limits", {}))
    except (RedisError, RuntimeError, TypeError, ValueError) as exc:
        raise OptionDomainError(
            "POSITION_QUANTITY_LIMITS_UNAVAILABLE", "Account position quantity limits are unavailable.", status=503,
        ) from exc
    if target.environment == "PAPER":
        return caps
    if target.environment == "LIVE" and target.adapter_id == "ibkr_paper" and "MNQ" in caps:
        return {"MNQ": caps["MNQ"]}
    return {}


def amount(value):
    try:
        result=Decimal(str(value))
    except (ValueError,TypeError,InvalidOperation):
        result=Decimal('NaN')
    require(result.is_finite(), 'POSITION_QUANTITY_UNAVAILABLE', 'Native quantity is invalid.')
    return result


def copilot_closing_order(active, update, order):
    metadata = (getattr(update, 'adapter_metadata', None) or {}).get('native') or {}
    effect = order.get('openClose') or metadata.get('openClose')
    if effect:
        return effect == 'C'
    # IBKR Paper may omit openClose on an ATI-managed futures stop.
    return (getattr(active, 'adapter_id', None) == 'ibkr_paper' and active.manifest().environment == 'PAPER'
            and order.get('orderType') == 'STP'
            and MANAGED_STOP_REF.fullmatch(str(order.get('orderRef') or '')) is not None)


async def verify_quantity(control, active, request, target):
    """The enclosing Runner writer lock stays held through native acknowledgement."""
    runtime = control.ordinary_context
    if type(request) not in {FutureOrderRequest,StockOrderRequest}:
        return None
    sec_type='FUT' if type(request) is FutureOrderRequest else 'STK'
    closing = getattr(request.position_effect,'value',request.position_effect) == 'CLOSE'
    live_ib_futures = sec_type == 'FUT' and target.environment == 'LIVE' and active.adapter_id == 'ibkr_paper'
    if live_ib_futures:
        require(request.symbol == 'MNQ', 'FUTURE_LIVE_SYMBOL_UNSUPPORTED', 'Guarded LIVE futures support MNQ only.')
    limit = None
    if (target.environment == 'PAPER' or live_ib_futures) and POSITION_QUANTITY_ASSET_TYPES.get(request.symbol) == sec_type:
        limit = (await load_quantity_limits(control.redis_manager, target)).get(request.symbol)
    covered = limit is not None
    context = request.adapter_parameters.get("executionContext") or {}
    automated = context.get("copilotTask") is not None
    side = getattr(request.side, 'value', request.side)
    asset_limits = (await load_asset_position_limits(getattr(control, 'sessions', None), request.symbol)
                    if automated and not closing else {})
    direction_limit = asset_limits.get('max_long' if side == 'BUY' else 'max_short')
    net_limit = asset_limits.get('max_net')
    if not covered and not closing and not live_ib_futures and not automated:
        return None
    scope=runtime.scope(target)
    selected,native=await runtime.guard(scope)
    require(selected is active,
            'EXECUTION_TARGET_CHANGED', 'Quantity control must retain the selected broker account.')
    require(request.account in {None,'',native,target.account_id}, 'EXECUTION_TARGET_CHANGED', 'Order overrides the selected account.')
    quantity=amount(request.quantity)
    require(quantity > 0 and (not covered and sec_type=='STK' or quantity == quantity.to_integral_value())
            and (closing or limit is None or quantity <= limit),
            'MAX_ORDER_QUANTITY', 'Order quantity exceeds the configured instrument maximum.')
    request.account=native
    exact_stock_close = closing and sec_type == 'STK' and request.contract_id is not None
    strict_open_orders = live_ib_futures or (exact_stock_close and getattr(active, 'adapter_id', None) == 'ibkr_paper')
    read_open_orders = active.request_open_orders_for_quantity_limit if strict_open_orders else active.request_open_orders
    if closing and sec_type == 'FUT':
        from .future_reduction import verify_future_reduction
        await verify_future_reduction(active, request, read_open_orders=read_open_orders if live_ib_futures else None)
        return target
    started=monotonic()
    orders=await read_open_orders()
    require(isinstance(orders,list), 'POSITION_QUANTITY_UNAVAILABLE', 'Native working orders are unavailable.')
    held,signed=Decimal(0),Decimal(0)
    by_contract = {}
    read_quantity = getattr(active, 'observed_stock_quantity', None)
    if sec_type == 'STK' and callable(read_quantity):
        require(not exact_stock_close, 'POSITION_QUANTITY_UNAVAILABLE',
                'This broker supplies stock position callbacks keyed by symbol.')
        observed = await read_quantity(request.symbol)
        require(observed is not None, 'POSITION_QUANTITY_UNAVAILABLE', 'Await the broker position callback for this symbol.')
        signed = amount(observed)
        held = abs(signed)
    else:
        positions=await active.get_positions()
        require(isinstance(positions,list), 'POSITION_QUANTITY_UNAVAILABLE', 'Native positions are unavailable.')
        for row in positions:
            if row.symbol != request.symbol or row.account not in {None,'',native}:
                continue
            require(row.sec_type not in {None,''}, 'POSITION_QUANTITY_UNAVAILABLE', 'Native asset type is unavailable.')
            if exact_stock_close and (row.account != native or row.contract_id != request.contract_id):
                continue
            if row.sec_type==sec_type:
                position = amount(row.position)
                held += abs(position)
                signed += position
                if automated and row.account == native and row.contract_id:
                    contract_id = str(row.contract_id)
                    by_contract[contract_id] = by_contract.get(contract_id, Decimal(0)) + position
    if automated and not closing and limit is None and net_limit is None and direction_limit is None:
        require(held == 0, 'COPILOT_POSITION_LIMIT_UNCONFIGURED',
                f'Configure a net or directional position limit in EE for {request.symbol} before adding to its position.')
    already_filled=Decimal(0)
    reserved_closes = {}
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
        if exact_stock_close and contract.get('secType') == sec_type:
            raise OptionDomainError('STOCK_CLOSE_ORDER_WORKING',
                'IBKR still reports a working order for this stock. Review it before retrying the close.')
        if (automated and sec_type == 'FUT' and contract.get('secType') == sec_type
                and copilot_closing_order(active, update, order)):
            if getattr(update, 'status', None) in TERMINAL_NATIVE_ORDERS:
                continue
            key = str(contract.get('conId'))
            position = by_contract.get(key, Decimal(0))
            close_side = order.get('action')
            require(order.get('account') == native and
                    ((close_side == 'SELL' and position > 0) or (close_side == 'BUY' and position < 0)),
                    'COPILOT_CLOSE_ORDER_WORKING', 'A native closing order cannot be matched to a position it reduces.')
            remaining = getattr(update, 'remaining', None)
            if remaining in (None, 0):
                remaining = amount(order.get('totalQuantity')) - amount(getattr(update, 'filled', None) or 0)
            remaining = amount(remaining)
            reserved = reserved_closes.get(key, Decimal(0)) + remaining
            require(0 < remaining and reserved <= abs(position), 'COPILOT_CLOSE_ORDER_WORKING',
                    'Native closing orders can exceed the position they protect.')
            reserved_closes[key] = reserved
            continue
        require(contract.get('secType') != sec_type, 'MAX_SYMBOL_POSITION', 'An existing native order still occupies this instrument slot.')
    if closing:
        require(0 < quantity <= abs(signed) and ((side=='SELL' and signed>0) or (side=='BUY' and signed<0)),
                'POSITION_REDUCTION_UNCONFIRMED', 'Closing stock order must reduce the actual native position.')
    else:
        remaining = quantity - already_filled
        if limit is not None:
            projected = held + remaining
            require(projected <= limit, 'MAX_SYMBOL_POSITION',
                    f'Current {request.symbol} position {held} plus the remaining order quantity {remaining} '
                    f'would total {projected}, above the configured maximum {limit}.')
        projected_net = signed + remaining if side == 'BUY' else signed - remaining
        require(net_limit is None or abs(projected_net) <= net_limit, 'MAX_SYMBOL_POSITION',
                f'Projected {request.symbol} net position {projected_net} exceeds the EE net limit {net_limit}.')
        projected_direction = projected_net if side == 'BUY' else -projected_net
        require(direction_limit is None or projected_direction <= direction_limit, 'MAX_SYMBOL_POSITION',
                f'Projected {request.symbol} {side} position {projected_direction} exceeds the EE directional limit {direction_limit}.')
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
