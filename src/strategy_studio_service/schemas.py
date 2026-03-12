"""Pydantic schemas used by the Strategy Studio service."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrategyStudioScreenerProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    instrument: str = Field(default="STK", alias="instrument")
    location_code: str = Field(default="STK.US.MAJOR", alias="locationCode")
    abnormal_options_activity: bool = Field(default=True, alias="abnormalOptionsActivity")
    monthly_change_threshold_pct: float = Field(default=5.0, alias="monthlyChangeThresholdPct")
    top_candidates: int = Field(default=10, alias="topCandidates")
    shortlist_size: int = Field(default=3, alias="shortlistSize")


class StrategyStudioTechnicalProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    primary_interval: str = Field(default="1d", alias="primaryInterval")
    execution_interval: str = Field(default="1h", alias="executionInterval")
    holding_period_days: int = Field(default=5, alias="holdingPeriodDays")
    allow_llm_override: bool = Field(default=True, alias="allowLlmOverride")


class StrategyStudioOptionsProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    target_dte_days: int = Field(default=7, alias="targetDteDays")
    max_dte_days: int = Field(default=10, alias="maxDteDays")
    min_open_interest: int = Field(default=500, alias="minOpenInterest")
    min_volume: int = Field(default=100, alias="minVolume")
    require_gamma_levels: bool = Field(default=True, alias="requireGammaLevels")


class StrategyStudioSignalProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    channel: str = "strategy_studio.trade_signals"
    strategy_template: str = Field(default="strategy_studio_signal", alias="strategyTemplate")
    default_quantity: int = Field(default=1, alias="defaultQuantity")
    mode: Literal["paper", "live"] = "paper"


class StrategyStudioBinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_id: str | None = Field(default=None, alias="strategyId")
    strategy_name: str | None = Field(default=None, alias="strategyName")
    template_id: str | None = Field(default="strategy_studio_signal", alias="templateId")
    online: bool = False
    last_synced_at: str | None = Field(default=None, alias="lastSyncedAt")


class StrategyStudioNodeRunState(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    stage_id: str = Field(alias="stageId")
    ok: bool | None = None
    updated_at: str | None = Field(default=None, alias="updatedAt")
    json_payload: Any = Field(default=None, alias="jsonPayload")
    data_context: dict[str, Any] = Field(default_factory=dict, alias="dataContext")
    text: str | None = None
    error: str | None = None
    status: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    model: str | None = None
    log_id: str | None = Field(default=None, alias="logId")
    audit_event_id: str | None = Field(default=None, alias="auditEventId")
    logs: list["StrategyStudioExecutionLogEntry"] = Field(default_factory=list)


class StrategyStudioExecutionLogEntry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    timestamp: str
    phase: str
    level: str = "info"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioWorkflowNode(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    title: str
    description: str | None = None
    enabled: bool = True
    prompt_template_id: str | None = Field(default=None, alias="promptTemplateId")
    config: dict[str, Any] = Field(default_factory=dict)


def default_workflow_nodes() -> list[StrategyStudioWorkflowNode]:
    return [
        StrategyStudioWorkflowNode(
            nodeId="flow-momentum-screener",
            stageId="screener",
            title="选标的",
            description="Flow + Momentum 条件筛出候选标的。",
            promptTemplateId="strategy-studio-screener-default",
            config={
                "abnormal_options_activity": True,
                "monthly_change_threshold_pct": 5,
                "top_candidates": 10,
                "shortlist_size": 3,
                "measurement_limit": 5,
                "scanner_subscription": {
                    "instrument": "STK",
                    "location_code": "STK.US.MAJOR",
                    "scan_code": "TOP_PERC_GAIN",
                    "number_of_rows": 10,
                },
            },
        ),
        StrategyStudioWorkflowNode(
            nodeId="technical-ranking",
            stageId="technical",
            title="技术面筛选",
            description="技术评分后保留前 3 名标的。",
            promptTemplateId="strategy-studio-technical-default",
            config={
                "indicators": ["ma", "rsi", "macd", "volume", "bollinger"],
                "score_threshold": 70,
                "top_ranked": 3,
            },
        ),
        StrategyStudioWorkflowNode(
            nodeId="options-pricing",
            stageId="options",
            title="定价",
            description="结合一周后到期的期权链、Gamma 与风险收益做定价。",
            promptTemplateId="strategy-studio-options-default",
            config={
                "target_dte_days": 7,
                "sort_by": ["risk_reward", "gamma_levels", "likelihood_to_hit"],
                "use_gamma_levels": True,
            },
        ),
        StrategyStudioWorkflowNode(
            nodeId="signal-plan",
            stageId="signal",
            title="交易信号",
            description="为排名第一的机会生成买卖方向、买入价、止盈价、止损价。",
            promptTemplateId="strategy-studio-signal-default",
            config={
                "emit_fields": ["action", "entry_price", "take_profit", "stop_loss", "reason"],
            },
        ),
    ]


class StrategyStudioWorkspace(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workspace_id: str = Field(default="strategy-studio-default", alias="workspaceId")
    name: str = "Strategy Studio"
    strategy_name: str = Field(default="Strategy Studio Workflow", alias="strategyName")
    notes: str | None = None
    watchlist_symbols: list[str] = Field(default_factory=list, alias="watchlistSymbols")
    screener: StrategyStudioScreenerProfile = Field(default_factory=StrategyStudioScreenerProfile)
    technical: StrategyStudioTechnicalProfile = Field(default_factory=StrategyStudioTechnicalProfile)
    options: StrategyStudioOptionsProfile = Field(default_factory=StrategyStudioOptionsProfile)
    signal: StrategyStudioSignalProfile = Field(default_factory=StrategyStudioSignalProfile)
    binding: StrategyStudioBinding = Field(default_factory=StrategyStudioBinding)
    workflow_nodes: list[StrategyStudioWorkflowNode] = Field(
        default_factory=default_workflow_nodes,
        alias="workflowNodes",
    )
    stage_runs: dict[str, StrategyStudioNodeRunState] = Field(default_factory=dict, alias="stageRuns")


class StrategyStudioWorkspaceResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workspace: StrategyStudioWorkspace
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkspaceSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workspace_id: str = Field(alias="workspaceId")
    name: str
    strategy_name: str = Field(alias="strategyName")
    bound_strategy_id: str | None = Field(default=None, alias="boundStrategyId")
    bound_strategy_name: str | None = Field(default=None, alias="boundStrategyName")
    online: bool = False
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkspaceListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioWorkspaceSummary]
    selected_workspace_id: str | None = Field(default=None, alias="selectedWorkspaceId")


class StrategyStudioWorkspaceUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workspace: StrategyStudioWorkspace


class StrategyStudioWorkspaceCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    strategy_name: str | None = Field(default=None, alias="strategyName")


class StrategyStudioBindingUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    binding: StrategyStudioBinding


class StrategyStudioStageDescriptor(BaseModel):
    id: str
    title: str
    objective: str
    llm_module: str | None = Field(default=None, alias="llmModule")
    audit_stage: str = Field(alias="auditStage")
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    timeframe_rule: str = Field(alias="timeframeRule")


class StrategyStudioBlueprintResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_prompt_summary: list[str] = Field(alias="sourcePromptSummary")
    stages: list[StrategyStudioStageDescriptor]


class StrategyStudioOptionsCapabilityResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    available: bool
    market_data_url: str | None = Field(default=None, alias="marketDataUrl")
    contract_support: bool = Field(alias="contractSupport")
    option_chain_support: bool = Field(alias="optionChainSupport")
    greeks_snapshot_support: bool = Field(alias="greeksSnapshotSupport")
    readiness: Literal["ready", "partial", "blocked"]
    missing_capabilities: list[str] = Field(default_factory=list, alias="missingCapabilities")
    notes: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStrategyDraftRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbol: str | None = None


class StrategyStudioStrategyDraftResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_payload: dict[str, Any] = Field(alias="strategyPayload")
    notes: list[str] = Field(default_factory=list)


class StrategyStudioSignalPublishRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_name: str | None = Field(default=None, alias="strategyName")
    strategy_id: str | int | None = Field(default=None, alias="strategyId")
    symbol: str
    action: Literal["BUY", "SELL", "CLOSE"]
    quantity: int = 1
    reason: str = "strategy_studio_manual_signal"
    entry_price: float | None = Field(default=None, alias="entryPrice")
    take_profit: float | None = Field(default=None, alias="takeProfit")
    stop_loss: float | None = Field(default=None, alias="stopLoss")
    metadata: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioSignalPublishResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    published: bool
    channel: str
    payload: dict[str, Any]


class StrategyStudioStageRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    symbol: str | None = None
    template_id: str | None = Field(default=None, alias="templateId")
    workspace: StrategyStudioWorkspace | None = None
    variables: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStageRunResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    stage_id: str = Field(alias="stageId")
    llm_module: str = Field(alias="llmModule")
    text: str | None = None
    json_payload: Any = Field(default=None, alias="jsonPayload")
    data_context: dict[str, Any] = Field(default_factory=dict, alias="dataContext")
    error: str | None = None
    status: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    model: str | None = None
    log_id: str | None = Field(default=None, alias="logId")
    logs: list[StrategyStudioExecutionLogEntry] = Field(default_factory=list)


class StrategyStudioStageJobRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    action: Literal["collect", "analyze"]
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    symbol: str | None = None
    template_id: str | None = Field(default=None, alias="templateId")
    workspace: StrategyStudioWorkspace | None = None
    variables: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStageJobStatusResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    job_id: str = Field(alias="jobId")
    client_request_id: str | None = Field(default=None, alias="clientRequestId")
    action: Literal["collect", "analyze"]
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    status: Literal["queued", "running", "completed", "failed"]
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    error: str | None = None
    result: StrategyStudioStageRunResponse | None = None


StrategyStudioNodeRunState.model_rebuild()
