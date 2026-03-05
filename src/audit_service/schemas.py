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
    upstream_event_id: str | None = None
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
    class EventMetric(BaseModel):
        event_name: str
        total: int
        errors: int

    stage: str
    total: int
    errors: int
    conversion_rate: float | None = None
    events: list[EventMetric] = Field(default_factory=list)


class AuditFunnelResponse(BaseModel):
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    total_events: int
    stages: list[AuditFunnelStage]


class AuditStageRouteMetric(BaseModel):
    service: str
    route: str
    total: int


class AuditSubscriptionFanout(BaseModel):
    available: bool
    strategy_count: int = 0
    unique_symbol_count: int = 0
    subscription_links: int = 0
    avg_strategies_per_symbol: float | None = None
    max_symbol: str | None = None
    max_symbol_strategies: int = 0
    detail: str | None = None


class AuditFunnelExplainResponse(BaseModel):
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    strategy_total: int
    market_data_total: int
    strategy_vs_market_ratio: float | None = None
    strategy_unique_routes: int = 0
    market_data_unique_routes: int = 0
    strategy_top_routes: list[AuditStageRouteMetric] = Field(default_factory=list)
    market_data_top_routes: list[AuditStageRouteMetric] = Field(default_factory=list)
    subscription_fanout: AuditSubscriptionFanout | None = None
    insight: str | None = None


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


class AuditIssueBulkResolveResponse(BaseModel):
    items: list[AuditIssue] = Field(default_factory=list)
    total: int = 0


class AuditEventListResponse(BaseModel):
    items: list[AuditEvent] = Field(default_factory=list)
    total: int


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


class AuditAiReportDeleteResponse(BaseModel):
    deleted: bool


class AuditAiPromptTemplate(BaseModel):
    id: str
    name: str
    template: str
    description: str | None = None
    output_schema_hint: str | None = None
    enabled: bool = True
    updated_at: str | None = Field(default=None, alias="updatedAt")


class AuditAiPromptTemplateListResponse(BaseModel):
    templates: list[AuditAiPromptTemplate] = Field(default_factory=list)
    updated_at: str | None = None


class AuditAiPromptTemplateUpdateRequest(BaseModel):
    templates: list[AuditAiPromptTemplate] = Field(default_factory=list)


class AuditAiLogEntry(BaseModel):
    id: str
    timestamp: datetime
    module: str
    template_id: str | None = None
    status: str
    duration_ms: float | None = None
    request_payload: dict[str, Any] | None = None
    response_payload: dict[str, Any] | None = None
    error: str | None = None
    model: str | None = None
    request_id: str | None = None


class AuditAiLogsResponse(BaseModel):
    items: list[AuditAiLogEntry] = Field(default_factory=list)
    total: int
    day: str | None = None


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
    recent_forward_failures: list[dict[str, Any]] = Field(default_factory=list)
    detail: str | None = None


class AuditToolDefinition(BaseModel):
    id: str
    title: str
    description: str
    category: str = "diagnostics"
    default_params: dict[str, Any] = Field(default_factory=dict)


class AuditToolListResponse(BaseModel):
    items: list[AuditToolDefinition] = Field(default_factory=list)
    total: int = 0


class AuditToolRunRequest(BaseModel):
    tool_id: str = Field(..., min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class AuditToolRunResponse(BaseModel):
    tool_id: str
    status: str
    success: bool
    started_at: datetime
    finished_at: datetime
    summary: str
    output_lines: list[str] = Field(default_factory=list)
    result: dict[str, Any] = Field(default_factory=dict)


class AuditCounterfactualJobCreateRequest(BaseModel):
    from_time: datetime | None = Field(default=None, alias="from")
    to_time: datetime | None = Field(default=None, alias="to")
    strategy_id: str | None = None
    symbol: str | None = None
    limit: int = Field(default=200, ge=1, le=5000)
    scenario: str = "default"


class AuditCounterfactualJobSummary(BaseModel):
    job_id: str
    status: str
    scenario: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    requested_by: str | None = None
    rows_count: int = 0
    error: str | None = None


class AuditCounterfactualJobResult(BaseModel):
    job: AuditCounterfactualJobSummary
    summary: dict[str, Any] = Field(default_factory=dict)
    items: list[dict[str, Any]] = Field(default_factory=list)
