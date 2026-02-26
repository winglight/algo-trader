"""Pydantic schemas for audit service APIs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AuditEvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    event_id: str = Field(..., min_length=1)
    event_name: str = Field(..., min_length=1)
    event_time: datetime
    service: str = Field(..., min_length=1)
    stage: str = Field(..., min_length=1)
    level: str = Field(default="info")
    correlation_id: str | None = None
    strategy_id: str | None = None
    symbols: list[str] = Field(default_factory=list)
    client_id: str | None = None
    session_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class AuditIngestRequest(BaseModel):
    events: list[AuditEvent] = Field(default_factory=list)


class AuditIngestResponse(BaseModel):
    accepted: int
    dropped: int
    issues_detected: int


class AuditFunnelStage(BaseModel):
    stage: str
    total: int
    errors: int
    conversion_rate: float | None = None


class AuditFunnelResponse(BaseModel):
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    total_events: int
    stages: list[AuditFunnelStage]


class AuditIssue(BaseModel):
    id: str
    detected_at: datetime
    stage: str
    severity: str
    title: str
    status: str
    event_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    resolved_at: datetime | None = None


class AuditIssueListResponse(BaseModel):
    items: list[AuditIssue] = Field(default_factory=list)
    total: int


class AuditIssueResolveResponse(BaseModel):
    issue: AuditIssue


class AuditAiAnalyzeRequest(BaseModel):
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    strategy_id: str | None = None
    prompt_id: str | None = None


class AuditAiReport(BaseModel):
    id: str
    created_at: datetime
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    strategy_id: str | None = None
    summary: str
    suggestions: list[str] = Field(default_factory=list)


class AuditAiReportsResponse(BaseModel):
    items: list[AuditAiReport] = Field(default_factory=list)
    total: int


class AuditCollectorStatsResponse(BaseModel):
    available: bool
    collector_url: str | None = None
    request_count: int = 0
    accepted: int = 0
    dropped: int = 0
    forwarded: int = 0
    forward_failures: int = 0
    queue_size: int = 0
    restored: int = 0
    last_forward_at: str | None = None
    collector_enabled: bool | None = None
    audit_ingest_url: str | None = None
    detail: str | None = None
