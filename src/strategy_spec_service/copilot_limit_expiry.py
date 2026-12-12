"""Cancel any unfilled remainder of an automated limit at its plan deadline."""
import asyncio
import json
import logging

from ati_shared_sdk.common.copilot.contracts import canonical

from .copilot_conditional import JOURNAL, SCAN_PAGE_SIZE, _receipt, locked, notify, read_row
from .copilot_conditional_handoff import matches_order, promote_retained_order
from .copilot_direct import order_snapshot

LOGGER = logging.getLogger(__name__)
EXPIRED_LIMIT = "COPILOT_AUTOMATION_LIMIT_EXPIRED"
WORKING = {"PendingSubmit", "PreSubmitted", "Submitted", "PartiallyFilled"}
CANCELLED = {"Cancelled", "ApiCancelled"}
REJECTED = {"Rejected", "Inactive", "Failed", "Error"}
ENDED = CANCELLED | REJECTED | {"Filled"}


async def expire_automated_limits(service, now):
    """Read the journal on every pass so restarts retain the exact order and deadline."""
    repository = service.repository
    cursor = ""
    while True:
        rows = await repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
            WHERE state IN ('pending','started') AND expires_at <= ? AND operation_id > ?
              AND JSON_EXTRACT(receipt_json,'$._provenance.automation') IS NOT NULL
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN ('outcome_unknown','submitted')
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.conditionalPlan.trigger')) IN ('close_break','close_break_retest')
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$._preparedNative.intent.orderType')) = 'limit'
              AND JSON_EXTRACT(receipt_json,'$._limitExpiryResolved') IS NULL
            ORDER BY operation_id LIMIT {SCAN_PAGE_SIZE}""", (now.timestamp(), cursor))
        for row in rows:
            operation = row["operation_id"]
            try:
                await expire_one(service, operation, now)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOGGER.warning("Copilot limit expiry will retry | operation=%s error=%s",
                               operation, type(error).__name__)
        if len(rows) < SCAN_PAGE_SIZE:
            return
        cursor = rows[-1]["operation_id"]


async def expire_one(service, operation, now):
    repository = service.repository
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return
        row = await read_row(repository, operation)
        if row is None or row["state"] not in {"pending", "started"} or row["expires_at"] > now.timestamp():
            return
        receipt = _receipt(row)
        provenance = receipt.get("_provenance", {})
        intent = receipt.get("_preparedNative", {}).get("intent", {})
        if (receipt.get("_limitExpiryResolved") or not provenance.get("automation")
                or receipt["status"] not in {"submitted", "outcome_unknown"}
                or receipt["conditionalPlan"]["trigger"] not in {"close_break", "close_break_retest"}
                or intent.get("orderType") != "limit"):
            return
        orders = service._orders_client
        found = await orders.list_orders({"command_id": intent["intentId"], "page_size": 2})
        if len(found.items) != 1 or not matches_order(receipt, found.items[0]):
            return
        native_order = found.items[0]
        order = order_snapshot(native_order)
        expiry_cancel_requested = False
        if order["status"] in WORKING:
            automation = service.copilot_automation
            if await automation.account() != provenance["executionAccount"]:
                return  # The active broker may be Paper or Live under a different binding.
            native_order = await orders.cancel_order(order["id"], reason=EXPIRED_LIMIT)
            if not matches_order(receipt, native_order):
                return
            order = order_snapshot(native_order)
            expiry_cancel_requested = True
        if order["status"] not in ENDED:
            return  # Keep waiting for the actual cancel or fill outcome.
        if row["state"] == "pending":
            # The order may have reached the broker before the submit reply was lost.
            # Keep the original protection and recover the same order identity.
            receipt = await promote_retained_order(repository, receipt, native_order, row["receipt_json"])
            if receipt["status"] == "outcome_unknown":
                return
            row = await read_row(repository, operation)
        result = dict(receipt, order=order, orderOutcome=order["status"],
                      revision=receipt["revision"] + 1, _limitExpiryResolved=True)
        if order["status"] in CANCELLED:
            expired = (expiry_cancel_requested or order["rejection_reason"] == EXPIRED_LIMIT
                       or EXPIRED_LIMIT in (order["notes"] or ""))
            result.update(status="cancelled", reason=EXPIRED_LIMIT if expired else None)
        elif order["status"] in REJECTED:
            result.update(status="rejected", reason="COPILOT_CONDITIONAL_ORDER_REJECTED")
        stored = await repository.execute(f"""UPDATE {JOURNAL} SET receipt_json=?
            WHERE operation_id=? AND state='started' AND receipt_json=?""",
            (canonical(result), operation, row["receipt_json"]))
    if stored.rowcount:
        await notify(service, result)
