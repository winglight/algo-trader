"""In-memory repository for audit service."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Iterable

from .analysis import detect_issues
from .schemas import AuditEvent, AuditFunnelResponse, AuditFunnelStage, AuditIssue, AuditIssueGroup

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


def _prepare_ingest(events: list[AuditEvent]) -> list[AuditIssue]:
    for event in events:
        event.stage = _canonical_stage(event.stage)
        event.correlation_id = _extract_correlation_id(event)
        event.upstream_event_id = _extract_upstream_event_id(event)
    return detect_issues(events)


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


def _issue_signature(issue: AuditIssue) -> str:
    signature = issue.details.get("signature")
    return signature if isinstance(signature, str) and signature else f"{issue.stage}|{issue.severity}|{issue.title}"


def _group_issues(issues: list[AuditIssue]) -> list[AuditIssueGroup]:
    grouped: dict[str, list[AuditIssue]] = {}
    for issue in issues:
        grouped.setdefault(_issue_signature(issue), []).append(issue)
    groups = []
    for signature, members in grouped.items():
        # A compact review identity covers every member without returning its
        # payload. New arrivals or any status change invalidate a pending Done.
        identity = json.dumps(sorted((item.id, item.status) for item in members), separators=(",", ":"))
        groups.append(AuditIssueGroup(
            signature=signature,
            count=len(members),
            open_count=sum(item.status == "open" for item in members),
            latest=members[0],
            group_hash=hashlib.sha256(identity.encode()).hexdigest(),
        ))
    return groups


class AuditGroupChanged(ValueError):
    """The reviewed group no longer matches the current native anomalies."""


def _filter_issue_snapshot(
    issues: list[AuditIssue],
    *,
    status: str | None,
    severity: str | None,
    stage: str | None,
    from_time: datetime | None,
    to_time: datetime | None,
    strategy_id: str | None = None,
    correlation_id: str | None = None,
    signature: str | None = None,
) -> list[AuditIssue]:
    filtered = [
        issue
        for issue in issues
        if (from_time is None or issue.detected_at >= from_time)
        and (to_time is None or issue.detected_at <= to_time)
        and (status is None or issue.status == status)
        and (severity is None or issue.severity == severity)
        and (stage is None or issue.stage == stage)
        and (strategy_id is None or issue.details.get('strategy_id') == strategy_id)
        and (correlation_id is None or issue.details.get('correlation_id') == correlation_id)
        and (signature is None or _issue_signature(issue) == signature)
    ]
    filtered.sort(key=lambda item: (item.detected_at, item.id), reverse=True)
    return filtered


class AuditRepository:
    def __init__(self, *, retention_limit: int = 200000) -> None:
        self._retention_limit = max(1000, int(retention_limit))
        self._events: list[AuditEvent] = []
        self._event_ids: set[str] = set()
        self._issues: dict[str, AuditIssue] = {}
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

        # Classification can inspect large log payloads. Do it before taking
        # the repository lock so ingest never stalls dashboard/health traffic.
        issues = await asyncio.to_thread(_prepare_ingest, event_list)

        async with self._lock:
            existing_ids = self._event_ids
            new_events: list[AuditEvent] = []
            for event in event_list:
                if event.event_id in existing_ids:
                    dropped += 1
                    continue
                existing_ids.add(event.event_id)
                new_events.append(event)

            self._events.extend(new_events)
            if len(self._events) > self._retention_limit:
                for event in self._events[:-self._retention_limit]:
                    existing_ids.discard(event.event_id)
                self._events = self._events[-self._retention_limit :]
            accepted = len(new_events)
            if accepted:
                self._event_generation += 1
                self._query_cache.clear()

            accepted_ids = {event.event_id for event in new_events}
            for issue in issues:
                if issue.event_id not in accepted_ids or issue.id in self._issues:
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

    async def list_issue_groups(self, **filters) -> list[AuditIssueGroup]:
        # Freeze mutable status while holding the same lock as Done, so a
        # returned hash and representative describe one consistent snapshot.
        async with self._lock:
            snapshot = await asyncio.to_thread(
                lambda: [issue.model_copy() for issue in self._issues.values()]
            )
        issues = await asyncio.to_thread(_filter_issue_snapshot, snapshot, **filters)
        return await asyncio.to_thread(_group_issues, issues)

    async def resolve_issue_group(
        self, *, signature: str, expected_group_hash: str, **filters
    ) -> tuple[AuditIssueGroup, int]:
        async with self._lock:
            issues = await asyncio.to_thread(
                _filter_issue_snapshot, list(self._issues.values()), signature=signature, **filters
            )
            groups = await asyncio.to_thread(_group_issues, issues)
            if not groups or groups[0].group_hash != expected_group_hash:
                raise AuditGroupChanged(signature)
            resolved_count = 0
            resolved_at = datetime.now(timezone.utc)
            for issue in issues:
                if issue.status == "open":
                    issue.status = "resolved"
                    issue.resolved_at = resolved_at
                    resolved_count += 1
            group = (await asyncio.to_thread(_group_issues, issues))[0]
            return group, resolved_count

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
