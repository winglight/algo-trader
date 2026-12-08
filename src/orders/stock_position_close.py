"""Resolve the manual IBKR Paper position close against native sessions and orders."""

import asyncio
from datetime import datetime, timezone
from decimal import InvalidOperation

from algo_trader_broker_sdk.errors import BrokerError
from ati_shared_sdk.common.market_hours import is_market_open
from ati_shared_sdk.common.session_risk import session_calendar

from src.broker_runner.execution_policy import limit_from_quote

from .managed_stop import verify_terminal
from .models import OrderSource, OrderStatus, OrderType, PositionEffect


def is_position_close(submission):
    raw = submission.raw_payload or {}
    return (raw.get("source") == "close-position" and submission.reduce_only
            and submission.order_source is OrderSource.MANUAL and submission.sec_type == "STK")


async def prepare(service, submission):
    from .service import OrderExecutionError

    contract_id = service._contract_id_from_submission(submission)
    if not contract_id:
        raise OrderExecutionError("Closing this stock position requires its IBKR contract ID.")
    contract = dict(conId=contract_id, symbol=submission.symbol, secType="STK",
                    exchange="SMART", currency="USD")
    client = await service._ensure_ib_client()
    try:
        async with asyncio.timeout(8):
            now = datetime.now(timezone.utc)
            session = "RTH" if is_market_open(now, sec_type="STK") else "ETH"
            rows = await client.request_session_calendar(
                contract, symbol=submission.symbol, session=session, timestamp=now,
            )
            window = session_calendar(rows, symbol=submission.symbol).at(now)
            if session == "RTH" and window and window.is_matching(now):
                return False
            if session == "RTH":
                rows = await client.request_session_calendar(
                    contract, symbol=submission.symbol, session="ETH", timestamp=now,
                )
                window = session_calendar(rows, symbol=submission.symbol).at(now)
            if not window or not window.is_matching(now):
                raise OrderExecutionError("IBKR SMART is closed for this stock. Retry when its next trading session opens.")

            details, quote = await asyncio.gather(
                client.request_contract_details(contract),
                client.request_market_snapshot(contract, snapshot_timeout=4),
            )
            if (len(details) != 1 or details[0]["contract"].get("conId") != contract_id
                    or quote["contract"].get("conId") != contract_id
                    or quote.get("dataFeed") != "IBKR_LIVE" or quote.get("dataQuality") != "CURRENT"):
                raise ValueError("IBKR did not return a current quote and exact contract details.")
            quoted_at = datetime.now(timezone.utc)
            if not window.is_matching(quoted_at):
                raise ValueError("The IBKR session changed while preparing the close.")
            price = limit_from_quote(quote, side=submission.side.value,
                                     tick_size=details[0].get("minTick"),
                                     price_increments=details[0].get("priceIncrements"),
                                     offset_ticks=0, max_age=5, now=quoted_at)
    except OrderExecutionError:
        raise
    except (BrokerError, TimeoutError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
        raise OrderExecutionError(
            "Extended-hours stock close needs an open IBKR session and a current bid and ask. Retry when they are available."
        ) from exc
    submission.order_type = OrderType.LIMIT
    submission.limit_price = float(price)
    submission.limit_price_decimal = str(price)
    submission.tif = "DAY"
    submission.outside_rth = True
    return True


async def replace_queued_market_close(service, pending):
    """Cancel only a previous full manual close proven by both ledger and IBKR."""
    from .service import OrderExecutionError

    records = await service._repository.list_close_admission_orders(
        symbol=pending.symbol, account=pending.account, adapter_id="ibkr_paper",
    )
    previous = [
        record for record in records
        if record.id != pending.id and record.order_source is OrderSource.MANUAL
        and (record.raw_payload or {}).get("source") == "close-position"
        and record.position_effect is PositionEffect.CLOSE and record.order_type is OrderType.MARKET
        and record.side == pending.side and record.sec_type == "STK"
        and record.contract_fingerprint == pending.contract_fingerprint
        and record.adapter_order_id and record.adapter_order_ref and record.client_order_id
        and record.quantity == pending.quantity and not record.filled_quantity
    ]
    if not previous:
        return

    client = await service._ensure_ib_client()
    working = []
    for update in await client.request_open_orders():
        message = update.message or {}
        order = message.get("order") or {}
        contract = message.get("contract") or {}
        if (update.adapter_id != "ibkr_paper" or update.status not in {"PreSubmitted", "Submitted"}
                or order.get("account") != pending.account or order.get("action") != pending.side.value
                or order.get("orderType") != "MKT" or order.get("outsideRth") is not False
                or contract.get("secType") != "STK"
                or f"conid:{contract.get('conId')}" != pending.contract_fingerprint
                or service._safe_float(update.filled) != 0 or service._safe_float(update.remaining) != pending.quantity):
            continue
        for record in previous:
            if (str(update.adapter_order_id) == str(record.adapter_order_id)
                    and update.adapter_order_ref == record.adapter_order_ref
                    and order.get("orderRef") == record.client_order_id):
                working.append(record)
    if not working:
        return
    if len(working) != 1:
        raise OrderExecutionError("Multiple prior stock closes are still working at IBKR. Review those orders before retrying.")

    record = working[0]
    await client.cancel_order(record.adapter_order_id)
    terminal = await verify_terminal(client, record)
    if terminal is None or terminal.status not in {"Cancelled", "ApiCancelled"} or service._safe_float(terminal.filled) != 0:
        raise OrderExecutionError("IBKR has not confirmed that the previous close was cancelled without a fill. Refresh the position before retrying.")
    updated = await service._repository.update_fields(
        record.id, {"status": OrderStatus.CANCELLED, "remaining_quantity": 0.0},
    )
    if updated is None:
        raise OrderExecutionError("The previous stock close could not be updated after IBKR confirmed cancellation.")
    service._cancel_market_timeout(record.id)
    await service._maybe_publish_status(updated, datetime.now(timezone.utc), True, None, previous_record=record)
