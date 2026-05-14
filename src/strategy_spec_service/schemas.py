"""Pydantic schemas for the Strategy Spec service."""

from __future__ import annotations

from typing import Any
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.common.schemas import StrategyPackageBundle, StrategySpecDocument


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


class StrategySpecPackageSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: int
    package_key: str = Field(alias="packageKey")
    name: str
    description: str | None = None
    schema_version: str = Field(alias="schemaVersion")
    package_type: str = Field(alias="packageType")
    lifecycle_status: str = Field(alias="lifecycleStatus")
    source_type: str = Field(alias="sourceType")
    latest_version_id: int | None = Field(default=None, alias="latestVersionId")
    latest_version_label: str | None = Field(default=None, alias="latestVersionLabel")
    latest_spec_hash: str | None = Field(default=None, alias="latestSpecHash")
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecPackageListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StrategySpecPackageSummary] = Field(default_factory=list)


class StrategySpecVersionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: int
    package_id: int = Field(alias="packageId")
    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    version_no: int = Field(alias="versionNo")
    version_label: str = Field(alias="versionLabel")
    state: str
    schema_version: str = Field(alias="schemaVersion")
    spec_hash: str = Field(alias="specHash")
    compiler_version: str | None = Field(default=None, alias="compilerVersion")
    import_source: str = Field(alias="importSource")
    import_bundle_hash: str = Field(alias="importBundleHash")
    imported_at: str | None = Field(default=None, alias="importedAt")
    imported_by: str | None = Field(default=None, alias="importedBy")
    remote_package_key: str | None = Field(default=None, alias="remotePackageKey")
    remote_version_label: str | None = Field(default=None, alias="remoteVersionLabel")
    remote_published_at: str | None = Field(default=None, alias="remotePublishedAt")
    update_channel: str | None = Field(default=None, alias="updateChannel")
    installed_from_release_uri: str | None = Field(default=None, alias="installedFromReleaseUri")
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecPackageDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package: StrategySpecPackageSummary
    versions: list[StrategySpecVersionSummary] = Field(default_factory=list)


class StrategySpecUpdateCheckItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: int = Field(alias="packageId")
    package_key: str = Field(alias="packageKey")
    local_version_label: str | None = Field(default=None, alias="localVersionLabel")
    remote_version_label: str | None = Field(default=None, alias="remoteVersionLabel")
    remote_spec_hash: str | None = Field(default=None, alias="remoteSpecHash")
    remote_published_at: str | None = Field(default=None, alias="remotePublishedAt")
    has_update: bool = Field(alias="hasUpdate")
    download_url: str | None = Field(default=None, alias="downloadUrl")
    release_notes: str | None = Field(default=None, alias="releaseNotes")
    error: str | None = None


class StrategySpecUpdateCheckRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_ids: list[int] = Field(default_factory=list, alias="packageIds")
    cloud_base_url: str | None = Field(default=None, alias="cloudBaseUrl")
    channel: str | None = None


class StrategySpecUpdateCheckResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StrategySpecUpdateCheckItem] = Field(default_factory=list)


class StrategySpecInstallUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    cloud_base_url: str | None = Field(default=None, alias="cloudBaseUrl")
    target_version_label: str | None = Field(default=None, alias="targetVersionLabel")
    channel: str | None = None
    overwrite_existing: bool = Field(default=False, alias="overwriteExisting")


class StrategySpecInstallUpdateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    package: StrategySpecPackageSummary
    version: StrategySpecVersionSummary
    import_result: StrategySpecImportResponse = Field(alias="importResult")


class StrategySpecBundleResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    bundle: StrategyPackageBundle


class StrategySpecBundleSaveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    bundle: StrategyPackageBundle


class StrategySpecBundleSaveResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ok: bool
    package: StrategySpecPackageSummary
    version: StrategySpecVersionSummary
    import_result: StrategySpecImportResponse = Field(alias="importResult")


class StrategySpecCreateFromSpecRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_key: str = Field(alias="packageKey")
    version_label: str = Field(alias="versionLabel")
    name: str
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    release_notes: str | None = Field(default=None, alias="releaseNotes")
    normalized_spec: StrategySpecDocument = Field(alias="normalizedSpec")
    compiled_spec: dict[str, Any] = Field(default_factory=dict, alias="compiledSpec")
    ui_layout: dict[str, Any] = Field(default_factory=dict, alias="uiLayout")
    compile_diagnostics: dict[str, Any] = Field(
        default_factory=dict,
        alias="compileDiagnostics",
    )
    simulation_summary: dict[str, Any] = Field(
        default_factory=dict,
        alias="simulationSummary",
    )
    overwrite_existing: bool = Field(default=False, alias="overwriteExisting")


class StrategySpecCloudReleaseMetadata(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    package_key: str = Field(alias="packageKey")
    version_label: str = Field(alias="versionLabel")
    spec_hash: str = Field(alias="specHash")
    published_at: str | None = Field(default=None, alias="publishedAt")
    release_notes: str | None = Field(default=None, alias="releaseNotes")
    download_url: str | None = Field(default=None, alias="downloadUrl")
    bundle_download_url: str | None = Field(default=None, alias="bundleDownloadUrl")


class StrategySpecCloudWorkflowSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workflow_id: str = Field(alias="workflowId")
    name: str
    description: str | None = None
    category: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: str | None = None
    publishable: bool = False
    source_workspace_id: str = Field(alias="sourceWorkspaceId")
    bound_strategy_id: str | None = Field(default=None, alias="boundStrategyId")
    bound_strategy_name: str | None = Field(default=None, alias="boundStrategyName")
    online: bool = False
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecCloudWorkflowListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StrategySpecCloudWorkflowSummary] = Field(default_factory=list)


class StrategySpecCloudWorkflowImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str = Field(alias="workflowId")
    source_workspace_id: str | None = Field(default=None, alias="sourceWorkspaceId")
    overwrite_existing: bool = Field(default=True, alias="overwriteExisting")


class StrategySpecDeploymentCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    runtime_profile_key: str = Field(default="algo-trader-local-default", alias="runtimeProfileKey")
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    runtime_override: dict[str, object] = Field(default_factory=dict, alias="runtimeOverride")


class StrategySpecDeploymentSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    deployment_id: int = Field(alias="deploymentId")
    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    package_key: str = Field(alias="packageKey")
    version_label: str = Field(alias="versionLabel")
    runtime_profile_key: str = Field(alias="runtimeProfileKey")
    status: str
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    compatibility_snapshot: dict[str, object] = Field(default_factory=dict, alias="compatibilitySnapshot")
    deployment_validation: dict[str, object] = Field(default_factory=dict, alias="deploymentValidation")
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    stopped_at: str | None = Field(default=None, alias="stoppedAt")


class StrategySpecDeploymentListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StrategySpecDeploymentSummary] = Field(default_factory=list)


class StrategySpecRuntimeEventSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: int
    package_id: int | None = Field(default=None, alias="packageId")
    version_id: int | None = Field(default=None, alias="versionId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    event_scope: str = Field(alias="eventScope")
    event_type: str = Field(alias="eventType")
    event_name: str = Field(alias="eventName")
    severity: str
    payload: dict[str, object] = Field(default_factory=dict)
    occurred_at: str | None = Field(default=None, alias="occurredAt")


class StrategySpecRuntimeEventListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    items: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)


class StrategySpecRuntimeSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    active_deployment_count: int = Field(alias="activeDeploymentCount")
    deployment_count: int = Field(alias="deploymentCount")
    package_count: int = Field(alias="packageCount")
    latest_events: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list, alias="latestEvents")


class StrategySpecPerformanceSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_count: int = Field(alias="packageCount")
    version_count: int = Field(alias="versionCount")
    deployment_count: int = Field(alias="deploymentCount")
    active_deployment_count: int = Field(alias="activeDeploymentCount")
