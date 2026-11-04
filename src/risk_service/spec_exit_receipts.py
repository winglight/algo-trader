"""Durable selected-intent identity for spec-owned completed-bar exits.

Orders owns dispatch admission, reservations and outcomes. These receipts only
preserve the shared evaluator's selected boundary intent across process restarts.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any, Mapping


def close_fraction(action: Mapping[str, Any]) -> float:
    """Read the SDK's (0, 1] partial-exit sizing instruction without rescaling."""
    value = action.get("closePercent", action.get("close_percent"))
    if isinstance(value, bool):
        raise ValueError("PARTIAL_EXIT requires closePercent in (0, 1]")
    try:
        fraction = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("PARTIAL_EXIT requires closePercent in (0, 1]") from error
    if not math.isfinite(fraction) or not 0 < fraction <= 1:
        raise ValueError("PARTIAL_EXIT requires closePercent in (0, 1]")
    return fraction


def boundary_id(record: Any, context: Any, opened_at: Any) -> str:
    end = context.market_bar_end or context.market_timestamp
    if context.position_lifecycle_id:
        return hashlib.sha256(json.dumps(
            [record.deployment_key, context.position_lifecycle_id,
             opened_at.isoformat(), end.isoformat()], sort_keys=True).encode()).hexdigest()
    return hashlib.sha256(json.dumps(
        [record.key, context.account, context.contract_id, context.local_symbol,
         opened_at.isoformat(), end.isoformat()], sort_keys=True).encode()).hexdigest()


def receipt_key(identity: str) -> str:
    return "risk:spec-ee-signal-receipt:" + identity


def command_id(identity: str) -> str:
    return "risk-spec-ee:" + identity


async def admission_supported(service: Any) -> bool:
    method = getattr(service._orders_client, "spec_exit_admission_capability", None)
    if method is None:
        return False
    try:
        result = await method()
        return isinstance(result, Mapping) and result.get("supported") is True and result.get("version") == "v1"
    except Exception:
        return False


def stored_order_receipt(service: Any, order: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if order is None:
        return None
    raw = service._order_mapping_value(order, "raw_payload", "rawPayload")
    if isinstance(raw, str):
        raw = json.loads(raw)
    metadata = raw.get("metadata") if isinstance(raw, Mapping) else None
    value = metadata.get("spec_exit_receipt") if isinstance(metadata, Mapping) else None
    return value if isinstance(value, Mapping) else None


async def read_receipt(service: Any, identity: str) -> dict[str, Any] | None:
    try:
        if service._redis_manager is None:
            raise RuntimeError("Durable receipt store unavailable")
        client = await service._redis_manager.get_client()
        raw = await client.get(receipt_key(identity))
        if raw is None:
            return None
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("version") != 1
                or value.get("identity") != identity or not isinstance(value.get("decision"), dict)):
            raise ValueError("Invalid selected exit receipt")
        numbers = [float(value[name]) for name in (
            "initialQuantity", "initialAvgCost", "maximumCloseQuantity", "targetRemaining")]
        initial, average, maximum, target = numbers
        if (not all(math.isfinite(number) for number in numbers) or initial <= 0
                or average <= 0 or maximum <= 0 or target < 0 or maximum > initial
                or not math.isclose(maximum + target, initial, rel_tol=1e-9)
                or not isinstance(value.get("entryOrderIds"), list) or not value["entryOrderIds"]
                or any(not isinstance(item, int) or item <= 0 for item in value["entryOrderIds"])):
            raise ValueError("Invalid selected exit bounds")
        return value
    except Exception as exc:
        raise RuntimeError("strategy_signal_state_restore_failed") from exc


async def find_order(service: Any, identity: str, *, record: Any, context: Any) -> Mapping[str, Any] | None:
    """An absent row is only permission to use the SAME durable Orders identity."""
    try:
        if service._orders_client is None:
            raise RuntimeError("Orders unavailable")
        result = await service._orders_client.list_orders({
            "command_id": command_id(identity), "include_deleted": True, "page": 1, "page_size": 2,
        })
        items = result.get("items") if isinstance(result, Mapping) else None
        if not isinstance(items, list):
            raise ValueError("Invalid Orders identity lookup")
        matches = [item for item in items if isinstance(item, Mapping)]
        if len(matches) > 1:
            raise ValueError("Ambiguous durable exit identity")
        if not matches:
            return None
        from .spec_exit_scope import verified_detail
        detail = await verified_detail(service, record, context, matches[0],
                                       opened_at=service._spec_position_opened_at(context))
        if (detail is None or service._order_mapping_value(detail, "command_id", "commandId")
                != command_id(identity)):
            raise ValueError("Durable exit scope mismatch")
        return detail
    except Exception as exc:
        raise RuntimeError("strategy_signal_order_lookup_failed") from exc


async def prepare_receipt(service: Any, record: Any, context: Any,
                          decision: Mapping[str, Any], *, durable: bool = True, attribution: Any = None) -> dict[str, Any] | None:
    action = decision.get("action")
    if not isinstance(action, Mapping) or action.get("type") not in {"EXIT_POSITION", "PARTIAL_EXIT"}:
        return None
    from .strategy_signal_bridge import _opening_route
    opened = service._spec_position_opened_at(context)
    attribution = attribution or await _opening_route(service, context, opened, record)
    if not attribution or not attribution[2] or len(attribution[3]) > 1:
        raise RuntimeError("strategy_signal_entry_identity_unavailable")
    quantity = abs(float(context.quantity))
    fraction = close_fraction(action) if action.get("type") == "PARTIAL_EXIT" else 1.0
    maximum = quantity * fraction
    value = {"version": 1, "identity": context.signal_batch_id, "state": "PREPARED",
             "account": context.account, "contractId": context.contract_id,
             "localSymbol": context.local_symbol, "owner": list(record.key),
             "openedAt": opened.isoformat(), "side": "long" if context.quantity > 0 else "short",
             "initialQuantity": quantity, "initialAvgCost": context.avg_cost,
             "maximumCloseQuantity": maximum, "targetRemaining": quantity - maximum,
             "entryOrderIds": list(attribution[2]), "entryAdapterId": next(iter(attribution[3]), None), "decision": copy.deepcopy(dict(decision))}
    try:
        if service._redis_manager is None:
            if durable:
                raise RuntimeError("Durable receipt store unavailable")
            return value
        client = await service._redis_manager.get_client()
        acknowledged = await client.set(receipt_key(context.signal_batch_id), json.dumps(value, default=str), nx=True)
        if acknowledged is True:
            return value
        existing = await read_receipt(service, context.signal_batch_id)
        if existing is None:
            raise RuntimeError("Selected intent write not acknowledged")
        return existing
    except Exception as exc:
        if not durable:
            # Quote protection keeps its original action and quantity. Orders
            # stores this same bounded intent with an atomic stable identity.
            return value
        raise RuntimeError("strategy_signal_receipt_persistence_failed") from exc


async def replay_decision(service: Any, record: Any, context: Any,
                          receipt: Mapping[str, Any], *, attribution: Any = None,
                          allow_lookup_failure: bool = False) -> Mapping[str, Any] | None:
    from .strategy_signal_bridge import _opening_route
    opened = service._spec_position_opened_at(context)
    try:
        existing = await find_order(service, context.signal_batch_id, record=record, context=context)
    except RuntimeError:
        if not allow_lookup_failure:
            raise
        # A quote may still submit this SAME stable identity: Orders unique
        # admission and dispatch CAS own the effect, including unknown orders.
        existing = None
    persisted = stored_order_receipt(service, existing)
    if persisted is not None:
        receipt = {**persisted, "account": context.account}
    if (receipt.get("account") != context.account or receipt.get("contractId") != context.contract_id
            or receipt.get("localSymbol") != context.local_symbol or receipt.get("owner") != list(record.key)
            or receipt.get("openedAt") != opened.isoformat()
            or receipt.get("side") != ("long" if context.quantity > 0 else "short")):
        raise RuntimeError("strategy_signal_entry_identity_unavailable")
    if any(getattr(pending.submission, "command_id", None) == command_id(context.signal_batch_id)
           for pending in service._order_queue):
        return None
    if existing is not None:
        phase = service._order_mapping_value(existing, "spec_exit_dispatch_state", "specExitDispatchState")
        if phase != "PREPARED":
            return None  # Includes unknown dispatch and all terminal broker outcomes.
    attribution = attribution or await _opening_route(service, context, opened, record)
    current = abs(float(context.quantity))
    initial = float(receipt["initialQuantity"])
    if (not attribution or list(attribution[2]) != receipt.get("entryOrderIds")
            or (receipt.get("entryAdapterId") is not None and attribution[3] != (receipt["entryAdapterId"],))
            or current > initial + service._exit_position_epsilon
            or not math.isclose(float(context.avg_cost), float(receipt["initialAvgCost"]), rel_tol=1e-9)):
        raise RuntimeError("strategy_signal_entry_identity_unavailable")
    quantity = min(float(receipt["maximumCloseQuantity"]),
                   max(0.0, current - float(receipt["targetRemaining"])))
    if quantity <= service._exit_position_epsilon:
        return None
    decision = copy.deepcopy(receipt["decision"])
    if decision["action"]["type"] == "PARTIAL_EXIT":
        # Frozen quantity bounds remain authoritative for old and new receipts.
        decision["action"]["closePercent"] = quantity / current
    decision["_specExitIntent"] = {"spec_exit_admission": "v1", "spec_exit_key": context.signal_batch_id,
        "spec_exit_target_remaining": receipt["targetRemaining"],
        "spec_exit_max_close_quantity": receipt["maximumCloseQuantity"],
        "spec_exit_initial_quantity": receipt["initialQuantity"],
        "spec_exit_entry_order_ids": receipt["entryOrderIds"],
        "spec_exit_entry_adapter_id": receipt.get("entryAdapterId"),
        "spec_exit_receipt": dict(receipt)}
    return decision


async def receipt_outcome(service: Any, identity: str, *, record: Any, context: Any, events: Any = ()) -> dict[str, Any] | None:
    order = await find_order(service, identity, record=record, context=context)
    if order is not None:
        status = service._order_mapping_value(order, "status")
        phase = service._order_mapping_value(order, "spec_exit_dispatch_state", "specExitDispatchState")
        return {"state": "ORDER_KNOWN", "commandId": command_id(identity),
                "orderId": service._order_mapping_value(order, "id"),
                "orderStatus": status, "dispatchState": phase,
                "pendingReconciliation": phase in {"DISPATCHING", "OUTCOME_UNKNOWN"}}
    receipt = await read_receipt(service, identity)
    if receipt is None:
        return None
    pending = any(getattr(item.submission, "command_id", None) == command_id(identity)
                  for item in service._order_queue)
    return {"state": "SUBMISSION_UNKNOWN" if pending or events else "PREPARED",
            "commandId": command_id(identity), "pendingReconciliation": bool(pending or events),
            "retryIdentityUnchanged": True}
