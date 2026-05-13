"""Pydantic schemas for the Strategy Spec service."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.common.schemas import StrategyPackageBundle


class StrategySpecImportIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    severity: Literal["error", "warning"] = "error"
    path: str
    message: str


class StrategySpecImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    bundle: StrategyPackageBundle
    source: Literal["manual_upload", "cloud_release", "inline_json"] = "inline_json"
    overwrite_existing: bool = Field(default=False, alias="overwriteExisting")


class StrategySpecImportSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_key: str = Field(alias="packageKey")
    version_label: str = Field(alias="versionLabel")
    schema_version: str = Field(alias="schemaVersion")
    spec_hash: str = Field(alias="specHash")
    workflow_name: str | None = Field(default=None, alias="workflowName")
    compatibility_report_count: int = Field(alias="compatibilityReportCount")


class StrategySpecImportResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    accepted: bool
    summary: StrategySpecImportSummary
    issues: list[StrategySpecImportIssue] = Field(default_factory=list)
