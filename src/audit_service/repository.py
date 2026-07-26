"""In-memory repository for audit service."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime
from typing import Iterable

from .analysis import detect_issues, format_ai_summary
from .schemas import AuditAiReport, AuditEvent, AuditFunnelResponse, AuditFunnelStage, AuditIssue

_STAGE_ORDER = [
    "infra",
    "broker_connectivity",
    "market_data",
    "strategy",
    "risk",
    "order",
    "performance",
    "news",
]


def _extract_correlation_id(event: AuditEvent) -> str | None:
    correlation = (event.correlation_id or "").strip()
    if correlation:
        return correlation
    params = event.params if isinstance(event.params, dict) else {}
    request_id = params.get("request_id")
    if isinstance(request_id, str):
        token = request_id.strip()
        if token and token != "-":
            return token
    return None


def _extract_upstream_event_id(event: AuditEvent) -> str | None:
    upstream = (event.upstream_event_id or "").strip()
    if upstream:
        return upstream
    params = event.params if isinstance(event.params, dict) else {}
    candidate = params.get("upstream_event_id")
    if isinstance(candidate, str):
        token = candidate.strip()
        if token:
            return token
    return None


def _canonical_stage(stage: str | None) -> str:
    token = (stage or "").strip().lower()
    if token in {"market_data_pipeline", "market_data", "market"}:
        return "market_data"
    if token in {"strategy_pipeline", "strategy"}:
        return "strategy"
    if token in {"risk_pipeline", "risk"}:
        return "risk"
    if token in {"order_pipeline", "order"}:
        return "order"
    if token == "broker":
        return "broker_connectivity"
    if token in _STAGE_ORDER:
        return token
    return "infra"


def _filter_event_snapshot(
    events: tuple[AuditEvent, ...],
    *,
    from_time: datetime | None,
    to_time: datetime | None,
    strategy_id: str | None,
) -> tuple[AuditEvent, ...]:
    return tuple(
        event
        for event in events
        if (from_time is None or event.event_time >= from_time)
        and (to_time is None or event.event_time <= to_time)
        and (strategy_id is None or event.strategy_id == strategy_id)
    )


def _build_funnel_response(
    events: tuple[AuditEvent, ...],
    *,
    from_time: datetime | None,
    to_time: datetime | None,
) -> AuditFunnelResponse:
    stage_total = Counter(event.stage for event in events)
    stage_errors = Counter(event.stage for event in events if event.level.lower() in {"error", "warn"})
    stage_event_totals: dict[str, Counter[str]] = {}
    stage_event_errors: dict[str, Counter[str]] = {}
    for event in events:
        stage = event.stage
        event_name = (event.event_name or "").strip() or "unknown_event"
        stage_event_totals.setdefault(stage, Counter())[event_name] += 1
        if event.level.lower() in {"error", "warn"}:
            stage_event_errors.setdefault(stage, Counter())[event_name] += 1

    stage_models: list[AuditFunnelStage] = []
    previous_total: int | None = None
    for stage in _STAGE_ORDER:
        total = int(stage_total.get(stage, 0))
        errors = int(stage_errors.get(stage, 0))
        conversion = round(total / previous_total, 6) if previous_total and previous_total > 0 else None
        previous_total = total
        event_counter = stage_event_totals.get(stage, Counter())
        event_error_counter = stage_event_errors.get(stage, Counter())
        event_metrics = [
            AuditFunnelStage.EventMetric(
                event_name=event_name,
                total=int(count),
                errors=int(event_error_counter.get(event_name, 0)),
            )
            for event_name, count in event_counter.most_common(8)
        ]
        stage_models.append(
            AuditFunnelStage(
                stage=stage,
                total=total,
                errors=errors,
                conversion_rate=conversion,
                events=event_metrics,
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


def _filter_list_events(
    events: list[AuditEvent],
    *,
    correlation_id: str,
    stage: str | None,
    event_name: str,
    limit: int,
) -> list[AuditEvent]:
    filtered = [
        event
        for event in events
        if (not correlation_id or (event.correlation_id or "").strip() == correlation_id)
        and (stage is None or event.stage == stage)
        and (not event_name or event.event_name == event_name)
    ]
    filtered.sort(key=lambda item: item.event_time)
    return filtered[:limit] if limit > 0 else filtered


def _filter_issue_snapshot(
    issues: list[AuditIssue],
    *,
    status: str | None,
    severity: str | None,
    stage: str | None,
    from_time: datetime | None,
    to_time: datetime | None,
) -> list[AuditIssue]:
    filtered = [
        issue
        for issue in issues
        if (from_time is None or issue.detected_at >= from_time)
        and (to_time is None or issue.detected_at <= to_time)
        and (status is None or issue.status == status)
        and (severity is None or issue.severity == severity)
        and (stage is None or issue.stage == stage)
    ]
    filtered.sort(key=lambda item: item.detected_at, reverse=True)
    return filtered


class AuditRepository:
    def __init__(self, *, retention_limit: int = 200000) -> None:
        self._retention_limit = max(1000, int(retention_limit))
        self._events: list[AuditEvent] = []
        self._issues: dict[str, AuditIssue] = {}
        self._reports: list[AuditAiReport] = []
        self._lock = asyncio.Lock()
        self._event_generation = 0
        self._query_cache: dict[
            tuple[int, datetime | None, datetime | None, str | None],
            tuple[AuditEvent, ...],
        ] = {}
        self._query_tasks: dict[
            tuple[int, datetime | None, datetime | None, str | None],
            asyncio.Task[tuple[AuditEvent, ...]],
        ] = {}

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
                event.stage = _canonical_stage(event.stage)
                event.correlation_id = _extract_correlation_id(event)
                event.upstream_event_id = _extract_upstream_event_id(event)
                if event.event_id in existing_ids:
                    dropped += 1
                    continue
                existing_ids.add(event.event_id)
                new_events.append(event)

            self._events.extend(new_events)
            if len(self._events) > self._retention_limit:
                self._events = self._events[-self._retention_limit :]
            accepted = len(new_events)
            if accepted:
                self._event_generation += 1
                self._query_cache.clear()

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
        events = tuple(
            await self.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)
        )
        return await asyncio.to_thread(
            _build_funnel_response,
            events,
            from_time=from_time,
            to_time=to_time,
        )

    async def query_events(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
    ) -> list[AuditEvent]:
        async with self._lock:
            generation = self._event_generation
            key = (generation, from_time, to_time, strategy_id)
            cached = self._query_cache.get(key)
            if cached is not None:
                return list(cached)
            task = self._query_tasks.get(key)
            if task is None:
                snapshot = tuple(self._events)
                task = asyncio.create_task(
                    asyncio.to_thread(
                        _filter_event_snapshot,
                        snapshot,
                        from_time=from_time,
                        to_time=to_time,
                        strategy_id=strategy_id,
                    )
                )
                self._query_tasks[key] = task

        try:
            result = await task
        finally:
            async with self._lock:
                if self._query_tasks.get(key) is task:
                    self._query_tasks.pop(key, None)

        async with self._lock:
            if generation == self._event_generation:
                self._query_cache[key] = result
                while len(self._query_cache) > 8:
                    self._query_cache.pop(next(iter(self._query_cache)))
        return list(result)

    async def list_events(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
        correlation_id: str | None = None,
        stage: str | None = None,
        event_name: str | None = None,
        event_id: str | None = None,
        upstream_event_id: str | None = None,
        limit: int = 200,
    ) -> list[AuditEvent]:
        correlation = (correlation_id or "").strip()
        event_id_filter = (event_id or "").strip()
        upstream_filter = (upstream_event_id or "").strip()
        if event_id_filter or upstream_filter or correlation.startswith("log-trace:"):
            root_event_id = event_id_filter or upstream_filter
            if not root_event_id and correlation:
                root_event_id = await self._resolve_root_event_id_by_correlation(
                    correlation, strategy_id=strategy_id
                )
            if not root_event_id:
                return []
            chain_events = await self._list_chain_events(
                root_event_id=root_event_id,
                strategy_id=strategy_id,
                limit=limit,
            )
            return chain_events

        events = await self.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)
        stage_filter = _canonical_stage(stage) if stage else None
        event_filter = (event_name or "").strip()
        return await asyncio.to_thread(
            _filter_list_events,
            events,
            correlation_id=correlation,
            stage=stage_filter,
            event_name=event_filter,
            limit=limit,
        )

    async def _resolve_root_event_id_by_correlation(
        self,
        correlation_id: str,
        *,
        strategy_id: str | None,
    ) -> str | None:
        correlation = (correlation_id or "").strip()
        if not correlation:
            return None
        async with self._lock:
            events = list(self._events)
        matched: list[AuditEvent] = []
        for event in events:
            if strategy_id and event.strategy_id != strategy_id:
                continue
            if (event.correlation_id or "").strip() == correlation:
                matched.append(event)
        if not matched:
            return None
        matched.sort(key=lambda item: item.event_time, reverse=True)
        return (matched[0].event_id or "").strip() or None

    async def _list_chain_events(
        self,
        *,
        root_event_id: str,
        strategy_id: str | None,
        limit: int,
    ) -> list[AuditEvent]:
        root_id = (root_event_id or "").strip()
        if not root_id:
            return []
        async with self._lock:
            events = list(self._events)
        event_by_id: dict[str, AuditEvent] = {}
        children: dict[str, list[AuditEvent]] = {}
        for event in events:
            if strategy_id and event.strategy_id != strategy_id:
                continue
            event_id = (event.event_id or "").strip()
            if not event_id:
                continue
            event_by_id[event_id] = event
            upstream_id = (event.upstream_event_id or "").strip()
            if upstream_id:
                children.setdefault(upstream_id, []).append(event)
        root = event_by_id.get(root_id)
        if root is None:
            return []
        visited: set[str] = set()
        chain: list[AuditEvent] = []
        current = root
        while current is not None:
            current_id = (current.event_id or "").strip()
            if not current_id or current_id in visited:
                break
            visited.add(current_id)
            chain.append(current)
            upstream_id = (current.upstream_event_id or "").strip()
            if not upstream_id:
                break
            current = event_by_id.get(upstream_id)
        queue: list[AuditEvent] = [root]
        while queue:
            parent = queue.pop(0)
            parent_id = (parent.event_id or "").strip()
            if not parent_id:
                continue
            for child in children.get(parent_id, []):
                child_id = (child.event_id or "").strip()
                if not child_id or child_id in visited:
                    continue
                visited.add(child_id)
                chain.append(child)
                queue.append(child)
        chain.sort(key=lambda item: item.event_time, reverse=False)
        if limit > 0:
            return chain[:limit]
        return chain

    async def list_issues(
        self,
        *,
        status: str | None,
        severity: str | None,
        stage: str | None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
    ) -> list[AuditIssue]:
        async with self._lock:
            issues = list(self._issues.values())

        return await asyncio.to_thread(
            _filter_issue_snapshot,
            issues,
            status=status,
            severity=severity,
            stage=stage,
            from_time=from_time,
            to_time=to_time,
        )

    async def resolve_issue(self, issue_id: str) -> AuditIssue:
        async with self._lock:
            issue = self._issues.get(issue_id)
            if issue is None:
                raise KeyError(issue_id)
            issue.status = "resolved"
            issue.resolved_at = datetime.utcnow()
            self._issues[issue_id] = issue
            return issue

    async def resolve_all_issues(
        self,
        *,
        status: str | None = "open",
        severity: str | None = None,
        stage: str | None = None,
    ) -> list[AuditIssue]:
        async with self._lock:
            issues = list(self._issues.values())
            resolved: list[AuditIssue] = []
            for issue in issues:
                if status and issue.status != status:
                    continue
                if severity and issue.severity != severity:
                    continue
                if stage and issue.stage != stage:
                    continue
                issue.status = "resolved"
                issue.resolved_at = datetime.utcnow()
                self._issues[issue.id] = issue
                resolved.append(issue)
            return resolved

    async def create_ai_report(
        self,
        *,
        from_time: datetime | None,
        to_time: datetime | None,
        strategy_id: str | None,
        max_events: int,
        summary: str | None = None,
        suggestions: list[str] | None = None,
    ) -> AuditAiReport:
        events = await self.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)
        if len(events) > max_events:
            events = events[-max_events:]
        total_errors = sum(1 for item in events if item.level.lower() in {"error", "warn"})
        open_issues = len([issue for issue in await self.list_issues(status="open", severity=None, stage=None)])
        if not summary or suggestions is None:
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

    async def delete_report(self, report_id: str) -> bool:
        async with self._lock:
            before = len(self._reports)
            self._reports = [item for item in self._reports if item.id != report_id]
            return len(self._reports) != before
