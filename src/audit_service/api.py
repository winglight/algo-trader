"""API routes for audit service."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib import request as urllib_request

from fastapi import APIRouter, HTTPException, Query, Request, status

from .ai import AuditAiService
from .repository import AuditRepository
from .schemas import (
    AuditAiAnalyzeRequest,
    AuditAiReport,
    AuditAiReportsResponse,
    AuditFunnelResponse,
    AuditIngestRequest,
    AuditIngestResponse,
    AuditCollectorStatsResponse,
    AuditIssueListResponse,
    AuditIssueResolveResponse,
)

router = APIRouter(tags=["audit"])


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(float(text))
        except ValueError:
            return default
    return default


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return None


def _fetch_json(url: str, timeout_seconds: float) -> Mapping[str, Any]:
    request = urllib_request.Request(url, method="GET")
    with urllib_request.urlopen(request, timeout=max(0.1, float(timeout_seconds))) as response:
        status_code = int(getattr(response, "status", response.getcode()))
        payload = response.read()
    if status_code >= 400:
        raise RuntimeError(f"collector http status={status_code}")
    decoded = json.loads(payload.decode("utf-8")) if payload else {}
    if not isinstance(decoded, Mapping):
        raise RuntimeError("collector response must be an object")
    return decoded


def _get_repository(request: Request) -> AuditRepository:
    repository = getattr(request.app.state, "audit_repository", None)
    if repository is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Audit repository unavailable")
    return repository


def _get_ai_service(request: Request) -> AuditAiService:
    service = getattr(request.app.state, "audit_ai_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Audit AI service unavailable")
    return service


@router.post("/audit/events/ingest", response_model=AuditIngestResponse)
async def ingest_events(payload: AuditIngestRequest, request: Request) -> AuditIngestResponse:
    repository = _get_repository(request)
    accepted, dropped, issues_detected = await repository.ingest(payload.events)
    return AuditIngestResponse(accepted=accepted, dropped=dropped, issues_detected=issues_detected)


@router.get("/audit/funnel", response_model=AuditFunnelResponse)
async def get_funnel(
    request: Request,
    from_time: datetime | None = Query(None, alias="from"),
    to_time: datetime | None = Query(None, alias="to"),
    strategy_id: str | None = Query(None),
) -> AuditFunnelResponse:
    repository = _get_repository(request)
    return await repository.build_funnel(from_time=from_time, to_time=to_time, strategy_id=strategy_id)


@router.get("/audit/issues", response_model=AuditIssueListResponse)
async def list_issues(
    request: Request,
    status_filter: str | None = Query(None, alias="status"),
    severity: str | None = Query(None),
    stage: str | None = Query(None),
) -> AuditIssueListResponse:
    repository = _get_repository(request)
    items = await repository.list_issues(status=status_filter, severity=severity, stage=stage)
    return AuditIssueListResponse(items=items, total=len(items))


@router.post("/audit/issues/{issue_id}/resolve", response_model=AuditIssueResolveResponse)
async def resolve_issue(issue_id: str, request: Request) -> AuditIssueResolveResponse:
    repository = _get_repository(request)
    try:
        issue = await repository.resolve_issue(issue_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found") from exc
    return AuditIssueResolveResponse(issue=issue)


@router.post("/audit/ai/analyze", response_model=AuditAiReport)
async def analyze(payload: AuditAiAnalyzeRequest, request: Request) -> AuditAiReport:
    ai_service = _get_ai_service(request)
    return await ai_service.analyze(
        from_time=payload.from_time,
        to_time=payload.to_time,
        strategy_id=payload.strategy_id,
    )


@router.get("/audit/ai/reports", response_model=AuditAiReportsResponse)
async def list_reports(request: Request) -> AuditAiReportsResponse:
    repository = _get_repository(request)
    items = await repository.list_reports()
    return AuditAiReportsResponse(items=items, total=len(items))


@router.get("/audit/collector/stats", response_model=AuditCollectorStatsResponse)
async def get_collector_stats(request: Request) -> AuditCollectorStatsResponse:
    collector_url = str(getattr(request.app.state, "audit_collector_url", "") or "").strip()
    timeout_seconds = getattr(request.app.state, "audit_collector_timeout_seconds", 2.0)
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 2.0
    timeout = max(0.1, timeout)

    if not collector_url:
        return AuditCollectorStatsResponse(
            available=False,
            collector_url=None,
            detail="AUDIT_COLLECTOR_URL is not configured",
        )

    base = collector_url.rstrip("/")
    stats_url = f"{base}/watchdog/collect/stats"
    health_url = f"{base}/watchdog/collect/healthz"

    try:
        stats_payload, health_payload = await asyncio.gather(
            asyncio.to_thread(_fetch_json, stats_url, timeout),
            asyncio.to_thread(_fetch_json, health_url, timeout),
        )
    except Exception as exc:
        return AuditCollectorStatsResponse(
            available=False,
            collector_url=base,
            detail=str(exc),
        )

    return AuditCollectorStatsResponse(
        available=True,
        collector_url=base,
        request_count=_coerce_int(stats_payload.get("request_count")),
        accepted=_coerce_int(stats_payload.get("accepted")),
        dropped=_coerce_int(stats_payload.get("dropped")),
        forwarded=_coerce_int(stats_payload.get("forwarded")),
        forward_failures=_coerce_int(stats_payload.get("forward_failures")),
        queue_size=_coerce_int(stats_payload.get("queue_size")),
        restored=_coerce_int(stats_payload.get("restored")),
        last_forward_at=str(stats_payload.get("last_forward_at") or "") or None,
        collector_enabled=_coerce_bool(health_payload.get("collector_enabled")),
        audit_ingest_url=str(stats_payload.get("audit_ingest_url") or "") or None,
        detail=None,
    )


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    repository = getattr(request.app.state, "audit_repository", None)
    ai_service = getattr(request.app.state, "audit_ai_service", None)
    dependencies = {
        "repository": repository is not None,
        "ai": ai_service is not None,
    }
    return {
        "status": "ok" if all(dependencies.values()) else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }
