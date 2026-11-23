"""Display-oriented order semantics derived from persisted execution data."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Mapping
from math import isfinite

from ati_shared_sdk.common.orders import OrderSide

from .models import OrderRecord, PositionEffect


# Risk's persisted Strategy EE message is also available for older orders whose
# compact projection has no entry-price metadata. Match the actual action/reason
# contract, rather than guessing from arbitrary mentions of a stop or target.
_NATIVE_EE_EXIT_NOTE = re.compile(
    r"^Strategy EE \S+ requested (EXIT_POSITION|PARTIAL_EXIT|PLACE_TAKE_PROFIT|MOVE_TAKE_PROFIT): "
    r"([a-z][a-z0-9_]*)(?:[.;]|$)",
    re.IGNORECASE,
)
_LEGACY_MANUAL_TARGET_NOTE = re.compile(
    r"^(Strategy EE manual-target requested EXIT_POSITION: take_profit_reference_price\. )"
    r"(LONG|SHORT) market price (\d+(?:\.\d+)?) [<>]= target threshold (\d+(?:\.\d+)?); breach [\d.]+ points"
)
_NATIVE_EE_EXIT_REASONS = {
    "EXIT_POSITION": {
        "required_reference_stop_missing": "protection_failure",
        "required_reference_take_profit_missing": "protection_failure",
        "invalid_reference_stop": "protection_failure",
        "invalid_reference_take_profit": "protection_failure",
        "reference_stop_crossed": "stop_loss",
        "hard_stop_crossed": "stop_loss",
        "percent_hard_stop_crossed": "stop_loss",
        "atr_hard_stop_crossed": "stop_loss",
        "take_profit_fixed_points": "take_profit",
        "take_profit_atr_multiple": "take_profit",
        "take_profit_rr": "take_profit",
        "take_profit_percent": "take_profit",
        "take_profit_reference_price": "take_profit",
        "time_stop_not_profitable": "timeout",
        "time_stop_mfe_below_rr": "timeout",
        "time_stop_max_holding": "timeout",
        "reverse_signal": "strategy_reversal",
        "session_close_flatten": "session_close",
    },
    "PARTIAL_EXIT": {
        "partial_take_profit_reference_price": "take_profit",
        "partial_take_profit": "take_profit",
        "reverse_signal": "strategy_reversal",
    },
    "PLACE_TAKE_PROFIT": {"initial_take_profit": "take_profit"},
    "MOVE_TAKE_PROFIT": {"trail_take_profit": "take_profit"},
}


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


def resolve_executed_position_effect(record: OrderRecord) -> PositionEffect | None:
    """Keep submission intent unless a filled order has explicit net-position evidence."""
    declared = resolve_declared_position_effect(record)
    if declared is not PositionEffect.OPEN:
        return declared
    quantity = _to_float(record.filled_quantity)
    if quantity is None or not isfinite(quantity) or quantity <= 0:
        return declared
    raw = record.raw_payload
    if not isinstance(raw, Mapping):
        return declared
    position = None
    for container in (raw, _metadata(record)):
        for key in ("current_position", "currentPosition", "position", "net_position", "netPosition"):
            value = _to_float(container.get(key))
            if value is not None and isfinite(value):
                position = value
                break
        if position is not None:
            break
    side = str(getattr(record.side, "value", record.side) or record.action or "").upper()
    if position is None or not ((side == "SELL" and position > 0) or (side == "BUY" and position < 0)):
        return declared
    if quantity > abs(position) + 1e-9:
        return PositionEffect.REVERSE
    if quantity < abs(position) - 1e-9:
        return PositionEffect.REDUCE
    return PositionEffect.CLOSE


def _is_exit_order(record: OrderRecord, metadata: Mapping[str, Any]) -> bool:
    declared_effect = resolve_executed_position_effect(record)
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
    """Preserve session exits before classifying price-based exit outcomes."""

    metadata = _metadata(record)
    if not _is_exit_order(record, metadata):
        return None

    if (str(record.ee_rule_id or metadata.get("runtime_exit_trigger_id") or "") == "no_overnight_positions"
            or str(record.rule_id or "").split(":")[-1] == "no_overnight_positions"):
        return "session_close"

    native_exit = _NATIVE_EE_EXIT_NOTE.match(str(record.notes or "").strip())
    if native_exit:
        action, reason = native_exit.groups()
        semantic = _NATIVE_EE_EXIT_REASONS.get(action.upper(), {}).get(reason.lower())
        if semantic:
            return semantic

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


def resolve_order_display_notes(notes: str | None) -> str | None:
    """Correct the historical manual take-profit comparison on read."""
    match = _LEGACY_MANUAL_TARGET_NOTE.match(notes or "")
    if not match:
        return notes
    prefix, side, market, target = match.groups()
    long = side == "LONG"
    distance = Decimal(market) - Decimal(target)
    breach = distance if long else -distance
    if breach < 0:
        return notes
    return (f"{prefix}{side} market price {market} {'>=' if long else '<='} take profit threshold {target}; "
            f"breach {breach.normalize():f} points{notes[match.end():]}")
