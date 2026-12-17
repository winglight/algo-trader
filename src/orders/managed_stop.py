"""Project the accepted stop price from retained native callbacks."""

from collections.abc import Mapping
from datetime import datetime, timezone
import logging
import math

import httpx

from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.orders import OrderStatus, OrderType


LOGGER = logging.getLogger(__name__)
OPEN = {OrderStatus.SUBMITTED.value, OrderStatus.PRESUBMITTED.value}
TERMINAL = {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.FILLED,
            OrderStatus.REJECTED, OrderStatus.INACTIVE}


def is_managed_stop(record) -> bool:
    raw = record.raw_payload if isinstance(record.raw_payload, Mapping) else {}
    metadata = raw.get("metadata")
    return isinstance(metadata, Mapping) and metadata.get("managed_broker_stop") is True


def scope_id(record):
    scope = position_scope(record)
    return scope.get("positionId") if scope else None


def position_scope(record):
    raw = record.raw_payload if isinstance(record.raw_payload, Mapping) else {}
    metadata = raw.get("metadata")
    scope = metadata.get("strategy_position_scope") if isinstance(metadata, Mapping) else None
    return scope if isinstance(scope, Mapping) else None


def terminal(record):
    from .service import _is_auto_inactive_zombie_reason

    if record.status == OrderStatus.INACTIVE:
        return not (record.adapter_order_id or _is_auto_inactive_zombie_reason(record.rejection_reason))
    return record.status in TERMINAL


async def retained_stop_callbacks(service, order):
    client = service._guarded_runner_client
    if client is None or not order.client_order_id:
        return []
    updates = await client.retained_trade_callbacks_for_client(order.adapter_id, order.client_order_id)
    return [update for update in updates if matches_stop_callback(order, update)]


async def verify_terminal(service, order):
    for update in await retained_stop_callbacks(service, order):
        if update.status in {"Cancelled", "ApiCancelled", "Filled"} and update.filled is not None:
            return update
    return None


def matches_stop_callback(order, update):
    message = update.message if isinstance(update.message, Mapping) else {}
    return (message.get("source") in {"orderStatusEvent", "trade.orderStatusEvent"}
            and _matches_stop_identity(order, update))


def _matches_stop_identity(order, update):
    message = update.message if isinstance(update.message, Mapping) else {}
    native, contract = message.get("order"), message.get("contract")
    return (update.adapter_id == order.adapter_id
            and update.client_order_id == order.client_order_id
            and (not order.adapter_order_id or str(update.adapter_order_id or "") == str(order.adapter_order_id))
            and (not order.adapter_order_ref or update.adapter_order_ref == order.adapter_order_ref)
            and isinstance(native, Mapping) and isinstance(contract, Mapping)
            and native.get("account") == order.account and native.get("orderRef") == order.client_order_id
            and f"conid:{contract.get('conId')}" == order.contract_fingerprint
            and native.get("orderType") == order.order_type.value and native.get("action") == order.side.value)


def confirms_ibkr_future_stop_identity(order, update, identifier):
    """Require the original client reference and the live IBKR order identity."""
    if (order.adapter_id != "ibkr_paper" or update.adapter_id != order.adapter_id
            or order.sec_type != "FUT" or order.order_type != OrderType.STOP
            or not order.account or not order.client_order_id or not order.adapter_order_ref or not order.side
            or update.status not in OPEN or update.adapter_order_ref != order.adapter_order_ref
            or not identifier.isdecimal() or int(identifier) <= 0):
        return False
    message = update.message if isinstance(update.message, Mapping) else {}
    native = message.get("order")
    contract = message.get("contract")
    return (
        message.get("source") in {"orderStatusEvent", "trade.orderStatusEvent"}
        and isinstance(native, Mapping) and isinstance(contract, Mapping)
        and str(native.get("orderId")) == identifier
        and str(native.get("permId")) == order.adapter_order_ref
        and native.get("orderRef") == order.client_order_id
        and native.get("account") == order.account
        and order.contract_fingerprint == f"conid:{contract.get('conId')}"
        and contract.get("secType") == "FUT"
        and native.get("orderType") == order.order_type.value
        and native.get("action") == order.side.value
    )


async def handoff(service, submission, pending, adapter_id):
    """Release only the exact stops whose lots this close may consume."""
    if pending.id is None or is_managed_stop(pending) or submission.order_type in {OrderType.STOP, OrderType.STOP_LIMIT}:
        return
    account = pending.account or submission.account
    contract_id = service._contract_id_from_submission(submission)
    if not account or not contract_id or pending.sec_type not in {"FUT", "STK"}:
        return
    records = await service._repository.list_close_admission_orders(
        symbol=pending.symbol, account=account, adapter_id=adapter_id,
    )
    active = [row for row in records if is_managed_stop(row) and not terminal(row)
              and row.side == pending.side and row.contract_fingerprint == f"conid:{contract_id}"]
    if not active:
        return
    selected = scope_id(pending)
    if selected:
        active = [row for row in active if scope_id(row) == selected and row.metrics_owner_id == pending.metrics_owner_id]
        if active:
            from .service import OrderExecutionError
            from .strategy_positions import StrategyPositionError, owned_close_scope

            try:
                await owned_close_scope(service, pending, position_scope(pending))
            except StrategyPositionError as exc:
                raise OrderExecutionError(str(exc)) from exc
    else:
        position = await service._load_open_position(
            symbol=pending.symbol, account=account, contract_id=contract_id, local_symbol=pending.local_symbol,
        )
        quantity = service._safe_float(getattr(position, "position", None))
        if (quantity is None or abs(quantity) <= 1e-9 or (quantity > 0) != (pending.side.value == "SELL")
                or submission.quantity < abs(quantity) - 1e-9):
            return  # An unscoped reduction cannot choose another owner's lots.
    for order in active:
        await service._cancel_record(order, "Broker protection handed off to close order")


async def observe(service, *, symbol, account, adapter_id, position_id, owner_id, contract_id):
    # Serialize the read and projection write with amendments so an older
    # snapshot cannot overwrite the result of a newer amendment.
    async with service._close_submission_lock:
        records = await service._repository.list_close_admission_orders(
            symbol=symbol, account=account, adapter_id=adapter_id,
        )
        scope = f"conid:{contract_id}"
        related = [
            record for record in records
            if is_managed_stop(record) and record.contract_fingerprint == scope
            and record.metrics_owner_id == owner_id and scope_id(record) == position_id
        ]
        active = [record for record in related if not terminal(record)]
        if len(active) > 1:
            raise ValueError("multiple_managed_broker_stops")
        if not related:
            return {}
        order = active[0] if active else max(related, key=lambda row: row.id)
        status = "Unknown" if active and order.status == OrderStatus.INACTIVE else order.status.value
        receipt = {"id": order.id, "status": status,
                   "client_order_id": order.client_order_id, "quantity": order.quantity,
                   "filled_quantity": order.filled_quantity, "confirmed_stop_price": None,
                   "broker_status": None}
        if (order.raw_payload.get("metadata") or {}).get("outside_rth") is True:
            receipt["requested_outside_rth"] = True
        if order.status == OrderStatus.REJECTED and order.updated_at is not None:
            receipt.update(rejected_at=order.updated_at.isoformat(), requested_stop_price=order.stop_price)
        if not active or not order.adapter_order_id:
            return receipt
        native = await native_observation(service, order, contract_id)
        if order.status == OrderStatus.INACTIVE and native.get("broker_status") in OPEN:
            receipt["status"] = native["broker_status"]
        confirmed_price = native.get("confirmed_stop_price")
        if confirmed_price is not None and confirmed_price != order.stop_price:
            try:
                updated = await service._repository.update_fields(order.id, {"stop_price": confirmed_price})
                if updated is not None:
                    await service._maybe_publish_status(
                        updated, datetime.now(timezone.utc), False, None, previous_record=order,
                    )
            except Exception:
                # Risk still needs the native confirmation if the Orders view
                # cannot be refreshed on this read.
                LOGGER.exception("Failed to project confirmed stop price | order_id=%s", order.id)
        return {**receipt, **native}


async def native_observation(service, order, contract_id):
    row = next((update for update in await retained_stop_callbacks(service, order)
                if str(update.message["contract"].get("conId")) == str(contract_id)), None)
    if row is None:
        return {}
    if row.status in OPEN and order.adapter_id == "ibkr_paper" and order.sec_type == "FUT" and (
        order.adapter_order_id and order.adapter_order_ref and is_managed_stop(order)
    ):
        # IBKR delivers amended prices through openOrder even when the working
        # status does not change. Its current-session view reflects that broker
        # message. Require the original working identity and both native IDs.
        try:
            working = await service._guarded_runner_client.request_open_orders()
        except (BrokerError, httpx.RequestError, TimeoutError):
            working = []
        exact = [update for update in working if _matches_stop_identity(order, update)
                 and update.status in OPEN and update.message.get("source") == "callback_cache.open_orders"
                 and update.message["contract"].get("secType") == "FUT"
                 and str(update.message["order"].get("orderId")) == str(order.adapter_order_id)
                 and str(update.message["order"].get("permId")) == str(order.adapter_order_ref)]
        if len(exact) == 1:
            row = exact[0]

    native = row.message["order"]
    receipt = {"broker_status": row.status}
    price = service._safe_float(native.get("auxPrice"))
    quantity = service._safe_float(native.get("totalQuantity"))
    if row.status in OPEN and price is not None and math.isfinite(price) and price > 0:
        receipt.update(confirmed_stop_price=price, quantity=quantity, filled_quantity=row.filled)
        outside_rth = native.get("outsideRth")
        if isinstance(outside_rth, bool):
            receipt["confirmed_outside_rth"] = outside_rth
    return receipt
