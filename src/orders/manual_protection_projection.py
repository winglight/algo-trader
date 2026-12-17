"""Present lot-scoped stop evidence from Orders and the current broker session."""
import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging

from .managed_stop import OPEN, _matches_stop_identity, is_managed_stop, position_scope, terminal


LOGGER = logging.getLogger(__name__)
_STOP_PROJECTION_BUDGET_SECONDS = 0.35
_OPEN_ORDER_SOURCE = "callback_cache.open_orders"


async def read_stop_projection(state, performance, broker, positions, scope, *, symbol):
    # The response has a short latency budget. Let the optional database read
    # finish and return its connection normally even if the request moves on.
    # Keep at most one outstanding optional read per Orders process.
    pending = getattr(state, "stop_projection_task", None)
    if pending is not None and not pending.done():
        return positions
    if scope.adapter_id not in {"ibkr_paper", "ibkr_live", "ibkr"}:
        return positions
    snapshot = [dict(row) for row in positions]

    async def project():
        try:
            await attach_stop_projection(performance, broker, snapshot, scope, symbol=symbol)
        except Exception:
            LOGGER.warning("Position stop projection unavailable", exc_info=True)
        return snapshot

    task = state.stop_projection_task = asyncio.create_task(project())
    done, _ = await asyncio.wait({task}, timeout=_STOP_PROJECTION_BUDGET_SECONDS)
    return task.result() if done else positions


def _value(value):
    return getattr(value, "value", value)


def _positive(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _entry_links(value):
    if not isinstance(value, (list, tuple)) or not value:
        return None
    links = {}
    for row in value:
        if not isinstance(row, Mapping):
            return None
        key, quantity = str(row.get("order_id") or ""), _positive(row.get("quantity"))
        if not key.isdigit() or quantity is None or key in links:
            return None
        links[key] = quantity
    return links


def last_stop_for_position(records, position, scope):
    """Return only the uniquely identified last working record for this lot."""
    contract = position.get("contractId")
    opened = position.get("openedAt")
    lifecycle = position.get("positionId")
    links = _entry_links(position.get("entryLinks"))
    qty = _positive(position.get("quantity"))
    if (position.get("ownerId") != "MANUAL" or position.get("issues")
            or position.get("account") != scope.account
            or not isinstance(contract, int) or isinstance(contract, bool) or contract <= 0
            or not isinstance(opened, str) or not opened or not isinstance(lifecycle, str) or not lifecycle
            or links is None or qty is None or sum(links.values()) != qty):
        return None
    expected_side = {"LONG":"SELL", "SHORT":"BUY"}.get(position.get("side"))
    if not expected_side:
        return None
    matches = []
    for record in records:
        raw = record.raw_payload
        metadata = raw.get("metadata") if isinstance(raw, Mapping) else None
        binding = metadata.get("strategy_position_scope") if isinstance(metadata, Mapping) else None
        # No fallback to a price nearby, another expiry or a raw external parent.
        if (not isinstance(binding, Mapping) or metadata.get("managed_broker_stop") is not True
                or binding.get("positionId") != lifecycle or binding.get("ownerId") != "MANUAL"
                or _entry_links(binding.get("entryLinks")) != links
                or _entry_links(record.entry_order_links) != links
                or record.account != scope.account or record.adapter_id != scope.adapter_id
                or record.symbol != position.get("symbol") or record.contract_fingerprint != f"conid:{contract}"
                or record.metrics_owner_id != "MANUAL" or _value(record.order_source) != "risk"
                or _value(record.position_effect) != "CLOSE"
                or record.rule_id != "spec-ee:manual:broker-stop"
                or _value(record.order_type) != "STP" or _value(record.side) != expected_side
                or _value(record.status) not in ("Submitted", "PreSubmitted")
                or record.broker_native_status not in ("Submitted", "PreSubmitted")
                or not record.adapter_order_id or record.is_deleted):
            continue
        px, remaining = _positive(record.stop_price), _positive(record.remaining_quantity)
        if px is not None and remaining == qty:
            matches.append(float(px))
    return matches[0] if len(matches) == 1 else None


def _managed_candidate(records, position, scope):
    qty = _positive(position.get("quantity"))
    links = _entry_links(position.get("entryLinks"))
    lifecycle, owner = position["positionId"], position.get("ownerId")
    side = {"LONG": "SELL", "SHORT": "BUY"}.get(position.get("side"))
    if qty is None or links is None or sum(links.values()) != qty or not side or not owner:
        return None
    matches = []
    for record in records:
        binding = position_scope(record)
        if (not binding or not is_managed_stop(record) or binding.get("positionId") != lifecycle
                or binding.get("ownerId") != owner or record.metrics_owner_id != owner
                or record.account != scope.account or record.adapter_id != scope.adapter_id
                or record.symbol != position.get("symbol")
                or record.contract_fingerprint != f"conid:{position['contractId']}"
                or _value(record.order_source) != "risk" or _value(record.order_type) != "STP"
                or _value(record.position_effect) != "CLOSE" or _value(record.side) != side
                or record.sec_type not in {"FUT", "STK"} or record.is_deleted):
            continue
        matches.append(record)
    if len(matches) != 1:
        return None
    record = matches[0]
    # An opening order can have fewer remaining shares after a partial exit.
    # All surviving entries must still belong to this stop's bound lot.
    bound_links = _entry_links(position_scope(record).get("entryLinks"))
    assigned_links = _entry_links(record.entry_order_links)
    for allocation in (bound_links, assigned_links):
        if not allocation or any(quantity > allocation.get(key, 0) for key, quantity in links.items()):
            return None
    return record if not terminal(record) else None


def _working_stop(record, position, updates):
    native_ids = (str(record.adapter_order_id or ""), str(record.adapter_order_ref or ""))
    if not all(value.isascii() and value.isdecimal() and int(value) > 0 for value in native_ids) or not record.client_order_id:
        return None
    matches = [
        update for update in updates
        if _matches_stop_identity(record, update)
        and update.message.get("source") == _OPEN_ORDER_SOURCE
        and update.message["contract"].get("secType") == record.sec_type
        and str(update.message["order"].get("orderId")) == native_ids[0]
        and str(update.message["order"].get("permId")) == native_ids[1]
    ]
    if len(matches) != 1:
        return None
    update = matches[0]
    price = _positive(update.message["order"].get("auxPrice"))
    remaining = _positive(update.remaining)
    at = update.event_time
    if (update.status not in OPEN or price is None or remaining != _positive(position["quantity"])
            or not isinstance(at, datetime) or at.utcoffset() is None):
        return None
    price = float(price)
    if not 0 < price < float("inf"):
        return None
    return {"positionId": position["positionId"], "ownerId": position["ownerId"],
            "contractId": position["contractId"], "price": price, "status": update.status,
            "remainingQuantity": float(remaining), "side": _value(record.side),
            "observedAt": at.astimezone(timezone.utc).isoformat()}


async def attach_stop_projection(performance, broker, positions, scope, *, symbol):
    eligible = []
    for row in positions:
        contract = row.get("contractId")
        if (not row.get("issues") and row.get("account") == scope.account
                and isinstance(contract, int) and not isinstance(contract, bool) and contract > 0
                and isinstance(row.get("positionId"), str) and row["positionId"]):
            eligible.append(row)
    if not eligible or len(eligible) > 32:
        return
    contracts = tuple(sorted({f"conid:{row['contractId']}" for row in eligible}))
    lifecycles = tuple(sorted({row["positionId"] for row in eligible}))
    records = await performance.repository.list_position_stop_candidates(symbol=symbol, account=scope.account,
        adapter_id=scope.adapter_id, contracts=contracts, lifecycles=lifecycles)
    if len(records) >= 33:
        return  # Truncated or ambiguous evidence is not proof.
    candidates = []
    for position in eligible:
        price = last_stop_for_position(records, position, scope)
        if price is not None:
            position["lastManagedStopPrice"] = price
        if record := _managed_candidate(records, position, scope):
            candidates.append((position, record))
    if not candidates or not callable(getattr(broker, "request_open_orders", None)):
        return
    async with asyncio.timeout(_STOP_PROJECTION_BUDGET_SECONDS):
        updates = await broker.request_open_orders()
        current = await performance.current_account_scope()
    if current != scope or current.broker_environment != scope.broker_environment:
        return  # A broker/profile change invalidates this combined observation.
    for position, record in candidates:
        if proof := _working_stop(record, position, updates):
            position["workingBrokerStop"] = proof
