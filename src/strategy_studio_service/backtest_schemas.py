"""Schemas for Strategy Studio workflow backtests."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .schemas import StrategyStudioWorkflowDefinition


class StudioBacktestBar(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None


class StudioBacktestDataSource(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: Literal["studio_cache", "market_data_service", "uploaded_dataset"] = "market_data_service"
    dataset_id: str | None = Field(default=None, alias="datasetId")
    root_path: str | None = Field(default=None, alias="rootPath")
    require_complete_coverage: bool = Field(default=True, alias="requireCompleteCoverage")
    bars: list[StudioBacktestBar] = Field(default_factory=list)


class StudioBacktestSlippageModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: str = "fixed_ticks"
    ticks: float = 0.0
    tick_size: float = Field(default=0.25, alias="tickSize")


class StudioBacktestFillModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: Literal["next_bar_open", "bar_close"] = "next_bar_open"


class StudioBacktestExecutionConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    initial_cash: float = Field(default=100000.0, alias="initialCash")
    default_quantity: float = Field(default=1.0, alias="defaultQuantity")
    currency: str = "USD"
    commission_model: str = Field(default="none", alias="commissionModel")
    commission_per_contract: float | None = Field(default=None, alias="commissionPerContract")
    slippage_model: StudioBacktestSlippageModel = Field(
        default_factory=StudioBacktestSlippageModel,
        alias="slippageModel",
    )
    fill_model: StudioBacktestFillModel = Field(default_factory=StudioBacktestFillModel, alias="fillModel")
    allow_pyramiding: bool = Field(default=False, alias="allowPyramiding")
    flatten_at_end: bool = Field(default=True, alias="flattenAtEnd")


class StudioBacktestRiskConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    enabled: bool = False
    reason: str = "studio_backtest_runs_ee_only"


class StudioBacktestExitEngineConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    source: Literal["spec", "template", "inline"] = "spec"
    override_id: str | None = Field(default=None, alias="overrideId")
    override_spec: dict[str, Any] | None = Field(default=None, alias="overrideSpec")
    evaluation_frequency: str = Field(default="on_bar_close", alias="evaluationFrequency")


class StudioBacktestParameters(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    workflow_variables: dict[str, Any] = Field(default_factory=dict, alias="workflowVariables")
    node_overrides: dict[str, Any] = Field(default_factory=dict, alias="nodeOverrides")
    strategy_inputs: dict[str, Any] = Field(default_factory=dict, alias="strategyInputs")


class StudioBacktestPostRunMonteCarloConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    enabled: bool = True
    profile: str = "deployment_readiness"
    seed: int = 20260613
    iteration_count: int = Field(default=2000, ge=100, le=20000, alias="iterationCount")
    methods: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    stress: dict[str, Any] = Field(default_factory=dict)
    position_sizing: dict[str, Any] = Field(default_factory=dict, alias="positionSizing")


class StudioBacktestPostRunAnalysesConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    monte_carlo: StudioBacktestPostRunMonteCarloConfig = Field(default_factory=StudioBacktestPostRunMonteCarloConfig, alias="monteCarlo")


class StudioBacktestRunCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    mode: Literal["backtest"] = "backtest"
    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    spec_source: str = Field(default="workflow_snapshot", alias="specSource")
    spec_hash: str | None = Field(default=None, alias="specHash")
    workflow_snapshot: StrategyStudioWorkflowDefinition | None = Field(default=None, alias="workflowSnapshot")
    name: str | None = None
    symbols: list[str] = Field(default_factory=list)
    timeframe: str = "1m"
    timeframes: list[str] = Field(default_factory=list)
    start_time: datetime = Field(alias="startTime")
    end_time: datetime = Field(alias="endTime")
    data_source: StudioBacktestDataSource = Field(default_factory=StudioBacktestDataSource, alias="dataSource")
    execution: StudioBacktestExecutionConfig = Field(default_factory=StudioBacktestExecutionConfig)
    risk: StudioBacktestRiskConfig = Field(default_factory=StudioBacktestRiskConfig)
    exit_engine: StudioBacktestExitEngineConfig = Field(default_factory=StudioBacktestExitEngineConfig, alias="exitEngine")
    parameters: StudioBacktestParameters = Field(default_factory=StudioBacktestParameters)
    post_run_analyses: StudioBacktestPostRunAnalysesConfig = Field(default_factory=StudioBacktestPostRunAnalysesConfig, alias="postRunAnalyses")
    tags: list[str] = Field(default_factory=list)
    batch_id: str | None = Field(default=None, alias="batchId")
    worker_context: dict[str, Any] = Field(default_factory=dict, alias="workerContext")

    @model_validator(mode="after")
    def _validate_request(self) -> "StudioBacktestRunCreateRequest":
        if self.end_time <= self.start_time:
            raise ValueError("endTime must be greater than startTime")
        if not self.workflow_id:
            raise ValueError("workflowId is required")
        normalized_symbols = [str(item).strip().upper() for item in self.symbols if str(item).strip()]
        if not normalized_symbols:
            raise ValueError("symbols must contain at least one symbol")
        self.symbols = normalized_symbols
        normalized_timeframes = [str(item).strip() for item in self.timeframes if str(item).strip()]
        primary_timeframe = str(self.timeframe or "").strip()
        if not primary_timeframe and normalized_timeframes:
            primary_timeframe = normalized_timeframes[0]
        if not primary_timeframe:
            primary_timeframe = "1m"
        self.timeframe = primary_timeframe
        self.timeframes = list(dict.fromkeys([primary_timeframe, *normalized_timeframes]))
        if self.risk.enabled:
            raise ValueError("risk.enabled must be false for Studio workflow backtests")
        return self


class StudioBacktestRunSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run_id: str = Field(alias="runId")
    batch_id: str | None = Field(default=None, alias="batchId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    strategy_name: str = Field(alias="strategyName")
    symbols: list[str] = Field(default_factory=list)
    timeframe: str
    timeframes: list[str] = Field(default_factory=list)
    start_time: datetime | None = Field(default=None, alias="startTime")
    end_time: datetime | None = Field(default=None, alias="endTime")
    ee_variant_id: str | None = Field(default=None, alias="eeVariantId")
    status: Literal["queued", "running", "completed", "passed", "failed", "cancelled"]
    progress: float = Field(ge=0.0, le=1.0)
    processed_bars: int = Field(default=0, alias="processedBars")
    total_bars: int = Field(default=0, alias="totalBars")
    current_bar_time: datetime | None = Field(default=None, alias="currentBarTime")
    live_trade_count: int = Field(default=0, alias="liveTradeCount")
    status_message: str | None = Field(default=None, alias="statusMessage")
    total_pnl: float | None = Field(default=None, alias="totalPnl")
    win_rate: float | None = Field(default=None, alias="winRate")
    evaluation: dict[str, Any] = Field(default_factory=dict)
    spec_hash: str | None = Field(default=None, alias="specHash")
    created_at: datetime = Field(alias="createdAt")
    started_at: datetime | None = Field(default=None, alias="startedAt")
    finished_at: datetime | None = Field(default=None, alias="finishedAt")
    updated_at: datetime = Field(alias="updatedAt")
    error: str | None = None


class StudioBacktestRunsResponse(BaseModel):
    items: list[StudioBacktestRunSummary] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = Field(default=10, alias="pageSize")


class StudioBacktestRunResponse(BaseModel):
    run: StudioBacktestRunSummary
    request: dict[str, Any] | None = None


class StudioBacktestLogEntry(BaseModel):
    timestamp: datetime
    level: str = "info"
    message: str
    context: dict[str, Any] = Field(default_factory=dict)


class StudioBacktestLogsResponse(BaseModel):
    run_id: str = Field(alias="runId")
    items: list[StudioBacktestLogEntry] = Field(default_factory=list)
    total: int = 0


class StudioBacktestTradeRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    trade_id: str = Field(alias="tradeId")
    symbol: str
    side: Literal["LONG", "SHORT"]
    quantity: float
    entry_time: datetime = Field(alias="entryTime")
    entry_price: float = Field(alias="entryPrice")
    exit_time: datetime = Field(alias="exitTime")
    exit_price: float = Field(alias="exitPrice")
    pnl: float
    exit_reason: str = Field(alias="exitReason")
    holding_seconds: float = Field(alias="holdingSeconds")
    mae: float | None = None
    mfe: float | None = None
    ee_rule_id: str | None = Field(default=None, alias="eeRuleId")


class StudioBacktestTradesResponse(BaseModel):
    run_id: str = Field(alias="runId")
    items: list[StudioBacktestTradeRecord] = Field(default_factory=list)
    total: int = 0


class StudioBacktestReportSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    run_id: str = Field(alias="runId")
    batch_id: str | None = Field(default=None, alias="batchId")
    workflow: dict[str, Any]
    window: dict[str, Any]
    universe: dict[str, Any]
    execution: dict[str, Any]
    orders: dict[str, Any]
    trades: dict[str, Any]
    exit_engine: dict[str, Any] = Field(default_factory=dict, alias="exitEngine")
    request: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(alias="generatedAt")


class StudioBacktestCurvesResponse(BaseModel):
    run_id: str = Field(alias="runId")
    curves: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class StudioBacktestChartResponse(BaseModel):
    run_id: str = Field(alias="runId")
    chart: dict[str, Any] = Field(default_factory=dict)


class StudioBacktestReportResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    run_id: str = Field(alias="runId")
    batch_id: str | None = Field(default=None, alias="batchId")
    workflow: dict[str, Any]
    window: dict[str, Any]
    universe: dict[str, Any]
    execution: dict[str, Any]
    orders: dict[str, Any]
    trades: dict[str, Any]
    exit_engine: dict[str, Any] = Field(default_factory=dict, alias="exitEngine")
    request: dict[str, Any] = Field(default_factory=dict)
    curves: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    chart: dict[str, Any] = Field(default_factory=dict)
    trade_list: list[StudioBacktestTradeRecord] = Field(default_factory=list, alias="tradeList")
    logs: list[StudioBacktestLogEntry] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(alias="generatedAt")


class StudioBacktestCompareRequest(BaseModel):
    run_ids: list[str] = Field(default_factory=list, alias="runIds", min_length=1, max_length=20)


class StudioBacktestCompareEntry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run_id: str = Field(alias="runId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    strategy_name: str = Field(alias="strategyName")
    symbols: list[str]
    timeframe: str
    ee_variant_id: str | None = Field(default=None, alias="eeVariantId")
    annualized_return: float = Field(alias="annualizedReturn")
    calmar_ratio: float = Field(alias="calmarRatio")
    sharpe_ratio: float = Field(alias="sharpeRatio")
    sortino_ratio: float = Field(alias="sortinoRatio")
    total_pnl: float = Field(alias="totalPnl")
    commission_to_pnl_ratio: float = Field(alias="commissionToPnlRatio")
    max_drawdown_pct: float = Field(alias="maxDrawdownPct")
    win_rate: float = Field(alias="winRate")
    profit_factor: float = Field(alias="profitFactor")
    trades_per_year: float = Field(alias="tradesPerYear")
    expectancy_per_trade: float = Field(alias="expectancyPerTrade")
    avg_holding_seconds: float = Field(alias="avgHoldingSeconds")
    largest_win: float = Field(alias="largestWin")
    largest_loss_pct: float = Field(alias="largestLossPct")
    ee_trigger_counts: dict[str, int] = Field(default_factory=dict, alias="eeTriggerCounts")
    mc: dict[str, Any] | None = None


class StudioBacktestCompareResponse(BaseModel):
    items: list[StudioBacktestCompareEntry] = Field(default_factory=list)
    best_run_id: str | None = Field(default=None, alias="bestRunId")


class StudioBacktestBatchPreviewRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    workflow_id: str = Field(alias="workflowId")
    symbols: list[str] = Field(default_factory=list)
    timeframes: list[str] = Field(default_factory=lambda: ["1m"])
    windows: list[dict[str, Any]] = Field(default_factory=list)
    exit_engine_variants: list[dict[str, Any]] = Field(default_factory=list, alias="exitEngineVariants")
    parameter_grid: dict[str, list[Any]] = Field(default_factory=dict, alias="parameterGrid")


class StudioBacktestBatchPreviewResponse(BaseModel):
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0


class StudioBacktestBatchCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    name: str | None = None
    workflow_id: str = Field(alias="workflowId")
    items: list[dict[str, Any]] = Field(default_factory=list)
    concurrency: int = Field(default=1, ge=1, le=8)
    start_immediately: bool = Field(default=True, alias="startImmediately")


class StudioBacktestBatchResponse(BaseModel):
    batch_id: str = Field(alias="batchId")
    run_ids: list[str] = Field(default_factory=list, alias="runIds")
    status: str
    total: int


class StudioBacktestBulkDeleteRequest(BaseModel):
    run_ids: list[str] = Field(default_factory=list, alias="runIds", min_length=1)


class StudioBacktestBulkDeleteResponse(BaseModel):
    deleted: list[str] = Field(default_factory=list)
    total: int = 0
