"""Bound an ordinary futures close by fresh native exposure under the writer lock."""

import math
import time
from dataclasses import dataclass

from algo_trader_broker_sdk.dto import FutureOrderRequest
from ati_shared_sdk.common.options.errors import require


def _value(value):
    return getattr(value, "value", value)


def _quantity(value):
    try:
        number = float(value)
    except (ValueError, TypeError):
        number = float("nan")
    require(math.isfinite(number), "FUTURE_REDUCTION_UNCONFIRMED", "Native quantity is unavailable.")
    return number


def verify_live_amendment_identity(active, request, native_order):
    client_id = active.connection_state_snapshot().client_id
    require(client_id is not None and native_order.get('clientId') == client_id
            and bool(request.client_order_id) and native_order.get('orderRef') == request.client_order_id,
            'ORDINARY_ORDER_IDENTITY_MISMATCH', 'The LIVE amendment must match the native client and order reference.')


async def verify_future_reduction(active, request, *, read_open_orders=None):
    # A caller's CLOSE flag alone cannot establish native reducing capacity.
    require(isinstance(request, FutureOrderRequest)
            and _value(request.position_effect) == "CLOSE"
            and _value(request.order_type) in {"MKT", "STP", "LMT"}
            and bool(request.account)
            and request.contract_id is not None and request.contract_id > 0,
            "ACCOUNT_ADMISSION_REQUIRED", "A futures reduction requires an exact native account, contract and supported close order.")
    stop = _value(request.order_type) == "STP"
    amendment = request.adapter_parameters.get("managedStopAmendment")
    require(amendment is None or (stop and request.adapter_order_id is not None and amendment in ("strategy", "user")),
            "FUTURE_REDUCTION_UNCONFIRMED", "A managed amendment requires an exact working futures stop.")
    if _value(request.order_type) == 'LMT':
        require(_quantity(request.limit_price) > 0, 'FUTURE_REDUCTION_UNCONFIRMED', 'Future limit exits need a positive price.')
    if stop:
        require(_quantity(request.stop_price) > 0, "FUTURE_REDUCTION_UNCONFIRMED", "A positive native protective stop price is required.")
    elif _value(request.order_type) == 'MKT':
        require(request.adapter_order_id is None, "FUTURE_REDUCTION_UNCONFIRMED", "Market close modification is unsupported.")
    quantity = _quantity(request.quantity)
    require(quantity > 0 and quantity.is_integer(), "FUTURE_REDUCTION_UNCONFIRMED", "Future close quantity must be positive whole contracts.")
    # Both reads are native requests. Failure or missing identity never proves
    # available capacity. The enclosing ordinary writer lock covers the send.
    started = time.monotonic()
    orders = await (read_open_orders or active.request_open_orders)()
    positions = await active.get_positions()
    require(time.monotonic() - started <= 5.0, "FUTURE_REDUCTION_UNCONFIRMED", "Native close evidence expired during collection.")
    require(isinstance(orders, list) and isinstance(positions, list),
            "FUTURE_REDUCTION_UNCONFIRMED", "Complete native order and position snapshots are required.")
    matching = [p for p in positions if p.account == request.account and p.contract_id == request.contract_id
                and p.sec_type == "FUT" and (not request.local_symbol or p.local_symbol == request.local_symbol)]
    require(len(matching) == 1, "FUTURE_REDUCTION_UNCONFIRMED", "The exact native futures position is required.")
    position = _quantity(matching[0].position)
    side = _value(request.side)
    require(side in {"BUY", "SELL"} and position != 0 and (side == "BUY") == (position < 0),
            "FUTURE_REDUCTION_UNCONFIRMED", "Order side must reduce the native futures position.")
    reserved = 0.0
    modified = False
    requested_remaining = quantity
    for update in orders:
        payload = update.message or {}
        order = payload.get("order") or {}
        contract = payload.get("contract") or {}
        # Unidentified active orders may consume this same position.
        if order.get("account") not in {None, "", request.account}:
            continue
        if order.get("action") not in {None, "", side}:
            continue
        identity = contract.get("conId")
        if identity not in {None, 0, "", request.contract_id, str(request.contract_id)}:
            continue
        require(identity not in {None, 0, ""}, "FUTURE_REDUCTION_UNCONFIRMED", "An active native order has unresolved contract identity.")
        if request.adapter_order_id is not None and str(update.adapter_order_id) == str(request.adapter_order_id):
            if read_open_orders is not None:
                verify_live_amendment_identity(active, request, order)
            require(order.get('account') == request.account and order.get('action') == side
                    and order.get('orderType') == _value(request.order_type)
                    and _value(request.order_type) in {'STP','LMT'}
                    and (amendment is not None or _quantity(order.get('totalQuantity')) == quantity),
                    'FUTURE_REDUCTION_UNCONFIRMED', 'Only the exact same native protective stop or limit exit may be modified.')
            filled = _quantity(update.filled or 0)
            if amendment is not None:
                reference = order.get('orderRef')
                require(isinstance(reference, str) and reference.startswith('stp-') and reference == request.client_order_id
                        and update.status in {'PreSubmitted', 'Submitted'} and 0 <= filled < quantity,
                        'FUTURE_REDUCTION_UNCONFIRMED', 'Managed stop identity or current fill quantity is unconfirmed.')
                requested_remaining = quantity - filled
            else:
                require(filled == 0, 'FUTURE_REDUCTION_UNCONFIRMED', 'Partially filled protection requires recovery before modification.')
            if stop and amendment != "user":
                old_stop = _quantity(order.get('auxPrice'))
                require((request.stop_price >= old_stop if side == 'SELL' else request.stop_price <= old_stop),
                        'FUTURE_REDUCTION_UNCONFIRMED', 'A protective stop modification cannot loosen risk.')
            modified = True
            continue
        remaining = update.remaining
        if remaining is None or (remaining == 0 and update.status in {"PreSubmitted", "Submitted"}):
            remaining = _quantity(order.get("totalQuantity")) - _quantity(update.filled or 0)
        remaining = _quantity(remaining)
        require(remaining >= 0, "FUTURE_REDUCTION_UNCONFIRMED", "Native remaining quantity is invalid.")
        reserved += remaining
    require(request.adapter_order_id is None or modified, 'FUTURE_REDUCTION_UNCONFIRMED', 'The native exit order to modify was not found.')
    require(requested_remaining <= abs(position) - reserved + 1e-9,
            "FUTURE_REDUCTION_UNCONFIRMED", "Native position is already filled or reserved by another order.")


@dataclass
class FutureReductionCancellation:
    adapter_order_id: str
    account: str | None = None


async def verify_future_cancellation(active, request):
    started = time.monotonic()
    orders = await active.request_open_orders()
    require(time.monotonic() - started <= 5 and isinstance(orders, list),
            'FUTURE_REDUCTION_UNCONFIRMED', 'Fresh native orders are required for cancellation.')
    matches = [u for u in orders if str(u.adapter_order_id) == str(request.adapter_order_id)]
    require(len(matches) == 1, 'FUTURE_REDUCTION_UNCONFIRMED', 'The exact native future order to cancel is required.')
    payload = matches[0].message or {}
    require((payload.get('order') or {}).get('account') == request.account
            and (payload.get('contract') or {}).get('secType') == 'FUT',
            'FUTURE_REDUCTION_UNCONFIRMED', 'Future cancellation must match the selected native account.')
