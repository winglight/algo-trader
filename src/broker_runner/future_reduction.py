"""Bound a fenced futures market close by fresh native exposure under the writer lock."""

import math
import time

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


async def verify_future_reduction(active, request):
    # A caller's CLOSE flag alone cannot release the account's opening fence.
    require(isinstance(request, FutureOrderRequest)
            and _value(request.position_effect) == "CLOSE"
            and _value(request.order_type) == "MKT"
            and request.adapter_order_id is None and bool(request.account)
            and request.contract_id is not None and request.contract_id > 0,
            "ACCOUNT_ADMISSION_REQUIRED", "This account requires admitted entry; only a verified native futures market close is supported.")
    quantity = _quantity(request.quantity)
    require(quantity > 0 and quantity.is_integer(), "FUTURE_REDUCTION_UNCONFIRMED", "Future close quantity must be positive whole contracts.")
    # Both reads are native requests. Failure or missing identity never proves
    # available capacity. The enclosing ordinary writer lock covers the send.
    started = time.monotonic()
    orders = await active.request_open_orders()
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
        remaining = update.remaining
        if remaining is None:
            remaining = _quantity(order.get("totalQuantity")) - _quantity(update.filled)
        remaining = _quantity(remaining)
        require(remaining >= 0, "FUTURE_REDUCTION_UNCONFIRMED", "Native remaining quantity is invalid.")
        reserved += remaining
    require(quantity <= abs(position) - reserved + 1e-9,
            "FUTURE_REDUCTION_UNCONFIRMED", "Native position is already filled or reserved by another order.")
