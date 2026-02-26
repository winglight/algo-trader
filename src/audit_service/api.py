"""API routes for audit service."""

from __future__ import annotations

from datetime import datetime, timezone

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
    AuditIssueListResponse,
    AuditIssueResolveResponse,
)

router = APIRouter(tags=["audit"])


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
