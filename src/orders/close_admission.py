"""Conservative close bounds from known entry lots, never a reconstructed net position."""
from __future__ import annotations

import math
from typing import Any, Mapping


def number(value: Any) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else 0.0
    except (TypeError, ValueError):
        return 0.0


def linked_quantities(record: Any) -> dict[str, float]:
    links = getattr(record, "entry_order_links", None)
    if not links:
        raw = getattr(record, "raw_payload", None) or {}
        metadata = raw.get("metadata") or {}
        links = metadata.get("performanceEntryLinks") or []
    result: dict[str, float] = {}
    for link in links:
        if not isinstance(link, Mapping):
            continue
        identifier = str(link.get("order_id") or link.get("orderId") or "")
        quantity = max(number(link.get("quantity")), 0.0)
        if identifier and quantity:
            result[identifier] = result.get(identifier, 0.0) + quantity
    return result


def linked_entry_remaining(target: Any, records: list[Any]) -> float | None:
    """Bound only explicitly linked, known entry lots in an already scoped ledger.

    Missing history is not proof of flatness. Partial/cancelled fills consume the
    lot too; preview links are allocated proportionally to actual fills rather
    than counted as fully executed. A new entry ID starts a separate lifecycle.
    """
    wanted = linked_quantities(target)
    if not wanted:
        return None
    by_id = {str(record.id): record for record in records}
    entries = {key: by_id.get(key) for key in wanted}
    if any(entry is None for entry in entries.values()):
        return None
    remaining = {key: max(number(entry.filled_quantity), 0.0)
                 for key, entry in entries.items()}
    # A close linked to another close, or an unfilled entry, is not a reliable lot.
    target_side = getattr(target.side, "value", target.side)
    if any(getattr(entry.side, "value", entry.side) == target_side
           or remaining[key] <= 0 for key, entry in entries.items()):
        return None
    for record in records:
        if record.id == target.id or getattr(record.side, "value", record.side) != target_side:
            continue
        links = linked_quantities(record)
        linked_total = sum(links.values())
        filled = max(number(record.filled_quantity), 0.0)
        if not linked_total or not filled:
            continue
        scale = min(filled / linked_total, 1.0)
        for key, quantity in links.items():
            if key in remaining:
                remaining[key] = max(0.0, remaining[key] - quantity * scale)
    return sum(remaining.values())
