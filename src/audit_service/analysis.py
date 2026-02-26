"""Event analysis helpers for audit service."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

from .schemas import AuditEvent, AuditIssue


def detect_issues(events: Iterable[AuditEvent]) -> list[AuditIssue]:
    issues: list[AuditIssue] = []
    for event in events:
        if event.level.lower() not in {"error", "warn"}:
            continue
        severity = "high" if event.level.lower() == "error" else "medium"
        title = f"{event.service}::{event.event_name}"
        issue = AuditIssue(
            id=f"issue:{event.event_id}",
            detected_at=event.event_time,
            stage=event.stage,
            severity=severity,
            title=title,
            status="open",
            event_id=event.event_id,
            details={
                "service": event.service,
                "level": event.level,
                "params": dict(event.params),
            },
        )
        issues.append(issue)
    return issues


def format_ai_summary(
    *,
    from_time: datetime | None,
    to_time: datetime | None,
    strategy_id: str | None,
    total_events: int,
    total_errors: int,
    open_issues: int,
) -> tuple[str, list[str]]:
    parts = [
        f"events={total_events}",
        f"errors={total_errors}",
        f"open_issues={open_issues}",
    ]
    if strategy_id:
        parts.append(f"strategy={strategy_id}")
    if from_time:
        parts.append(f"from={from_time.isoformat()}")
    if to_time:
        parts.append(f"to={to_time.isoformat()}")

    summary = "Audit analysis: " + ", ".join(parts)
    suggestions = [
        "Prioritize high-severity order/risk errors with repeated correlation_id.",
        "Review market_data->strategy conversion for missing-stream spikes.",
        "Track post-fix error-rate trend over 24h windows.",
    ]
    return summary, suggestions
