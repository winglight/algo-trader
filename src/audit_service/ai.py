"""AI analysis facade for audit service."""

from __future__ import annotations

from collections import Counter
import json
from typing import Any, Mapping

import httpx

from .repository import AuditRepository
from .schemas import AuditAiReport, AuditIssue

AUDIT_LLM_MODULE = "audit"


class AuditAiService:
    def __init__(
        self,
        repository: AuditRepository,
        api_base_url: str | None,
        api_auth_token: str | None,
        *,
        max_events: int = 5000,
        timeout_seconds: float = 120.0,
    ) -> None:
        self._repository = repository
        self._api_base_url = api_base_url
        self._api_auth_token = api_auth_token
        self._max_events = max(100, int(max_events))
        self._timeout_seconds = max(1.0, float(timeout_seconds))

    async def analyze(
        self,
        *,
        from_time,
        to_time,
        strategy_id: str | None,
        prompt_id: str | None = None,
    ) -> AuditAiReport:
        target_url = self._resolve_llm_api_url()
        events = await self._repository.query_events(
            from_time=from_time, to_time=to_time, strategy_id=strategy_id
        )
        if len(events) > self._max_events:
            events = events[-self._max_events :]
        total_errors = sum(1 for item in events if item.level.lower() in {"error", "warn"})
        open_issues = await self._repository.list_issues(status="open", severity=None, stage=None)
        variables = self._build_variables(
            events=events,
            open_issues=open_issues,
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            total_errors=total_errors,
        )
        result_payload = await self._run_llm_request(
            target_url,
            {
                "module": AUDIT_LLM_MODULE,
                "template_id": prompt_id,
                "variables": variables,
            },
        )
        if not isinstance(result_payload, Mapping):
            raise RuntimeError("LLM request returned invalid payload")
        if not bool(result_payload.get("ok")):
            raise RuntimeError(str(result_payload.get("error") or "LLM request failed"))
        llm_summary, llm_suggestions = self._extract_ai_result(result_payload)
        if not llm_summary and not llm_suggestions:
            raise ValueError("LLM response is empty")
        return await self._repository.create_ai_report(
            from_time=from_time,
            to_time=to_time,
            strategy_id=strategy_id,
            max_events=self._max_events,
            summary=llm_summary,
            suggestions=llm_suggestions or [],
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
        analysis = {
            "stageSummary": stage_summary,
            "topErrorEvents": top_error_events,
            "issueSamples": issue_samples,
        }
        return {
            "from": from_time.isoformat() if from_time else None,
            "to": to_time.isoformat() if to_time else None,
            "strategy_id": strategy_id,
            "total_events": len(events),
            "total_errors": total_errors,
            "open_issues": len(open_issues),
            "files": [
                {
                    "name": "audit_analysis.json",
                    "mime_type": "application/json",
                    "content": json.dumps(analysis, ensure_ascii=False, separators=(",", ":"), default=str),
                }
            ],
        }

    def _extract_ai_result(self, result: Mapping[str, Any]) -> tuple[str | None, list[str] | None]:
        if not bool(result.get("ok")):
            return None, None
        payload = result.get("json")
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
        text_value = result.get("text")
        if not summary and isinstance(text_value, str) and text_value.strip():
            summary = text_value.strip()
        return summary, suggestions

    def _resolve_llm_api_url(self) -> str:
        base = str(self._api_base_url or "").strip().rstrip("/")
        if not base:
            raise RuntimeError("LLM API base URL is not configured")
        return f"{base}/llm/run"

    async def _run_llm_request(self, url: str, payload: dict[str, Any]) -> Mapping[str, Any]:
        headers: dict[str, str] = {}
        authorization = self._resolve_authorization_header(self._api_auth_token)
        if authorization:
            headers["Authorization"] = authorization
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            response = await client.post(url, json=payload, headers=headers or None)
        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, Mapping):
                    detail = str(body.get("detail") or body.get("error") or "").strip()
            except Exception:
                detail = ""
            if not detail:
                detail = response.text.strip()
            raise RuntimeError(detail or f"LLM API request failed ({response.status_code})")
        body = response.json()
        if isinstance(body, Mapping):
            return body
        return {}

    @staticmethod
    def _resolve_authorization_header(token: str | None) -> str | None:
        raw = str(token or "").strip()
        if not raw:
            return None
        parts = raw.split(" ", 1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            return f"{parts[0].strip()} {parts[1].strip()}"
        return f"Bearer {raw}"
