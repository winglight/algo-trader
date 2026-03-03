"""AI analysis facade for audit service."""

from __future__ import annotations

from collections import Counter
from typing import Any

from src.llm import LlmService

from .analysis import format_ai_summary
from .repository import AuditRepository
from .schemas import AuditAiReport, AuditIssue

AUDIT_LLM_MODULE = "audit"


class AuditAiService:
    def __init__(
        self,
        repository: AuditRepository,
        llm_service: LlmService | None,
        *,
        max_events: int = 5000,
    ) -> None:
        self._repository = repository
        self._llm_service = llm_service
        self._max_events = max(100, int(max_events))

    async def analyze(
        self,
        *,
        from_time,
        to_time,
        strategy_id: str | None,
        prompt_id: str | None = None,
    ) -> AuditAiReport:
        events = await self._repository.query_events(
            from_time=from_time, to_time=to_time, strategy_id=strategy_id
        )
        if len(events) > self._max_events:
            events = events[-self._max_events :]
        total_errors = sum(1 for item in events if item.level.lower() in {"error", "warn"})
        open_issues = await self._repository.list_issues(status="open", severity=None, stage=None)
        summary, suggestions = format_ai_summary(
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            total_events=len(events),
            total_errors=total_errors,
            open_issues=len(open_issues),
        )
        if self._llm_service is not None:
            variables = self._build_variables(
                events=events,
                open_issues=open_issues,
                from_time=from_time,
                to_time=to_time,
                strategy_id=strategy_id,
                total_errors=total_errors,
            )
            result = await self._llm_service.run(
                module=AUDIT_LLM_MODULE,
                variables=variables,
                template_id=prompt_id,
            )
            llm_summary, llm_suggestions = self._extract_ai_result(result)
            if llm_summary or llm_suggestions:
                summary = llm_summary or summary
                suggestions = llm_suggestions or suggestions
        return await self._repository.create_ai_report(
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            max_events=self._max_events,
            summary=summary,
            suggestions=suggestions,
        )

    def _build_variables(
        self,
        *,
        events,
        open_issues: list[AuditIssue],
        from_time,
        to_time,
        strategy_id: str | None,
        total_errors: int,
    ) -> dict[str, Any]:
        stage_counts = Counter(item.stage for item in events)
        stage_errors = Counter(
            item.stage for item in events if item.level.lower() in {"error", "warn"}
        )
        error_event_names = Counter(
            item.event_name for item in events if item.level.lower() in {"error", "warn"}
        )
        stage_summary = [
            {"stage": stage, "total": stage_counts[stage], "errors": stage_errors.get(stage, 0)}
            for stage in stage_counts
        ]
        top_error_events = [
            {"event_name": name, "count": count}
            for name, count in error_event_names.most_common(10)
        ]
        issue_samples = [
            {
                "id": issue.id,
                "title": issue.title,
                "stage": issue.stage,
                "severity": issue.severity,
                "status": issue.status,
                "event_id": issue.event_id,
                "detected_at": issue.detected_at.isoformat(),
                "details": issue.details,
            }
            for issue in open_issues[:15]
        ]
        return {
            "from": from_time.isoformat() if from_time else None,
            "to": to_time.isoformat() if to_time else None,
            "strategy_id": strategy_id,
            "total_events": len(events),
            "total_errors": total_errors,
            "open_issues": len(open_issues),
            "stage_summary": stage_summary,
            "top_error_events": top_error_events,
            "issue_samples": issue_samples,
        }

    def _extract_ai_result(self, result) -> tuple[str | None, list[str] | None]:
        if not result.ok:
            return None, None
        payload = result.json_payload
        summary: str | None = None
        suggestions: list[str] | None = None
        if isinstance(payload, dict):
            raw_summary = payload.get("summary")
            if isinstance(raw_summary, str) and raw_summary.strip():
                summary = raw_summary.strip()
            raw_suggestions = payload.get("suggestions")
            if isinstance(raw_suggestions, list):
                normalized = [str(item).strip() for item in raw_suggestions if str(item).strip()]
                if normalized:
                    suggestions = normalized
        if not summary and isinstance(result.text, str) and result.text.strip():
            summary = result.text.strip()
        return summary, suggestions
