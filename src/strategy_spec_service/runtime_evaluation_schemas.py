"""Schemas for Strategy Spec runtime evaluation."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrategySpecRuntimeDriftThresholds(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    trade_count_deviation_warning: float = Field(default=0.4, alias="tradeCountDeviationWarning")
    win_rate_deviation_warning: float = Field(default=0.15, alias="winRateDeviationWarning")
    profit_factor_deviation_warning: float = Field(default=0.35, alias="profitFactorDeviationWarning")
    slippage_deviation_warning: float = Field(default=2.0, alias="slippageDeviationWarning")
    max_drawdown_warning_multiplier: float = Field(default=1.25, alias="maxDrawdownWarningMultiplier")


class StrategySpecRuntimeBaselineSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    require_backtest_baseline: bool = Field(default=True, alias="requireBacktestBaseline")
    allow_manual_baseline: bool = Field(default=True, alias="allowManualBaseline")


class StrategySpecRuntimeEvaluationSettings(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    enabled: bool = True
    daily_report_time: str = Field(default="01:00", alias="dailyReportTime")
    weekly_report_day: str = Field(default="MON", alias="weeklyReportDay")
    monthly_report_day: str = Field(default="LAST_TRADING_DAY", alias="monthlyReportDay")
    llm_enabled: bool = Field(
        default=False,
        alias="llmEnabled",
        description="Deprecated compatibility flag. Report generation never invokes LLM automatically.",
    )
    min_paper_trades_for_judgement: int = Field(default=30, alias="minPaperTradesForJudgement")
    drift_thresholds: StrategySpecRuntimeDriftThresholds = Field(default_factory=StrategySpecRuntimeDriftThresholds, alias="driftThresholds")
    baseline: StrategySpecRuntimeBaselineSettings = Field(default_factory=StrategySpecRuntimeBaselineSettings)

    @field_validator("daily_report_time")
    @classmethod
    def _validate_daily_report_time(cls, value: str) -> str:
        text = str(value or "").strip()
        parts = text.split(":")
        if len(parts) != 2:
            raise ValueError("dailyReportTime must use HH:MM format")
        try:
            hour = int(parts[0])
            minute = int(parts[1])
        except ValueError as exc:
            raise ValueError("dailyReportTime must use HH:MM format") from exc
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            raise ValueError("dailyReportTime must be a valid 24-hour time")
        return f"{hour:02d}:{minute:02d}"

    @field_validator("weekly_report_day")
    @classmethod
    def _validate_weekly_report_day(cls, value: str) -> str:
        text = str(value or "").strip().upper()
        if text not in {"MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"}:
            raise ValueError("weeklyReportDay must be one of MON,TUE,WED,THU,FRI,SAT,SUN")
        return text


class StrategySpecRuntimeDriftThresholdsUpdateRequest(StrategySpecRuntimeDriftThresholds):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class StrategySpecRuntimeBaselineSettingsUpdateRequest(StrategySpecRuntimeBaselineSettings):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class StrategySpecRuntimeEvaluationSettingsUpdateRequest(StrategySpecRuntimeEvaluationSettings):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    drift_thresholds: StrategySpecRuntimeDriftThresholdsUpdateRequest = Field(
        default_factory=StrategySpecRuntimeDriftThresholdsUpdateRequest,
        alias="driftThresholds",
    )
    baseline: StrategySpecRuntimeBaselineSettingsUpdateRequest = Field(
        default_factory=StrategySpecRuntimeBaselineSettingsUpdateRequest
    )


class StrategySpecRuntimeEvaluationSettingsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    settings: StrategySpecRuntimeEvaluationSettings
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecRuntimeBaselineRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: str | None = Field(default=None, alias="packageId")
    version_id: str | None = Field(default=None, alias="versionId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    backtest_run_id: str | None = Field(default=None, alias="backtestRunId")
    source_id: str | None = Field(default=None, alias="sourceId")
    baseline: dict[str, Any]


class StrategySpecRuntimeBaselineResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    baseline_id: str = Field(alias="baselineId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    package_id: str | None = Field(default=None, alias="packageId")
    version_id: str | None = Field(default=None, alias="versionId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    backtest_run_id: str | None = Field(default=None, alias="backtestRunId")
    source_id: str | None = Field(default=None, alias="sourceId")
    baseline: dict[str, Any]
    imported_at: str | None = Field(default=None, alias="importedAt")


class StrategySpecRuntimeReportGenerateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    period_type: Literal["daily", "weekly", "monthly"] = Field(default="daily", alias="periodType")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    package_id: str | None = Field(default=None, alias="packageId")
    period_start: str | None = Field(default=None, alias="periodStart")
    period_end: str | None = Field(default=None, alias="periodEnd")
    include_llm: bool = Field(
        default=False,
        alias="includeLlm",
        description="Deprecated compatibility flag. Generate the report locally, then request LLM evaluation explicitly.",
    )


class StrategySpecRuntimeReportSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    report_id: str = Field(alias="reportId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    package_id: str | None = Field(default=None, alias="packageId")
    version_id: str | None = Field(default=None, alias="versionId")
    period_type: str = Field(alias="periodType")
    period_start: str = Field(alias="periodStart")
    period_end: str = Field(alias="periodEnd")
    recommendation: str
    drift_type: str | None = Field(default=None, alias="driftType")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")
    report: dict[str, Any]
    created_at: str | None = Field(default=None, alias="createdAt")


class StrategySpecRuntimeManualLlmEvaluationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    summary: str = Field(min_length=1)
    drift_explanation: str | None = Field(default=None, alias="driftExplanation")
    periodic_pattern: str | None = Field(default=None, alias="periodicPattern")
    risk_warnings: list[str] = Field(default_factory=list, alias="riskWarnings")
    manual_action_suggestions: list[str] = Field(default_factory=list, alias="manualActionSuggestions")
    recommendation: Literal["keep", "pause", "optimize", "retire", "observe"]
    confidence_score: float = Field(alias="confidenceScore", ge=0, le=1)

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("summary must not be empty")
        return value


class StrategySpecRuntimeLlmEvaluationPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    status: Literal["evaluated"] = "evaluated"
    llm_log_id: str | None = Field(default=None, alias="llmLogId")
    summary: str = Field(min_length=1)
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)
    risk_warnings: list[str] = Field(default_factory=list, alias="riskWarnings")
    strategy_comments: list[dict[str, Any]] = Field(default_factory=list, alias="strategyComments")
    action_plan: list[str] = Field(default_factory=list, alias="actionPlan")
    final_recommendation: Literal["keep", "observe", "optimize", "pause", "retire"] = Field(
        alias="finalRecommendation"
    )
    confidence_score: float = Field(alias="confidenceScore", ge=0, le=1)
    error: None = None

    @field_validator("summary")
    @classmethod
    def _validate_llm_summary(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("summary must not be empty")
        return text


class StrategySpecRuntimeReportListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecRuntimeReportSummary]
    total: int


class StrategySpecRuntimePeriodReportScope(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    deployment_ids: list[int] = Field(default_factory=list, alias="deploymentIds")
    package_ids: list[str] = Field(default_factory=list, alias="packageIds")
    statuses: list[str] = Field(default_factory=lambda: ["running"])


class StrategySpecRuntimePeriodReportGenerateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    period_type: Literal["daily", "weekly", "monthly"] = Field(default="daily", alias="periodType")
    period_start: str | None = Field(default=None, alias="periodStart")
    period_end: str | None = Field(default=None, alias="periodEnd")
    include_llm: bool = Field(
        default=False,
        alias="includeLlm",
        description="Deprecated compatibility flag. Generate the report locally, then request LLM evaluation explicitly.",
    )
    scope: StrategySpecRuntimePeriodReportScope = Field(default_factory=StrategySpecRuntimePeriodReportScope)


class StrategySpecRuntimePeriodReportPreviewResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    period_type: str = Field(alias="periodType")
    period: dict[str, Any]
    data_status: str = Field(alias="dataStatus")
    trade_count: int = Field(default=0, alias="tradeCount")
    strategy_count: int = Field(default=0, alias="strategyCount")
    available_deployment_ids: list[int] = Field(default_factory=list, alias="availableDeploymentIds")


class StrategySpecRuntimePeriodReportSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    report_id: str | None = Field(default=None, alias="reportId")
    schema_version: str = Field(default="spec-runtime-report-v1", alias="schemaVersion")
    period_type: str = Field(alias="periodType")
    period: dict[str, Any]
    period_label: str | None = Field(default=None, alias="periodLabel")
    status: str
    data_status: str = Field(alias="dataStatus")
    trade_count: int = Field(default=0, alias="tradeCount")
    strategy_count: int = Field(default=0, alias="strategyCount")
    net_pnl: float = Field(default=0.0, alias="netPnl")
    final_recommendation: str | None = Field(default=None, alias="finalRecommendation")
    llm_status: str | None = Field(default=None, alias="llmStatus")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")
    overall: dict[str, Any] = Field(default_factory=dict)
    strategies: list[dict[str, Any]] = Field(default_factory=list)
    comparison: dict[str, Any] = Field(default_factory=dict)
    local_analysis: dict[str, Any] = Field(default_factory=dict, alias="localAnalysis")
    llm_evaluation: dict[str, Any] = Field(default_factory=dict, alias="llmEvaluation")
    appendix: dict[str, Any] = Field(default_factory=dict)
    execution_quality: dict[str, Any] = Field(default_factory=dict, alias="executionQuality")
    skip_reason: str | None = Field(default=None, alias="skipReason")
    created_at: str | None = Field(default=None, alias="createdAt")


class StrategySpecRuntimePeriodReportListItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    report_id: str = Field(alias="reportId")
    period_type: str = Field(alias="periodType")
    period_label: str | None = Field(default=None, alias="periodLabel")
    status: str
    data_status: str = Field(alias="dataStatus")
    trade_count: int = Field(default=0, alias="tradeCount")
    strategy_count: int = Field(default=0, alias="strategyCount")
    net_pnl: float = Field(default=0.0, alias="netPnl")
    final_recommendation: str | None = Field(default=None, alias="finalRecommendation")
    llm_status: str | None = Field(default=None, alias="llmStatus")
    llm_log_id: str | None = Field(default=None, alias="llmLogId")
    period: dict[str, Any] = Field(default_factory=dict)
    strategies: list[dict[str, Any]] = Field(default_factory=list)
    execution_quality: dict[str, Any] = Field(default_factory=dict, alias="executionQuality")
    created_at: str | None = Field(default=None, alias="createdAt")


class StrategySpecRuntimePeriodReportListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecRuntimePeriodReportListItem]
    total: int


class StrategySpecRuntimeReportCatalogItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str
    report_id: str = Field(alias="reportId")
    category: str
    detail_type: str = Field(alias="detailType")
    period_type: str = Field(alias="periodType")
    period_label: str | None = Field(default=None, alias="periodLabel")
    title: str
    subtitle: str | None = None
    metric: str | None = None
    created_at: str | None = Field(default=None, alias="createdAt")
    strategy_names: list[str] = Field(default_factory=list, alias="strategyNames")


class StrategySpecRuntimeReportCatalogResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecRuntimeReportCatalogItem]
    total: int
    limit: int
    offset: int
    strategies: list[str] = Field(default_factory=list)


class StrategySpecRuntimeReportTaskRunSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    run_id: str = Field(alias="runId")
    trigger_type: str = Field(alias="triggerType")
    status: str
    started_at: str | None = Field(default=None, alias="startedAt")
    completed_at: str | None = Field(default=None, alias="completedAt")
    generated_count: int = Field(default=0, alias="generatedCount")
    skipped_count: int = Field(default=0, alias="skippedCount")
    error_count: int = Field(default=0, alias="errorCount")
    llm_log_ids: list[str] = Field(default_factory=list, alias="llmLogIds")
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = Field(default=None, alias="createdAt")


class StrategySpecRuntimeReportTaskRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecRuntimeReportTaskRunSummary]
    total: int


class StrategySpecRuntimeDriftResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_id: int = Field(alias="deploymentId")
    drift_type: str = Field(alias="driftType")
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


class StrategySpecRuntimeRecommendationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_id: int = Field(alias="deploymentId")
    recommendation: str
    summary: str
    report: StrategySpecRuntimeReportSummary | None = None
