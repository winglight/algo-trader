"""Schemas for Strategy Studio research automation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .schemas import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowValidationIssue


def default_research_source_urls() -> dict[str, list[str]]:
    return {
        "github": ["https://github.com/search?q=trading+strategy+language%3APython&type=repositories&s=updated&o=desc"],
        "youtube": ["https://www.youtube.com/results?search_query=trading+strategy+indicator"],
        "reddit": ["https://www.reddit.com/r/algotrading/.rss"],
        "tradingview": ["https://www.tradingview.com/scripts/?script_type=indicators"],
    }


class StudioResearchDedupSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    enabled: bool = True
    title_similarity_threshold: float = Field(default=0.86, alias="titleSimilarityThreshold")
    content_hash_enabled: bool = Field(default=True, alias="contentHashEnabled")


class StudioResearchLlmSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    enabled: bool = True
    summary_template_id: str = Field(default="strategy-research-summary-default", alias="summaryTemplateId")
    evaluation_template_id: str = Field(default="strategy-research-evaluation-default", alias="evaluationTemplateId")
    workflow_template_id: str = Field(default="strategy-research-workflow-default", alias="workflowTemplateId")


class StudioResearchThresholdSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    reject_below: float = Field(default=40, alias="rejectBelow")
    watch_below: float = Field(default=60, alias="watchBelow")
    review_below: float = Field(default=75, alias="reviewBelow")


class StudioResearchSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    collect_enabled: bool = Field(default=False, alias="collectEnabled")
    allowed_sources: list[str] = Field(
        default_factory=lambda: ["manual", "github", "youtube", "reddit", "tradingview"],
        alias="allowedSources",
    )
    manual_entry_auto_evaluate: bool = Field(default=True, alias="manualEntryAutoEvaluate")
    collect_cron: str = Field(default="0 8 * * *", alias="collectCron")
    max_sources_per_run: int = Field(default=100, alias="maxSourcesPerRun")
    source_urls: dict[str, list[str]] = Field(default_factory=default_research_source_urls, alias="sourceUrls")
    dedup: StudioResearchDedupSettings = Field(default_factory=StudioResearchDedupSettings)
    llm: StudioResearchLlmSettings = Field(default_factory=StudioResearchLlmSettings)
    thresholds: StudioResearchThresholdSettings = Field(default_factory=StudioResearchThresholdSettings)
    research_daily_report_enabled: bool = Field(default=True, alias="researchDailyReportEnabled")


class StudioResearchManualSourceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str | None = None
    description: str
    content_format: Literal["text", "markdown"] = Field(default="text", alias="contentFormat")
    source_url: str | None = Field(default=None, alias="sourceUrl")
    author: str | None = None
    symbols_mentioned: list[str] = Field(default_factory=list, alias="symbolsMentioned")
    timeframes_mentioned: list[str] = Field(default_factory=list, alias="timeframesMentioned")
    tags: list[str] = Field(default_factory=list)
    rights_status: str = Field(default="user_provided", alias="rightsStatus")
    note: str | None = None


class StudioResearchInputRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    content: str


class StudioResearchCollectRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_types: list[str] | None = Field(default=None, alias="sourceTypes")
    max_sources: int | None = Field(default=None, alias="maxSources")
    source_urls: dict[str, list[str]] = Field(default_factory=dict, alias="sourceUrls")


class StudioResearchCollectRunItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source_type: str = Field(alias="sourceType")
    url: str | None = None
    title: str | None = None
    text_summary: str | None = Field(default=None, alias="textSummary")
    source_id: str | None = Field(default=None, alias="sourceId")
    status: str
    error: str | None = None


class StudioResearchCollectRunSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    status: str
    task_type: str | None = Field(default=None, alias="taskType")
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    sources_requested: list[str] = Field(default_factory=list, alias="sourcesRequested")
    total_found: int = Field(default=0, alias="totalFound")
    total_created: int = Field(default=0, alias="totalCreated")
    total_duplicates: int = Field(default=0, alias="totalDuplicates")
    total_failed: int = Field(default=0, alias="totalFailed")
    items: list[StudioResearchCollectRunItem] = Field(default_factory=list)
    logs: list[str] = Field(default_factory=list)


class StudioResearchCollectRunResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run: StudioResearchCollectRunSummary


class StudioResearchCollectRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StudioResearchCollectRunSummary]
    total: int


class StudioResearchRunHistoryItem(BaseModel):
    """Safe, display-oriented projection of a research background task."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    status: str
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    task_type: str = Field(alias="taskType")
    task_label: str = Field(alias="taskLabel")
    target_summary: str = Field(alias="targetSummary")
    target_count: int = Field(default=0, alias="targetCount")
    progress_summary: str = Field(alias="progressSummary")
    collect_run: StudioResearchCollectRunSummary | None = Field(default=None, alias="collectRun")


class StudioResearchRunHistoryListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StudioResearchRunHistoryItem]
    total: int


class StudioResearchBatchRunSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    tenant_id: str | None = Field(default=None, alias="tenantId")
    user_id: str | None = Field(default=None, alias="userId")
    status: str
    started_at: str | None = Field(default=None, alias="startedAt")
    resumed_at: str | None = Field(default=None, alias="resumedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    initial: dict[str, Any] = Field(default_factory=dict)
    totals: dict[str, Any] = Field(default_factory=dict)
    evaluation_results: list[dict[str, Any]] = Field(default_factory=list, alias="evaluationResults")
    errors: list[dict[str, Any]] = Field(default_factory=list)
    logs: list[str] = Field(default_factory=list)
    llm_paused_until: str | None = Field(default=None, alias="llmPausedUntil")
    current_source_id: str | None = Field(default=None, alias="currentSourceId")
    current_source_title: str | None = Field(default=None, alias="currentSourceTitle")


class StudioResearchBatchRunResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run: StudioResearchBatchRunSummary


class StudioResearchBatchRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StudioResearchBatchRunSummary]
    total: int


class StudioResearchBatchSnapshotResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    status: str = "ready"
    initial: dict[str, Any] = Field(default_factory=dict)
    totals: dict[str, Any] = Field(default_factory=dict)


class StudioResearchSourceSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    source_id: str = Field(alias="sourceId")
    source_type: str = Field(alias="sourceType")
    title: str
    url: str | None = None
    author: str | None = None
    collected_at: str | None = Field(default=None, alias="collectedAt")
    symbols_mentioned: list[str] = Field(default_factory=list, alias="symbolsMentioned")
    timeframes_mentioned: list[str] = Field(default_factory=list, alias="timeframesMentioned")
    rights_status: str = Field(alias="rightsStatus")
    processing_status: str = Field(alias="processingStatus")
    duplicate_of_source_id: str | None = Field(default=None, alias="duplicateOfSourceId")
    latest_evaluation: dict[str, Any] | None = Field(default=None, alias="latestEvaluation")
    latest_action: dict[str, Any] | None = Field(default=None, alias="latestAction")
    source: dict[str, Any] = Field(default_factory=dict)


class StudioResearchSourceListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StudioResearchSourceSummary]
    total: int
    page: int = 1
    page_size: int = Field(default=50, alias="pageSize")


class StudioResearchSourceResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source: StudioResearchSourceSummary


class StudioResearchSourceBatchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    sources: list[StudioResearchSourceSummary]


class StudioResearchActionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action_type: Literal[
        "reject",
        "watch",
        "unwatch",
        "review",
        "mark_duplicate",
        "link_strategy",
        "add_note",
        "manual_input",
    ] = Field(alias="actionType")
    note: str | None = None
    duplicate_of_source_id: str | None = Field(default=None, alias="duplicateOfSourceId")
    linked_strategy_id: str | None = Field(default=None, alias="linkedStrategyId")
    linked_workflow_id: str | None = Field(default=None, alias="linkedWorkflowId")
    metadata: dict[str, Any] = Field(default_factory=dict)


class StudioResearchActionResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: dict[str, Any]
    source: StudioResearchSourceSummary


class StudioResearchSourceNotesRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    notes: str = ""


class StudioResearchEvaluationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    source_id: str = Field(alias="sourceId")
    status: str | None = None
    source: StudioResearchSourceSummary | None = None
    evaluation: dict[str, Any] | None = None
    error: str | None = None
    llm_log_id: str | None = Field(default=None, alias="llmLogId")


class StudioResearchGenerateSubtitlesResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    status: str | None = None
    source: StudioResearchSourceSummary
    subtitle_language: str | None = Field(default=None, alias="subtitleLanguage")
    subtitle_format: str | None = Field(default=None, alias="subtitleFormat")
    subtitle_source: str | None = Field(default=None, alias="subtitleSource")
    error: str | None = None


class StudioResearchGenerateWorkflowRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str | None = Field(default=None, alias="workflowId")
    name: str | None = None


class StudioResearchGenerateWorkflowResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow: StrategyStudioWorkflowDefinition
    source: StudioResearchSourceSummary
    created: bool
    issues: list[StrategyStudioWorkflowValidationIssue] = Field(default_factory=list)
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StudioResearchGenerateWorkflowQueuedResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    source_id: str = Field(alias="sourceId")
    status: str | None = None
    source: StudioResearchSourceSummary | None = None
    error: str | None = None


class StudioResearchSettingsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    settings: StudioResearchSettings
    updated_at: str | None = Field(default=None, alias="updatedAt")
