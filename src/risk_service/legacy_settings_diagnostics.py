"""Retired adapter settings: detection/diagnostics only, never an effective policy.

Keep the old persisted records intact. An operator must explicitly save a complete
account policy; reads neither migrate data nor choose a target account for it.
"""
from __future__ import annotations

import json
from typing import Any

_RETIRED_PREFIX = "risk:account:settings:"
_FIELDS = (
    "max_drawdown_ratio", "max_loss_streak_trades", "consecutive_loss_days_threshold",
    "halt_duration_days", "single_trade_max_loss", "daily_max_loss", "weekend_force_close",
)


async def retired_settings_reference(client: Any, adapter_id: str) -> dict[str, Any]:
    """Explicit settings-page diagnostics may display only known policy fields."""
    try:
        payload = json.loads(await client.get(f"{_RETIRED_PREFIX}{adapter_id}") or "{}")
    except (TypeError, ValueError):
        return {"status": "unreadable"}
    if not isinstance(payload, dict):
        return {"status": "unreadable"}
    # Do not echo arbitrary legacy JSON (which could contain unrelated data).
    return {key: payload[key] for key in _FIELDS if key in payload
            and (payload[key] is None or isinstance(payload[key], (int, float, bool)))}
