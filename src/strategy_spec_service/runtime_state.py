"""Preserve completed decision clocks across concurrent runtime projections."""

from datetime import datetime, timezone

CURSOR_KEYS = (
    "lastProcessedBarTimestamps",
    "lastSucceededBarTimestamps",
    "lastAttemptedBarTimestamps",
    "lastSeenBarTimestamps",
)


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def retain_runtime_cursors(current, incoming):
    """Only explicit deployment/version/run changes may reset these cursors."""
    result = dict(incoming)
    # Only the row-locked checkpoint writer may replace feature state.
    if "featureCheckpointState" in current:
        result["featureCheckpointState"] = current["featureCheckpointState"]
    else:
        result.pop("featureCheckpointState", None)
    for key in CURSOR_KEYS:
        old = current.get(key) or {}
        merged = dict(result.get(key) or {})
        for subscription, stamp in old.items():
            if subscription not in merged or _time(stamp) > _time(merged[subscription]):
                merged[subscription] = stamp
        if merged:
            result[key] = merged
    cooldowns = dict(result.get("entryCooldowns") or {})
    for symbol, value in (current.get("entryCooldowns") or {}).items():
        if symbol not in cooldowns or _time(value.get("startedAt")) > _time(
            cooldowns[symbol].get("startedAt")
        ):
            cooldowns[symbol] = value
    if cooldowns:
        result["entryCooldowns"] = cooldowns
    if _time(current.get("lastEntrySubmittedAt")) > _time(result.get("lastEntrySubmittedAt")):
        for key in ("lastEntrySubmittedAt", "lastEntrySymbol"):
            if key in current:
                result[key] = current[key]
    for key in ("startupHistoryReadyAt", "lastRuntimeSuccessfulAt"):
        if _time(current.get(key)) > _time(result.get(key)):
            result[key] = current[key]
    old_error = current.get("lastRuntimeRecoverableError") or {}
    error = result.get("lastRuntimeRecoverableError") or {}
    if _time(old_error.get("recordedAt")) > _time(error.get("recordedAt")):
        error = old_error
        result["lastRuntimeRecoverableError"] = old_error
    recovered_at = max(
        _time(result.get("startupHistoryReadyAt")), _time(result.get("lastRuntimeSuccessfulAt"))
    )
    message = str(error.get("message") or "")
    error_at = _time(error.get("recordedAt"))
    # Startup admission follows the Risk callback. A bar evaluation alone
    # cannot prove that a failed registration refresh was subsequently accepted.
    if (message.startswith("startup_history_cache_") and recovered_at > _time(None) and error_at <= recovered_at) or (
        message in {"strategy_spec_runtime_reload_failed (status=503)", "Risk service is not ready"}
        and _time(None) < error_at <= _time(result.get("startupHistoryReadyAt"))
    ):
        result.pop("lastRuntimeRecoverableError", None)
    wait = result.get("inputAlignmentWait") or {}
    trigger = wait.get("trigger") or {}
    completed = (result.get("lastProcessedBarTimestamps") or {}).get(trigger.get("subscriptionId"))
    if completed and trigger.get("timestamp") and _time(completed) >= _time(trigger["timestamp"]):
        result.pop("inputAlignmentWait", None)
    return result
