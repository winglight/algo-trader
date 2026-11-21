"""Pure state transition for a Copilot position's trail/freeze control."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any


@dataclass(frozen=True)
class ProtectionLevels:
    stop: float
    target: float
    partial_target: float | None = None


@dataclass(frozen=True)
class TrailMode:
    enabled: bool
    revision: int
    levels: ProtectionLevels
    points: dict[str, float]


def change_trail_mode(
    current: TrailMode,
    *,
    enabled: bool,
    expected_revision: int,
    market_price: float | None,
    is_long: bool,
    confirmed_stop: float | None = None,
) -> TrailMode:
    """Re-anchor to effective levels, never the original order receipt.

    The caller must select the exact active position lifecycle and own the lock
    that serializes this operation with quote evaluation and state persistence.
    This function never submits, amends or cancels a broker order.
    """
    if expected_revision != current.revision:
        raise ValueError("copilot_trail_mode_revision_changed")
    if enabled == current.enabled:
        return current

    stop, target, partial = current.levels.stop, current.levels.target, current.levels.partial_target
    values = (stop, target) + ((partial,) if partial is not None else ())
    if any(not isfinite(value) or value <= 0 for value in values):
        raise ValueError("copilot_trail_effective_levels_unavailable")
    if confirmed_stop is not None:
        if not isfinite(confirmed_stop) or confirmed_stop <= 0:
            raise ValueError("copilot_trail_confirmed_stop_invalid")
        stop = max(stop, confirmed_stop) if is_long else min(stop, confirmed_stop)

    levels = ProtectionLevels(stop, target, partial)
    if not enabled:
        # Disabling changes the movement mode, not the protective prices.
        return TrailMode(False, current.revision + 1, levels, {})

    if market_price is None or not isfinite(market_price) or market_price <= 0:
        raise ValueError("fresh_position_market_price_required")
    sign = 1 if is_long else -1
    points = {
        "copilotStop": (market_price - stop) * sign,
        "copilotTarget": (target - market_price) * sign,
    }
    if partial is not None:
        points["copilotPartialTarget"] = (partial - market_price) * sign
    if any(not isfinite(distance) or distance <= 0 for distance in points.values()):
        # Leave a crossed level armed for the normal exit engine instead of
        # silently moving it past the current quote to enable trailing.
        raise ValueError("copilot_trail_effective_level_crossed")
    return TrailMode(True, current.revision + 1, levels, points)


def apply_trail_mode(state: Any, mode: TrailMode) -> None:
    """Project a validated mode on the engine state without changing rule history."""
    risk = state.risk
    risk.current_stop_price = mode.levels.stop
    risk.effective_stop_price = mode.levels.stop
    risk.current_stop_rule_id = "copilot-stop"
    risk.current_take_profit_price = mode.levels.target
    risk.manual_take_profit_price = None if mode.enabled else mode.levels.target
    risk.reference_trailing_points = dict(mode.points)
    state.orders["runtimeReferenceQuoteFence"] = True
    partial_id = "copilot-partial-target"
    if mode.levels.partial_target is not None:
        state.orders["entryReference:" + partial_id] = mode.levels.partial_target
    frozen_key = "frozenReferenceTakeProfit:" + partial_id
    if not mode.enabled and mode.levels.partial_target is not None:
        state.orders[frozen_key] = mode.levels.partial_target
    else:
        state.orders.pop(frozen_key, None)
    state.orders["copilotTrailMode"] = {"enabled": mode.enabled, "revision": mode.revision}


def mode_override(state: Any) -> tuple[bool, int] | None:
    value = state.orders.get("copilotTrailMode")
    if value is None:
        return None
    if (not isinstance(value, dict) or type(value.get("enabled")) is not bool
            or type(value.get("revision")) is not int or value["revision"] < 1):
        raise ValueError("copilot_trail_mode_state_invalid")
    return value["enabled"], value["revision"]
