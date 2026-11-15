"""Bounded, read-only persisted fill evidence for one already-authorized order.

This is not a PnL calculation, fill repair, or account-wide history API. In
particular, order cumulative quantity/average price never become executions.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ati_shared_sdk.common.accounting.performance import VERSION

LIMIT = 100
OWNERSHIP_KEYS = (
    "ownerId",
    "deploymentId",
    "packageId",
    "versionId",
    "workflowId",
    "specHash",
    "positionGroupId",
    "positionEffect",
)
EXECUTION_KEYS = (
    "symbol",
    "side",
    "positionEffect",
    "contractId",
    "localSymbol",
    "contractMultiplier",
    "currency",
    "exchange",
    "secType",
)


def _mapping(value: Any) -> Mapping:
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, Mapping) else {}


def _scalar(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, str):
        return value[:256]
    if value is None or type(value) in (int, bool):
        return value
    if isinstance(value, float):
        import math

        return value if math.isfinite(value) else None
    return None


def _project(value: Any, keys: tuple[str, ...]) -> dict:
    source = _mapping(value)
    return {key: _scalar(source[key]) for key in keys if key in source}


def _links(value: Any) -> dict:
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            value = None
    if not isinstance(value, list):
        return {"status": "MISSING_OR_INVALID", "items": [], "truncated": False}
    return {
        "status": "PRESENT",
        "truncated": len(value) > LIMIT,
        "items": [
            _project(item, ("order_id", "orderId", "quantity"))
            for item in value[:LIMIT]
        ],
    }


async def read_order_execution_diagnostics(repository: Any, record: Any) -> dict:
    """Call only after the same get_order ownership/scope checks as its payload."""
    order_id = record.id
    rows = await repository.fetch_all(
        "SELECT order_id, adapter_id, adapter_execution_id, fill_time, quantity, "
        "price, commission, currency, commission_currency, adapter_metadata "
        "FROM order_fills WHERE order_id = ? "
        "ORDER BY fill_time, adapter_id, adapter_execution_id LIMIT ?",
        (order_id, LIMIT + 1),
    )
    # A broken repository adapter must not leak another order's execution.
    if any(str(row.get("order_id")) != str(order_id) for row in rows):
        raise ValueError("execution_diagnostics_order_scope_mismatch")
    fills = []
    for row in rows[:LIMIT]:
        meta = _mapping(row.get("adapter_metadata"))
        accounting = _mapping(_mapping(meta.get("extensions")).get("accounting"))
        ownership = _mapping(accounting.get("ownership"))
        execution = _mapping(accounting.get("executionEvidence"))
        expected_account = getattr(record, "account", None)
        captured_account = execution.get("account")
        account_match = (
            "UNKNOWN"
            if not expected_account or not captured_account
            else "MATCH"
            if str(expected_account) == str(captured_account)
            else "MISMATCH"
        )
        fills.append(
            {
                "adapterId": _scalar(row.get("adapter_id")),
                "executionId": _scalar(row.get("adapter_execution_id")),
                "fillTime": _scalar(row.get("fill_time")),
                "quantity": _scalar(row.get("quantity")),
                "price": _scalar(row.get("price")),
                "commission": _scalar(row.get("commission")),
                "currency": _scalar(row.get("currency")),
                "commissionCurrency": _scalar(row.get("commission_currency")),
                "performanceVersion": _scalar(accounting.get("performanceVersion")),
                "performanceVersionMatches": accounting.get("performanceVersion")
                == VERSION,
                "capturedOwnership": _project(ownership, OWNERSHIP_KEYS),
                "capturedEntryLinks": _links(ownership.get("entryLinks")),
                "capturedExecution": _project(execution, EXECUTION_KEYS),
                "accountMatchesOrder": account_match,
            }
        )
    return {
        "schemaVersion": "order-execution-diagnostics.v1",
        "source": "order_fills",
        "orderId": order_id,
        "expectedPerformanceVersion": VERSION,
        "status": "PRESENT" if rows else "NO_PERSISTED_FILLS",
        "returned": len(fills),
        "truncated": len(rows) > LIMIT,
        "fills": fills,
        "persistedOrderEntryLinks": _links(getattr(record, "entry_order_links", None)),
        "notPnlOrRepair": True,
    }
