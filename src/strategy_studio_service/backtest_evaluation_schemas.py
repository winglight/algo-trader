"""Schemas for Strategy Studio backtest AI evaluation."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class StudioBacktestAiEvaluationGenerateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(default="strategy-backtest-evaluation-default", alias="templateId")
    include_trades: int = Field(default=40, ge=0, le=200, alias="includeTrades")
    include_curves: bool = Field(default=True, alias="includeCurves")


class StudioBacktestAiEvaluationManualSaveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(default="manual", alias="templateId")
    evaluation: dict[str, Any]


class StudioBacktestAiEvaluationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    evaluation: dict[str, Any] | None = None


class StudioBacktestAiEvaluationGenerateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    run_id: str = Field(alias="runId")
    evaluation: dict[str, Any] | None = None
    error: str | None = None


class StudioBacktestAiEvaluationPatchResponse(BaseModel):
    """A reviewed, non-persisted Designer patch derived from an AI evaluation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    applicable: bool = False
    reason: str
    summary: str | None = None
    operations: list[dict[str, Any]] = Field(default_factory=list)
