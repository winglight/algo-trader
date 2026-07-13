"""Schemas for Strategy Studio workflow simulations."""

from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .schemas import StrategyStudioWorkflowDefinition


SimulationStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
SimulationVerdict = Literal["ready", "watch", "not_ready"]
SimulationOptimizationObjective = Literal[
    "balanced_activity",
    "increase_trade_count",
    "decrease_trade_count",
    "optimize_ee_rules",
    "optimize_risk_rules",
    "optimize_order_rules",
]


class StudioSimulationExecutionConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    initial_cash: float = Field(default=100000.0, alias="initialCash")
    default_quantity: float = Field(default=1.0, alias="defaultQuantity")
    commission_model: str = Field(default="IBKR_DEFAULT", alias="commissionModel")
    fill_model: str = Field(default="next_bar_open", alias="fillModel")
    slippage_ticks: list[float] = Field(default_factory=lambda: [0.0, 1.0, 2.0], alias="slippageTicks")


class StudioSimulationPostRunMonteCarloStressConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    enabled: bool = True
    profile: str = "execution_readiness"
    seed: int = 20260613
    iteration_count: int = Field(default=1000, ge=100, le=20000, alias="iterationCount")
    methods: list[str] = Field(default_factory=lambda: ["execution_stress", "risk_rule_stress", "parameter_fragility"])
    constraints: dict[str, Any] = Field(default_factory=dict)
    stress: dict[str, Any] = Field(default_factory=dict)


class StudioSimulationPostRunAnalysesConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    monte_carlo_stress: StudioSimulationPostRunMonteCarloStressConfig = Field(
        default_factory=StudioSimulationPostRunMonteCarloStressConfig,
        alias="monteCarloStress",
    )


class StudioSimulationTemplateConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    template_id: str = Field(default="deployment_readiness", alias="templateId")
    template_ids: list[str] = Field(default_factory=list, alias="templateIds")
    profile_id: str | None = Field(default=None, alias="profileId")
    stages: list[str] = Field(default_factory=list)
    use_current_simulation_spec: bool = Field(default=True, alias="useCurrentSimulationSpec")
    parameter_sweep: dict[str, Any] = Field(default_factory=dict, alias="parameterSweep")

    @model_validator(mode="after")
    def _normalize_templates(self) -> "StudioSimulationTemplateConfig":
        normalized = [str(item).strip() for item in self.template_ids if str(item).strip()]
        if not normalized and str(self.template_id or "").strip():
            normalized = [str(self.template_id).strip()]
        self.template_ids = list(dict.fromkeys(normalized))
        self.template_id = self.template_ids[0] if self.template_ids else "deployment_readiness"
        self._validate_parameter_sweep()
        return self

    def _validate_parameter_sweep(self) -> None:
        if not isinstance(self.parameter_sweep, Mapping):
            raise ValueError("parameterSweep must be an object")
        raw_candidates = self.parameter_sweep.get("candidates")
        if raw_candidates is None:
            return
        if not isinstance(raw_candidates, Sequence) or isinstance(raw_candidates, (str, bytes)):
            raise ValueError("parameterSweep.candidates must be an array")
        for index, candidate in enumerate(raw_candidates):
            if not isinstance(candidate, Mapping):
                raise ValueError(f"parameterSweep.candidates[{index}] must be an object")
            raw_id = candidate.get("id")
            if raw_id is not None and not str(raw_id).strip():
                raise ValueError(f"parameterSweep.candidates[{index}].id must not be blank")
            overrides = candidate.get("nodeOverrides")
            if overrides is not None and not isinstance(overrides, Mapping):
                raise ValueError(f"parameterSweep.candidates[{index}].nodeOverrides must be an object")
            if isinstance(overrides, Mapping):
                for node_id, patch in overrides.items():
                    if not str(node_id).strip():
                        raise ValueError(f"parameterSweep.candidates[{index}].nodeOverrides contains a blank node id")
                    if not isinstance(patch, Mapping):
                        raise ValueError(
                            f"parameterSweep.candidates[{index}].nodeOverrides.{node_id} must be an object"
                        )
            runtime_overrides = candidate.get("runtimeSpecOverrides")
            if runtime_overrides is None:
                continue
            if not isinstance(runtime_overrides, Mapping):
                raise ValueError(f"parameterSweep.candidates[{index}].runtimeSpecOverrides must be an object")
            for spec_key, patch in runtime_overrides.items():
                if str(spec_key).strip() not in {"riskSpec", "eeSpec", "orderSpec"}:
                    raise ValueError(
                        f"parameterSweep.candidates[{index}].runtimeSpecOverrides contains unsupported key {spec_key}"
                    )
                if not isinstance(patch, Mapping):
                    raise ValueError(
                        f"parameterSweep.candidates[{index}].runtimeSpecOverrides.{spec_key} must be an object"
                    )


class StudioSimulationRunCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    workflow_snapshot: StrategyStudioWorkflowDefinition | None = Field(default=None, alias="workflowSnapshot")
    name: str | None = None
    symbols: list[str] = Field(default_factory=list)
    timeframe: str = "5m"
    timeframes: list[str] = Field(default_factory=list)
    start_time: datetime = Field(alias="startTime")
    end_time: datetime = Field(alias="endTime")
    template: StudioSimulationTemplateConfig = Field(default_factory=StudioSimulationTemplateConfig)
    execution: StudioSimulationExecutionConfig = Field(default_factory=StudioSimulationExecutionConfig)
    optimization_objective: SimulationOptimizationObjective = Field(
        default="balanced_activity",
        alias="optimizationObjective",
    )
    post_run_analyses: StudioSimulationPostRunAnalysesConfig = Field(default_factory=StudioSimulationPostRunAnalysesConfig, alias="postRunAnalyses")
    tags: list[str] = Field(default_factory=list)
    worker_context: dict[str, Any] = Field(default_factory=dict, alias="workerContext")

    @model_validator(mode="after")
    def _validate_request(self) -> "StudioSimulationRunCreateRequest":
        if self.end_time <= self.start_time:
            raise ValueError("endTime must be greater than startTime")
        if not self.workflow_id:
            raise ValueError("workflowId is required")
        if self.optimization_objective in {"increase_trade_count", "decrease_trade_count"}:
            raw_target = self.template.parameter_sweep.get("targetSignalsPerDay")
            try:
                target = float(raw_target)
            except (TypeError, ValueError):
                target = None
            if target is None or not math.isfinite(target) or target <= 0:
                raise ValueError(
                    "template.parameterSweep.targetSignalsPerDay is required and must be greater than 0 "
                    "when optimizationObjective increases or decreases trade count"
                )
        normalized_symbols = [str(item).strip().upper() for item in self.symbols if str(item).strip()]
        if not normalized_symbols:
            raise ValueError("symbols must contain at least one symbol")
        self.symbols = normalized_symbols
        primary_timeframe = str(self.timeframe or "").strip() or "5m"
        normalized_timeframes = [str(item).strip() for item in self.timeframes if str(item).strip()]
        self.timeframe = primary_timeframe
        self.timeframes = list(dict.fromkeys([primary_timeframe, *normalized_timeframes]))
        return self


class StudioSimulationRunSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    run_id: str = Field(alias="runId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    strategy_name: str = Field(alias="strategyName")
    template_id: str = Field(alias="templateId")
    symbols: list[str] = Field(default_factory=list)
    timeframe: str
    timeframes: list[str] = Field(default_factory=list)
    start_time: datetime | None = Field(default=None, alias="startTime")
    end_time: datetime | None = Field(default=None, alias="endTime")
    status: SimulationStatus
    progress: float = Field(ge=0.0, le=1.0)
    status_message: str | None = Field(default=None, alias="statusMessage")
    verdict: SimulationVerdict | None = None
    confidence_score: float | None = Field(default=None, alias="confidenceScore")
    created_at: datetime = Field(alias="createdAt")
    started_at: datetime | None = Field(default=None, alias="startedAt")
    finished_at: datetime | None = Field(default=None, alias="finishedAt")
    updated_at: datetime = Field(alias="updatedAt")
    error: str | None = None


class StudioSimulationRunsResponse(BaseModel):
    items: list[StudioSimulationRunSummary] = Field(default_factory=list)
    total: int = 0


class StudioSimulationBulkDeleteRequest(BaseModel):
    run_ids: list[str] = Field(default_factory=list, alias="runIds", min_length=1)


class StudioSimulationBulkDeleteResponse(BaseModel):
    deleted: list[str] = Field(default_factory=list)
    total: int = 0


class StudioSimulationRunResponse(BaseModel):
    run: StudioSimulationRunSummary
    request: dict[str, Any] | None = None


class StudioSimulationLogEntry(BaseModel):
    log_id: str = Field(alias="logId")
    timestamp: datetime
    level: str = "info"
    message: str
    context: dict[str, Any] = Field(default_factory=dict)


class StudioSimulationLogsResponse(BaseModel):
    run_id: str = Field(alias="runId")
    items: list[StudioSimulationLogEntry] = Field(default_factory=list)
    total: int = 0


class StudioSimulationStageResult(BaseModel):
    stage_id: str = Field(alias="stageId")
    status: str
    progress: float = 1.0
    summary: dict[str, Any] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = Field(default=None, alias="startedAt")
    finished_at: datetime | None = Field(default=None, alias="finishedAt")
    updated_at: datetime | None = Field(default=None, alias="updatedAt")


class StudioSimulationStagesResponse(BaseModel):
    run_id: str = Field(alias="runId")
    items: list[StudioSimulationStageResult] = Field(default_factory=list)
    total: int = 0


class StudioSimulationReportResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    run_id: str = Field(alias="runId")
    workflow: dict[str, Any]
    window: dict[str, Any]
    template: dict[str, Any]
    verdict: SimulationVerdict
    confidence_score: float = Field(alias="confidenceScore")
    stage_summaries: list[dict[str, Any]] = Field(default_factory=list, alias="stageSummaries")
    signal_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="signalDiagnostics")
    risk_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="riskDiagnostics")
    exit_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="exitDiagnostics")
    order_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="orderDiagnostics")
    trade_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="tradeDiagnostics")
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    generated_at: datetime = Field(alias="generatedAt")


class StudioSimulationReportSummaryResponse(StudioSimulationReportResponse):
    pass


class StudioSimulationRecommendationPatchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    run_id: str = Field(alias="runId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    applicable: bool = False
    reason: str
    summary: str | None = None
    candidate: dict[str, Any] | None = None
    patch: dict[str, Any] = Field(default_factory=dict)
    operations: list[dict[str, Any]] = Field(default_factory=list)
