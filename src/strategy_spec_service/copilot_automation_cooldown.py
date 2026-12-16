"""Fence same-task entries against the native Orders lifecycle."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from ati_shared_sdk.common.accounting.performance import PerformanceLedger

from .copilot_conditional import JOURNAL, reject

COOLDOWN = "COPILOT_AUTOMATION_ENTRY_COOLDOWN"
PREVIOUS_ENTRY_WORKING = "COPILOT_AUTOMATION_PREVIOUS_ENTRY_WORKING"
PREVIOUS_POSITION_OPEN = "COPILOT_AUTOMATION_PREVIOUS_POSITION_OPEN"
LIFECYCLE_UNAVAILABLE = "COPILOT_AUTOMATION_ENTRY_LIFECYCLE_UNAVAILABLE"
TERMINAL_ENTRY = {"Filled", "Cancelled", "ApiCancelled", "Rejected", "Inactive", "Failed", "Error"}
ENTRY_BLOCKS = {COOLDOWN, PREVIOUS_ENTRY_WORKING, PREVIOUS_POSITION_OPEN, LIFECYCLE_UNAVAILABLE}


async def require_entry_ready(repository, orders, row, config, *, exclude_operation=""):
    """Use an exact account and task across all saved configuration revisions."""
    scope = json.loads(row["binding_json"])
    now = datetime.now(UTC)
    prior = await repository.fetch_all(f"""SELECT e.operation_id, o.status, o.filled_quantity, o.account,
        EXISTS(SELECT 1 FROM order_fills f WHERE f.order_id=o.id AND f.quantity>0) AS has_fill
        FROM {JOURNAL} e LEFT JOIN orders o
          ON o.command_id=CONCAT('copilot-plan:',e.operation_id)
         AND o.adapter_id=? AND (o.account=? OR o.account IS NULL) AND o.position_effect='OPEN'
        WHERE e.owner=? AND e.state IN ('pending','started') AND e.operation_id<>? AND e.created_at<=?
          AND JSON_UNQUOTE(JSON_EXTRACT(e.receipt_json,'$._provenance.automation.taskId'))=?
          AND JSON_UNQUOTE(JSON_EXTRACT(e.receipt_json,'$._provenance.executionAccount.accountId'))=?
          AND JSON_UNQUOTE(JSON_EXTRACT(e.receipt_json,'$._provenance.executionAccount.environment'))=?""",
        (scope["adapterId"], scope["nativeAccount"], row["owner"], exclude_operation, now.timestamp(), row["id"],
         scope["accountId"], scope["environment"]))
    if any(entry["status"] not in TERMINAL_ENTRY for entry in prior):
        raise reject(PREVIOUS_ENTRY_WORKING)
    filled = [entry for entry in prior
              if entry["status"] == "Filled" or entry["has_fill"] or (entry["filled_quantity"] or 0) > 0]
    if not filled:
        return
    # Pre-broker rejections can have no account on the Orders row. An actual
    # execution must still carry the same account as the task's durable receipt.
    if any(entry["account"] != scope["nativeAccount"] for entry in filled):
        raise reject(LIFECYCLE_UNAVAILABLE, 503)
    filled_owners = {"copilot-plan:" + entry["operation_id"] for entry in filled}

    # Read committed executions before admitting a new entry. A cached report can
    # still be rebuilding when the last exit fill arrives.
    try:
        packet = await orders._request(
            "GET", "/orders/performance/v2/ledger",
            params={"as_of": now.isoformat(), "include_account_scope": "true"},
            retry_attempts=0,
        )
        native = packet["accountScope"]
        if (native["adapterId"], native["fingerprint"], native["environment"]) != (
                scope["adapterId"], hashlib.sha256(scope["nativeAccount"].encode()).hexdigest(),
                scope["environment"]):
            raise ValueError("Copilot ledger account changed")
        ledger = PerformanceLedger.from_read_model(packet)
    except Exception:
        raise reject(LIFECYCLE_UNAVAILABLE, 503) from None

    cycles = [cycle for cycle in ledger.rounds.values() if cycle.owner in filled_owners]
    if {cycle.owner for cycle in cycles} != filled_owners:
        raise reject(LIFECYCLE_UNAVAILABLE, 503)
    if any(cycle.closed_at is None for cycle in cycles):
        raise reject(PREVIOUS_POSITION_OPEN)
    until = max(cycle.closed_at for cycle in cycles) + timedelta(minutes=config.cooldownMinutes)
    if datetime.now(UTC) < until:
        error = reject(COOLDOWN)
        error.detail["cooldownUntil"] = until.timestamp()
        raise error
