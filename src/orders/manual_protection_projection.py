"""Present the last ledger-observed MANUAL stop without asking the broker."""
import asyncio
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import logging


LOGGER = logging.getLogger(__name__)


async def read_manual_stop_projection(state, repository, positions, scope, *, symbol):
    # The response has a short latency budget. Let the optional database read
    # finish and return its connection normally even if the request moves on.
    # Keep at most one outstanding optional read per Orders process.
    pending = getattr(state, "manual_stop_projection_task", None)
    if pending is not None and not pending.done():
        return positions
    if not any(row.get("ownerId") == "MANUAL" for row in positions):
        return positions
    snapshot = [dict(row) for row in positions]

    async def project():
        try:
            await attach_last_manual_stops(repository, snapshot, scope, symbol=symbol)
        except Exception:
            LOGGER.warning("Persisted manual stop projection unavailable")
            return positions
        return snapshot

    task = state.manual_stop_projection_task = asyncio.create_task(project())
    done, _ = await asyncio.wait({task}, timeout=0.1)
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
            or type(contract) is not int or contract <= 0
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


async def attach_last_manual_stops(repository, positions, scope, *, symbol):
    """One bounded DB read on a ledger-cache miss; not a native observation."""
    manual = [row for row in positions if row.get("ownerId") == "MANUAL" and not row.get("issues")
              and row.get("account") == scope.account and type(row.get("contractId")) is int
              and row["contractId"] > 0 and isinstance(row.get("positionId"), str) and row["positionId"]]
    if not manual or len(manual) > 32:
        return
    contracts = tuple(sorted({f"conid:{row['contractId']}" for row in manual}))
    lifecycles = tuple(sorted({row["positionId"] for row in manual}))
    records = await repository.list_manual_working_stops(symbol=symbol, account=scope.account,
        adapter_id=scope.adapter_id, contracts=contracts, lifecycles=lifecycles)
    if len(records) >= 33:
        return  # Truncated or ambiguous evidence is not proof.
    for position in manual:
        price = last_stop_for_position(records, position, scope)
        if price is not None:
            position["lastManagedStopPrice"] = price
