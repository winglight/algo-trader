"""Display-oriented order semantics derived from persisted execution data."""

from __future__ import annotations

from typing import Any, Mapping

from ati_shared_sdk.common.orders import OrderSide

from .models import OrderRecord, PositionEffect


def _to_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed


def _metadata(record: OrderRecord) -> Mapping[str, Any]:
    raw_payload = getattr(record, "raw_payload", None)
    if not isinstance(raw_payload, Mapping):
        return {}
    metadata = raw_payload.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def resolve_declared_position_effect(record: OrderRecord) -> PositionEffect | None:
    """Resolve the immutable OPEN/CLOSE intent from the original submission."""

    raw_payload = getattr(record, "raw_payload", None)
    if not isinstance(raw_payload, Mapping):
        return None
    containers: list[Mapping[str, Any]] = [raw_payload]
    metadata = raw_payload.get("metadata")
    if isinstance(metadata, Mapping):
        containers.append(metadata)
    aliases = {
        "O": PositionEffect.OPEN,
        "OPEN": PositionEffect.OPEN,
        "ENTRY": PositionEffect.OPEN,
        "C": PositionEffect.CLOSE,
        "CLOSE": PositionEffect.CLOSE,
        "CLOSED": PositionEffect.CLOSE,
        "EXIT": PositionEffect.CLOSE,
        "REDUCE": PositionEffect.REDUCE,
        "REDUCE_ONLY": PositionEffect.REDUCE,
        "REDUCEONLY": PositionEffect.REDUCE,
        "REVERSE": PositionEffect.REVERSE,
        "UNKNOWN": PositionEffect.UNKNOWN,
    }
    for container in containers:
        for key in (
            "position_effect",
            "positionEffect",
            "order_intent",
            "orderIntent",
            "intent_type",
            "intentType",
        ):
            value = container.get(key)
            if value is None:
                continue
            effect = aliases.get(str(value).strip().upper())
            if effect is not None:
                return effect
    return None


def _is_exit_order(record: OrderRecord, metadata: Mapping[str, Any]) -> bool:
    declared_effect = resolve_declared_position_effect(record)
    if declared_effect is PositionEffect.OPEN:
        return False
    if declared_effect in {
        PositionEffect.CLOSE,
        PositionEffect.REDUCE,
        PositionEffect.REVERSE,
    }:
        return True
    effect = record.position_effect
    if isinstance(effect, PositionEffect):
        if effect in {PositionEffect.CLOSE, PositionEffect.REDUCE, PositionEffect.REVERSE}:
            return True
        if effect is PositionEffect.OPEN:
            return False
    elif str(effect or "").strip().upper() in {"CLOSE", "REDUCE", "REVERSE", "EXIT"}:
        return True

    for key in ("close_position", "closePosition", "reduce_only", "reduceOnly"):
        value = metadata.get(key)
        if value is True:
            return True
        if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def _entry_price(record: OrderRecord, metadata: Mapping[str, Any]) -> float | None:
    for key in ("avg_cost", "avgCost", "entry_price_hint", "entryPriceHint", "entry_price", "entryPrice"):
        value = _to_float(metadata.get(key))
        if value is not None and value > 0:
            return value
    return None


def _exit_price(record: OrderRecord, metadata: Mapping[str, Any]) -> float | None:
    for value in (
        record.fill_price,
        record.avg_fill_price,
        metadata.get("target_price"),
        metadata.get("targetPrice"),
        metadata.get("market_price"),
        metadata.get("marketPrice"),
        record.stop_price,
        record.limit_price,
        record.price,
    ):
        parsed = _to_float(value)
        if parsed is not None and parsed > 0:
            return parsed
    return None


def _position_direction(record: OrderRecord, metadata: Mapping[str, Any]) -> int | None:
    side_text = str(record.position_side or "").strip().lower()
    if side_text in {"long", "buy"}:
        return 1
    if side_text in {"short", "sell"}:
        return -1

    for key in ("position", "current_position", "currentPosition", "net_position", "netPosition"):
        value = _to_float(metadata.get(key))
        if value is None or abs(value) <= 1e-9:
            continue
        return 1 if value > 0 else -1

    side = record.side
    side_value = side.value if isinstance(side, OrderSide) else str(side or "")
    if side_value.strip().upper() == "SELL":
        return 1
    if side_value.strip().upper() == "BUY":
        return -1
    return None


def resolve_exit_reason_semantic(record: OrderRecord) -> str | None:
    """Return take_profit/stop_loss when exit price proves outcome direction."""

    metadata = _metadata(record)
    if not _is_exit_order(record, metadata):
        return None

    entry = _entry_price(record, metadata)
    exit_price = _exit_price(record, metadata)
    direction = _position_direction(record, metadata)
    if entry is None or exit_price is None or direction is None:
        return None

    delta = (exit_price - entry) * direction
    if delta > 1e-9:
        return "take_profit"
    if delta < -1e-9:
        return "stop_loss"
    return None
