"""Schemas for Strategy Studio simulation AI evaluation."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class StudioSimulationAiEvaluationGenerateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(default="strategy-simulation-evaluation-default", alias="templateId")
    include_events: int = Field(default=40, ge=0, le=200, alias="includeEvents")


class StudioSimulationAiEvaluationManualRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    template_id: str = Field(default="manual-simulation-evaluation", alias="templateId")
    evaluation: dict[str, Any]


class StudioSimulationAiEvaluationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(alias="runId")
    evaluation: dict[str, Any] | None = None


class StudioSimulationAiEvaluationGenerateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    run_id: str = Field(alias="runId")
    evaluation: dict[str, Any] | None = None
    error: str | None = None
