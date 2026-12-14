"""Derive admitted cash order status from a pushed native callback only."""

from datetime import timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from uuid import UUID

from algo_trader_broker_sdk.cash_control import CashOrderEvidence, CashOrderState
from ati_shared_sdk.common.options.canonical import decimal_string, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import require


IB_STATUS = {"Submitted": "WORKING", "PreSubmitted": "WORKING", "PendingCancel": "CANCEL_PENDING",
             "Cancelled": "CANCELLED", "ApiCancelled": "CANCELLED", "Filled": "FILLED"}
ALPACA_STATUS = {"new": "WORKING", "accepted": "WORKING", "partially_filled": "WORKING",
                 "pending_cancel": "CANCEL_PENDING", "canceled": "CANCELLED", "expired": "EXPIRED",
                 "rejected": "REJECTED", "filled": "FILLED"}


def _event_time(envelope):
    value = envelope["event_time"]
    # Ordinary trade serialization uses datetime.isoformat(). Retain that
    # original envelope and canonicalize UTC only for the proof timestamp.
    if isinstance(value, str) and value.endswith("+00:00"):
        value = value[:-6] + "Z"
    return utc_datetime(value)


def ib_cash_callback(query, native_account, record):
    raw = record["payload"].encode()
    require(sha256(raw).hexdigest() == record["payload_hash"], "CALLBACK_ARCHIVE_CONFLICT", "Retained cash callback changed.")
    envelope = json.loads(raw)
    native = envelope.get("message") or {}
    if native.get("source") not in {"orderStatusEvent", "trade.orderStatusEvent"}:
        return None
    order, contract, status = (native.get(key) or {} for key in ("order", "contract", "status"))
    expected = (native_account, query.client_order_id, query.symbol, query.instrument_id, query.side, query.tif)
    actual = (order.get("account"), order.get("orderRef"), contract.get("symbol"),
              f'IBKR:{contract.get("conId")}', order.get("action"), order.get("tif"))
    if actual != expected or contract.get("secType") != "STK" or contract.get("currency") != "USD" or order.get("orderType") != "LMT":
        return None
    permanent = str(order.get("permId") or "")
    broker_order = str(order.get("orderId") or "")
    if not permanent.isdigit() or int(permanent) <= 0 or query.broker_order_id not in {None, broker_order}:
        return None
    if status.get("permId") and str(status["permId"]) != permanent:
        return None
    status_code = IB_STATUS.get(status.get("status"))
    if status_code is None or envelope.get("status") != status.get("status"):
        return None
    try:
        quantity = Decimal(query.quantity)
        filled = Decimal(str(status["filled"]))
        if (Decimal(str(order.get("totalQuantity"))) != quantity
                or Decimal(str(order.get("lmtPrice"))) != Decimal(query.limit_price)
                or not filled.is_finite() or filled != filled.to_integral_value() or not 0 <= filled <= quantity
                or status_code == "FILLED" and filled != quantity):
            return None
        event_at = _event_time(envelope)
        received = record["received_at"].replace(tzinfo=timezone.utc)
        if event_at > received:
            return None
    except (InvalidOperation, ValueError, TypeError, KeyError):
        return None
    state = CashOrderState(query, f"IBKR_PERM_ID:{permanent}", status_code, decimal_string(filled),
                           record["payload_hash"], utc_string(event_at))
    return CashOrderEvidence(state, raw)


def alpaca_cash_callback(query, native_account, record):
    raw = record['payload'].encode()
    require(sha256(raw).hexdigest() == record['payload_hash'], 'CALLBACK_ARCHIVE_CONFLICT', 'Retained cash callback changed.')
    envelope = json.loads(raw)
    native = envelope.get('message') or {}
    if native.get('source') != 'alpaca_trade_update' or native.get('account') != native_account:
        return None
    order = native.get('cash_order') or {}
    if (order.get('asset_class') != 'us_equity' or order.get('order_class') not in {'', 'simple'}
            or order.get('type') != 'limit' or order.get('symbol') != query.symbol
            or order.get('side', '').upper() != query.side or order.get('time_in_force', '').upper() != query.tif
            or order.get('client_order_id') != query.client_order_id):
        return None
    status_code = ALPACA_STATUS.get(order.get('status'))
    if status_code is None:
        return None
    try:
        broker_order = str(UUID(order['id']))
        if f'ALPACA:{UUID(order["asset_id"])}' != query.instrument_id or query.broker_order_id not in {None, broker_order}:
            return None
        quantity, filled = Decimal(query.quantity), Decimal(order['filled_qty'])
        if (Decimal(order['qty']) != quantity or Decimal(order['limit_price']) != Decimal(query.limit_price)
                or not filled.is_finite() or filled != filled.to_integral_value() or not 0 <= filled <= quantity
                or status_code == 'FILLED' and filled != quantity):
            return None
        event_at = _event_time(envelope)
        if event_at > record['received_at'].replace(tzinfo=timezone.utc):
            return None
    except (InvalidOperation, ValueError, TypeError, KeyError):
        return None
    state = CashOrderState(query, broker_order, status_code, decimal_string(filled), record['payload_hash'], utc_string(event_at))
    return CashOrderEvidence(state, raw)
