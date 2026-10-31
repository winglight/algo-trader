"""System-level API schemas for the Screeners service."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DependencyStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required: bool
    ready: bool
    code: str | None = None


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "not_ready"]
    dependencies: dict[str, DependencyStatus]


class ServiceCapabilitiesResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schemaVersion: Literal["screener.service-capabilities.v1"] = (
        "screener.service-capabilities.v1"
    )
    serviceVersion: str
    definitionSchemaVersions: list[str] = Field(
        default_factory=lambda: ["screener.definition.v1"]
    )
    physicalTaskSchemaVersions: list[str] = Field(
        default_factory=lambda: ["screener.physical-task.v1"]
    )
    adapterBindingImmutable: bool = False
    discoveryCombination: Literal["ALL"] = "ALL"
    filterCombination: Literal["ALL"] = "ALL"
    traceRetentionDays: int = 7


class RetentionResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dryRun: bool
    cutoff: str
    stageSymbolResults: int = 0
    runStages: int = 0
    candidates: int = 0
    symbolDisplayCache: int = 0
