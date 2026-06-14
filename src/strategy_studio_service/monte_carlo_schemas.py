"""Schemas for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


MonteCarloStatus = Literal["queued", "running", "completed", "failed", "cancelled", "blocked"]
MonteCarloSourceType = Literal["backtest", "backtest_batch", "studio_simulation"]


class StudioMonteCarloAnalysisCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    source_type: MonteCarloSourceType = Field(alias="sourceType")
    source_run_id: str = Field(alias="sourceRunId")
    profile: str = "deployment_readiness"
    seed: int = 20260613
    iteration_count: int = Field(default=2000, ge=100, le=20000, alias="iterationCount")
    methods: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    stress: dict[str, Any] = Field(default_factory=dict)
    position_sizing: dict[str, Any] = Field(default_factory=dict, alias="positionSizing")

    @model_validator(mode="after")
    def _validate_request(self) -> "StudioMonteCarloAnalysisCreateRequest":
        if not str(self.source_run_id or "").strip():
            raise ValueError("sourceRunId is required")
        if not self.methods:
            if self.source_type == "backtest_batch":
                self.methods = ["parameter_plateau", "rolling_window", "combined_verdict"]
            elif self.source_type == "studio_simulation":
                self.methods = ["execution_stress", "risk_rule_stress", "parameter_fragility"]
            else:
                self.methods = [
                    "trade_reshuffle",
                    "trade_bootstrap",
                    "daily_block_bootstrap",
                    "cost_stress",
                    "risk_of_ruin",
                    "position_sizing",
                    "intraday_stop_rules",
                ]
        return self


class StudioMonteCarloAnalysisSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    analysis_id: str = Field(alias="analysisId")
    source_type: str = Field(alias="sourceType")
    source_run_id: str = Field(alias="sourceRunId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    status: MonteCarloStatus
    progress: float = 0.0
    seed: int
    iteration_count: int = Field(alias="iterationCount")
    input_hash: str | None = Field(default=None, alias="inputHash")
    algorithm_version: str = Field(default="mc.v1", alias="algorithmVersion")
    verdict: str | None = None
    reliability_score: float | None = Field(default=None, alias="reliabilityScore")
    error: str | None = None
    created_at: datetime = Field(alias="createdAt")
    started_at: datetime | None = Field(default=None, alias="startedAt")
    finished_at: datetime | None = Field(default=None, alias="finishedAt")
    updated_at: datetime = Field(alias="updatedAt")


class StudioMonteCarloAnalysesResponse(BaseModel):
    items: list[StudioMonteCarloAnalysisSummary] = Field(default_factory=list)
    total: int = 0


class StudioMonteCarloAnalysisResponse(BaseModel):
    analysis: StudioMonteCarloAnalysisSummary


class StudioMonteCarloReportResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    analysis_id: str = Field(alias="analysisId")
    report: dict[str, Any]


class StudioBacktestMonteCarloCompareMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    status: str
    analysis_id: str | None = Field(default=None, alias="analysisId")
    reliability_score: float | None = Field(default=None, alias="reliabilityScore")
    sample_status: str | None = Field(default=None, alias="sampleStatus")
    trade_count: int | None = Field(default=None, alias="tradeCount")
    original_pnl_percentile: float | None = Field(default=None, alias="originalPnlPercentile")
    original_max_drawdown_percentile: float | None = Field(default=None, alias="originalMaxDrawdownPercentile")
    expectancy_ci_low: float | None = Field(default=None, alias="expectancyCiLow")
    expectancy_ci_high: float | None = Field(default=None, alias="expectancyCiHigh")
    sharpe_ci_low: float | None = Field(default=None, alias="sharpeCiLow")
    sharpe_ci_high: float | None = Field(default=None, alias="sharpeCiHigh")
    profit_factor_ci_low: float | None = Field(default=None, alias="profitFactorCiLow")
    profit_factor_ci_high: float | None = Field(default=None, alias="profitFactorCiHigh")
    p50_max_drawdown_pct: float | None = Field(default=None, alias="p50MaxDrawdownPct")
    p90_max_drawdown_pct: float | None = Field(default=None, alias="p90MaxDrawdownPct")
    p95_max_drawdown_pct: float | None = Field(default=None, alias="p95MaxDrawdownPct")
    p99_max_drawdown_pct: float | None = Field(default=None, alias="p99MaxDrawdownPct")
    current_ruin_probability: float | None = Field(default=None, alias="currentRuinProbability")
    cost_stress_break_even_slippage_ticks: float | None = Field(default=None, alias="costStressBreakEvenSlippageTicks")
    cost_stress_worst_pnl_pct: float | None = Field(default=None, alias="costStressWorstPnlPct")
    overfit_risk: str | None = Field(default=None, alias="overfitRisk")
