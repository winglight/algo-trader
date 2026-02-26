"""In-memory repository for audit service."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime
from typing import Iterable

from .analysis import detect_issues, format_ai_summary
from .schemas import AuditAiReport, AuditEvent, AuditFunnelResponse, AuditFunnelStage, AuditIssue


class AuditRepository:
    def __init__(self, *, retention_limit: int = 200000) -> None:
        self._retention_limit = max(1000, int(retention_limit))
        self._events: list[AuditEvent] = []
        self._issues: dict[str, AuditIssue] = {}
        self._reports: list[AuditAiReport] = []
        self._lock = asyncio.Lock()

    async def ingest(self, events: Iterable[AuditEvent]) -> tuple[int, int, int]:
        accepted = 0
        dropped = 0
        detected_count = 0
        event_list = list(events)
        if not event_list:
            return accepted, dropped, detected_count

        async with self._lock:
            existing_ids = {event.event_id for event in self._events}
            new_events: list[AuditEvent] = []
            for event in event_list:
                if event.event_id in existing_ids:
                    dropped += 1
                    continue
                existing_ids.add(event.event_id)
                new_events.append(event)

            self._events.extend(new_events)
            if len(self._events) > self._retention_limit:
                self._events = self._events[-self._retention_limit :]
            accepted = len(new_events)

            issues = detect_issues(new_events)
            for issue in issues:
                if issue.id in self._issues:
                    continue
                self._issues[issue.id] = issue
                detected_count += 1

        return accepted, dropped, detected_count

    async def build_funnel(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
    ) -> AuditFunnelResponse:
        events = await self.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)
        stage_total = Counter(event.stage for event in events)
        stage_errors = Counter(event.stage for event in events if event.level.lower() in {"error", "warn"})

        ordered_stages = [
            "infra",
            "market_data",
            "strategy",
            "risk",
            "order",
            "performance",
            "news",
        ]
        stage_models: list[AuditFunnelStage] = []
        previous_total: int | None = None
        for stage in ordered_stages:
            total = int(stage_total.get(stage, 0))
            errors = int(stage_errors.get(stage, 0))
            conversion: float | None = None
            if previous_total and previous_total > 0:
                conversion = round(total / previous_total, 6)
            previous_total = total
            stage_models.append(
                AuditFunnelStage(
                    stage=stage,
                    total=total,
                    errors=errors,
                    conversion_rate=conversion,
                )
            )

        return AuditFunnelResponse(
            **{
                "from": from_time,
                "to": to_time,
                "total_events": len(events),
                "stages": stage_models,
            }
        )

    async def query_events(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
    ) -> list[AuditEvent]:
        async with self._lock:
            events = list(self._events)

        filtered: list[AuditEvent] = []
        for event in events:
            if from_time and event.event_time < from_time:
                continue
            if to_time and event.event_time > to_time:
                continue
            if strategy_id and event.strategy_id != strategy_id:
                continue
            filtered.append(event)
        return filtered

    async def list_issues(
        self,
        *,
        status: str | None,
        severity: str | None,
        stage: str | None,
    ) -> list[AuditIssue]:
        async with self._lock:
            issues = list(self._issues.values())

        filtered: list[AuditIssue] = []
        for issue in issues:
            if status and issue.status != status:
                continue
            if severity and issue.severity != severity:
                continue
            if stage and issue.stage != stage:
                continue
            filtered.append(issue)

        filtered.sort(key=lambda item: item.detected_at, reverse=True)
        return filtered

    async def resolve_issue(self, issue_id: str) -> AuditIssue:
        async with self._lock:
            issue = self._issues.get(issue_id)
            if issue is None:
                raise KeyError(issue_id)
            issue.status = "resolved"
            issue.resolved_at = datetime.utcnow()
            self._issues[issue_id] = issue
            return issue

    async def create_ai_report(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
        max_events: int,
    ) -> AuditAiReport:
        events = await self.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)
        if len(events) > max_events:
            events = events[-max_events:]
        total_errors = sum(1 for item in events if item.level.lower() in {"error", "warn"})
        open_issues = len([issue for issue in await self.list_issues(status="open", severity=None, stage=None)])
        summary, suggestions = format_ai_summary(
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            total_events=len(events),
            total_errors=total_errors,
            open_issues=open_issues,
        )

        report = AuditAiReport(
            id=f"report:{uuid.uuid4().hex[:12]}",
            created_at=datetime.utcnow(),
            **{
                "from": from_time,
                "to": to_time,
                "strategy_id": strategy_id,
                "summary": summary,
                "suggestions": suggestions,
            },
        )
        async with self._lock:
            self._reports.append(report)
        return report

    async def list_reports(self) -> list[AuditAiReport]:
        async with self._lock:
            reports = list(self._reports)
        reports.sort(key=lambda item: item.created_at, reverse=True)
        return reports
