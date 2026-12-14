"""Pydantic schemas for the Strategy Spec service."""

from __future__ import annotations

from typing import Any
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from ati_shared_sdk.common.ml_strategy_package import (
    MlObservationGateThresholds,
    MlObservationReportEnvelope,
    MlPaperGateThresholds,
    MlPaperReportEnvelope,
)
from ati_shared_sdk.common.schemas import StrategyPackageBundle, StrategySpecDocument
from ati_shared_sdk.common.spec_compatibility import SpecUpgradeGuidance, SpecUpgradeStep


class StrategySpecUpgradeStepResponse(SpecUpgradeStep):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class StrategySpecUpgradeGuidanceResponse(SpecUpgradeGuidance):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    steps: list[StrategySpecUpgradeStepResponse] = Field(min_length=1)


class MlObservationGateThresholdsResponse(MlObservationGateThresholds):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class MlPaperGateThresholdsResponse(MlPaperGateThresholds):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class StrategySpecImportIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    severity: Literal["error", "warning"] = "error"
    path: str
    message: str


class StrategySpecImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    bundle: StrategyPackageBundle
    source: Literal["manual_upload", "cloud_release", "inline_json", "local_user"] = "inline_json"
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
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: int
    package_key: str = Field(alias="packageKey")
    name: str
    description: str | None = None
    schema_version: str = Field(alias="schemaVersion")
    package_type: str = Field(alias="packageType")
    lifecycle_status: str = Field(alias="lifecycleStatus")
    source_type: str = Field(alias="sourceType")
    usage: Literal["GENERAL", "SCREENER"] = "GENERAL"
    latest_version_id: int | None = Field(default=None, alias="latestVersionId")
    latest_version_no: int | None = Field(default=None, alias="latestVersionNo")
    latest_version_label: str | None = Field(default=None, alias="latestVersionLabel")
    latest_remote_version_label: str | None = Field(default=None, alias="latestRemoteVersionLabel")
    latest_spec_hash: str | None = Field(default=None, alias="latestSpecHash")
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecPackageListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecPackageSummary] = Field(default_factory=list)


class StrategySpecVersionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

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
    remote_workflow_id: str | None = Field(default=None, alias="remoteWorkflowId")
    remote_package_key: str | None = Field(default=None, alias="remotePackageKey")
    remote_version_label: str | None = Field(default=None, alias="remoteVersionLabel")
    remote_published_at: str | None = Field(default=None, alias="remotePublishedAt")
    update_channel: str | None = Field(default=None, alias="updateChannel")
    installed_from_release_uri: str | None = Field(default=None, alias="installedFromReleaseUri")
    import_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="importDiagnostics")
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategySpecPackageDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    package: StrategySpecPackageSummary
    agent_strategy: bool = Field(default=False, alias="agentStrategy")
    agent_provider_required: bool = Field(default=False, alias="agentProviderRequired")
    screener_strategy: dict[str, Any] | None = Field(default=None, alias="screenerStrategy")


class StrategySpecUpdateCheckItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    package_id: int = Field(alias="packageId")
    package_key: str = Field(alias="packageKey")
    local_version_label: str | None = Field(default=None, alias="localVersionLabel")
    current_version_label: str | None = Field(default=None, alias="currentVersionLabel")
    current_workflow_version: int | None = Field(default=None, alias="currentWorkflowVersion")
    remote_version_label: str | None = Field(default=None, alias="remoteVersionLabel")
    remote_workflow_version: int | None = Field(default=None, alias="remoteWorkflowVersion")
    local_spec_hash: str | None = Field(default=None, alias="localSpecHash")
    remote_spec_hash: str | None = Field(default=None, alias="remoteSpecHash")
    update_reason: Literal["remote_version_newer", "spec_content_changed"] | None = Field(
        default=None,
        alias="updateReason",
    )
    remote_published_at: str | None = Field(default=None, alias="remotePublishedAt")
    has_update: bool = Field(alias="hasUpdate")
    download_url: str | None = Field(default=None, alias="downloadUrl")
    release_notes: str | None = Field(default=None, alias="releaseNotes")
    error: str | None = None
    upgrade_guidance: StrategySpecUpgradeGuidanceResponse | None = Field(
        default=None,
        alias="upgradeGuidance",
    )

    @field_validator("upgrade_guidance", mode="before")
    @classmethod
    def _coerce_upgrade_guidance(cls, value: Any) -> Any:
        if isinstance(value, SpecUpgradeGuidance):
            return value.model_dump(by_alias=True)
        return value


class StrategySpecUpdateCheckRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_ids: list[int] = Field(default_factory=list, alias="packageIds")
    cloud_base_url: str | None = Field(default=None, alias="cloudBaseUrl")
    channel: str | None = None


class StrategySpecUpdateCheckResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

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


class StrategySpecDeploymentDetailBundle(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    manifest: dict[str, Any] = Field(default_factory=dict)
    normalized_spec: dict[str, Any] = Field(default_factory=dict, alias="normalizedSpec")
    compiled_spec: dict[str, Any] = Field(default_factory=dict, alias="compiledSpec")
    ui_layout: dict[str, Any] = Field(default_factory=dict, alias="uiLayout")
    compile_diagnostics: dict[str, Any] = Field(default_factory=dict, alias="compileDiagnostics")
    simulation_summary: dict[str, Any] = Field(default_factory=dict, alias="simulationSummary")
    runtime_baseline: dict[str, Any] | None = Field(default=None, alias="runtimeBaseline")
    release_metadata: dict[str, Any] = Field(default_factory=dict, alias="releaseMetadata")
    compatibility_reports: list[dict[str, Any]] = Field(default_factory=list, alias="compatibilityReports")


class MlStrategyArtifactSummary(BaseModel):
    """Hash-only projection of a packaged ML artifact.

    Executable payloads and model parameters deliberately never leave the
    Strategy Spec service through the browser-facing overview endpoint.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    role: str
    artifact_type: str = Field(alias="artifactType")
    schema_version: str = Field(alias="schemaVersion")
    content_hash: str = Field(alias="contentHash")


class MlStrategyDeploymentOverviewResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment: "StrategySpecDeploymentSummary"
    model_strategy_id: str = Field(alias="modelStrategyId")
    research_run_id: str = Field(alias="researchRunId")
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    research_track: Literal[
        "SUPERVISED_TABULAR", "SUPERVISED_SEQUENCE", "OFFLINE_RL"
    ] = Field(alias="researchTrack")
    package_stage: Literal["SHADOW_CANDIDATE", "PAPER_CANDIDATE", "RELEASED"] = Field(
        alias="packageStage"
    )
    execution_mode: Literal["SHADOW", "PAPER"] = Field(alias="executionMode")
    package_hash: str = Field(alias="packageHash")
    quarantine_status: Literal["VERIFIED", "BLOCKED"] = Field(
        alias="quarantineStatus"
    )
    activation: dict[str, Any] = Field(default_factory=dict)
    observation_thresholds: MlObservationGateThresholdsResponse = Field(
        alias="observationThresholds"
    )
    paper_thresholds: MlPaperGateThresholdsResponse | None = Field(
        default=None, alias="paperThresholds"
    )
    runtime: dict[str, Any]
    upstream_strategy: dict[str, Any] | None = Field(
        default=None, alias="upstreamStrategy"
    )
    artifacts: list[MlStrategyArtifactSummary]
    authority_boundaries: list[str] = Field(alias="authorityBoundaries")

    @field_validator("observation_thresholds", "paper_thresholds", mode="before")
    @classmethod
    def _coerce_gate_thresholds(cls, value: Any) -> Any:
        if isinstance(value, (MlObservationGateThresholds, MlPaperGateThresholds)):
            return value.model_dump(by_alias=True)
        return value


class MlObservationReportSealRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    research_run_id: str = Field(alias="researchRunId", min_length=1)


class MlStrategyRollbackRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    expected_deployment_version: int = Field(alias="expectedDeploymentVersion", ge=1)


class MlObservationReportSealResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    envelope: MlObservationReportEnvelope


class MlPaperReportSealResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    envelope: MlPaperReportEnvelope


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
    runtime_baseline: dict[str, Any] | None = Field(default=None, alias="runtimeBaseline")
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


class StrategySpecBrokerCompatibility(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    adapter_id: str = Field(alias="adapterId")
    environment: str
    supported_asset_classes: list[str] = Field(
        default_factory=list,
        alias="supportedAssetClasses",
    )
    requested_asset_classes: list[str] = Field(
        default_factory=list,
        alias="requestedAssetClasses",
    )
    requested_symbols: list[str] = Field(default_factory=list, alias="requestedSymbols")
    compatible: bool | None = None
    requires_symbol_change: bool = Field(default=False, alias="requiresSymbolChange")
    default_asset_class: str | None = Field(default=None, alias="defaultAssetClass")
    recommended_symbols: list[str] = Field(
        default_factory=list,
        alias="recommendedSymbols",
    )


class StrategySpecCloudBacktestMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    total_pnl: float | None = Field(default=None, alias="totalPnl")
    annualized_return: float | None = Field(default=None, alias="annualizedReturn")
    sharpe_ratio: float | None = Field(default=None, alias="sharpeRatio")


class StrategySpecCloudWorkflowSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    workflow_id: str = Field(alias="workflowId")
    name: str
    description: str | None = None
    category: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: str | None = None
    publishable: bool = False
    bound_strategy_id: str | None = Field(default=None, alias="boundStrategyId")
    bound_strategy_name: str | None = Field(default=None, alias="boundStrategyName")
    online: bool = False
    symbol: str | None = None
    timeframe: str | None = None
    version_number: int | None = Field(default=None, alias="versionNumber")
    source_type: str | None = Field(default=None, alias="sourceType")
    source_audit_id: str | None = Field(default=None, alias="sourceAuditId")
    source_audit_title: str | None = Field(default=None, alias="sourceAuditTitle")
    source_branch_title: str | None = Field(default=None, alias="sourceBranchTitle")
    latest_backtest: StrategySpecCloudBacktestMetrics | None = Field(default=None, alias="latestBacktest")
    updated_at: str | None = Field(default=None, alias="updatedAt")
    requested_symbols: list[str] = Field(default_factory=list, alias="requestedSymbols")
    requested_asset_classes: list[str] = Field(
        default_factory=list,
        alias="requestedAssetClasses",
    )
    adapter_compatibility: StrategySpecBrokerCompatibility | None = Field(
        default=None,
        alias="adapterCompatibility",
    )


class StrategySpecCloudWorkflowListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecCloudWorkflowSummary] = Field(default_factory=list)


class StrategySpecCloudWorkflowImportRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str = Field(alias="workflowId")
    overwrite_existing: bool = Field(default=False, alias="overwriteExisting")
    acknowledge_adapter_compatibility: bool = Field(
        default=False,
        alias="acknowledgeAdapterCompatibility",
    )


class StrategySpecDeploymentCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    runtime_profile_key: str = Field(default="strategy-spec-service-default", alias="runtimeProfileKey")
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    runtime_override: dict[str, object] = Field(default_factory=dict, alias="runtimeOverride")
    deployment_type: Literal["FIXED_SYMBOL", "SCREENER_ONE_SHOT"] = Field(
        default="FIXED_SYMBOL", alias="deploymentType"
    )
    screener_binding: "StrategySpecScreenerBinding | None" = Field(
        default=None, alias="screenerBinding"
    )


class StrategySpecScreenerBinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    screener_id: str = Field(alias="screenerId", min_length=1, max_length=191)
    screener_revision: int = Field(alias="screenerRevision", gt=0)
    selection_policy: Literal["FIRST_QUALIFIED", "BEST_RANKED"] = Field(
        default="FIRST_QUALIFIED", alias="selectionPolicy"
    )
    deadline_at: str | None = Field(default=None, alias="deadlineAt")


class StrategySpecOneShotCandidateEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    # The screener publisher includes this envelope discriminator. Keep a
    # v1 default for retained snapshots/internal typed construction, while
    # rejecting unknown wire versions rather than ignoring arbitrary extras.
    schema_version: Literal["screeners.one-shot-candidate.v1"] = Field(
        default="screeners.one-shot-candidate.v1", alias="schemaVersion"
    )

    event_id: str = Field(alias="eventId", min_length=1, max_length=191)
    candidate_id: str = Field(alias="candidateId", min_length=1, max_length=191)
    screener_id: str = Field(alias="screenerId", min_length=1, max_length=191)
    screener_revision: int = Field(alias="screenerRevision", gt=0)
    symbol: str = Field(min_length=1, max_length=191)
    symbol_key: str = Field(alias="symbolKey", min_length=1, max_length=191)
    qualified_at: str = Field(alias="qualifiedAt", min_length=1)
    selection_rank: int = Field(default=0, alias="selectionRank", ge=0)
    snapshot_version: int = Field(default=1, alias="snapshotVersion", gt=0)
    contract: dict[str, object] = Field(default_factory=dict)
    fields: dict[str, object] = Field(default_factory=dict)


class StrategySpecScreenerDeploymentRequest(BaseModel):
    """Fail-closed contract used only by the local Screeners service."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_id: int = Field(alias="packageId", gt=0)
    version_id: int = Field(alias="versionId", gt=0)
    deployment_template_id: str = Field(alias="deploymentTemplateId", min_length=1)
    runtime_profile_key: str = Field(
        default="strategy-spec-service-default", alias="runtimeProfileKey", min_length=1
    )
    symbol: str = Field(min_length=1, max_length=191)
    event_id: str = Field(alias="eventId", min_length=1, max_length=191)
    screener_id: str = Field(alias="screenerId", min_length=1, max_length=191)
    definition_revision: int = Field(alias="definitionRevision", gt=0)
    actor: str = Field(min_length=1, max_length=191)
    mode: Literal["MANUAL", "AUTO_PAPER"] = "MANUAL"
    paper_only: Literal[True] = Field(default=True, alias="paperOnly")
    max_active_deployments: int = Field(
        default=3, alias="maxActiveDeployments", ge=1, le=100
    )
    per_symbol_cooldown_seconds: int = Field(
        default=1800, alias="perSymbolCooldownSeconds", ge=0, le=604800
    )


class StrategySpecScreenerDeploymentResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    deployment: "StrategySpecDeploymentSummary"
    deduplicated: bool = False
    started: Literal[False] = False


class StrategySpecDeploymentUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    version_id: int | None = Field(default=None, alias="versionId")
    runtime_profile_key: str | None = Field(default=None, alias="runtimeProfileKey")
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    runtime_override: dict[str, object] | None = Field(default=None, alias="runtimeOverride")
    expected_deployment_version: int | None = Field(
        default=None, alias="expectedDeploymentVersion", ge=1
    )
    expected_spec_hash: str | None = Field(default=None, alias="expectedSpecHash", min_length=1, max_length=128)


class StrategySpecDeploymentSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_id: int = Field(alias="deploymentId")
    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    package_type: str = Field(
        default="STRATEGY_DEFINITION_PACKAGE", alias="packageType"
    )
    deployment_version: int = Field(alias="deploymentVersion")
    version_no: int = Field(alias="versionNo")
    version_label: str = Field(alias="versionLabel")
    runtime_profile_key: str = Field(alias="runtimeProfileKey")
    status: str
    entries_paused: bool = Field(default=False, alias="entriesPaused")
    run_id: str | None = Field(default=None, alias="runId")
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    runtime_override: dict[str, object] = Field(default_factory=dict, alias="runtimeOverride")
    runtime_state: dict[str, object] = Field(default_factory=dict, alias="runtimeState")
    subscription_bindings: list[dict[str, object]] = Field(
        default_factory=list,
        alias="subscriptionBindings",
    )
    compatibility_snapshot: dict[str, object] = Field(default_factory=dict, alias="compatibilitySnapshot")
    deployment_validation: dict[str, object] = Field(default_factory=dict, alias="deploymentValidation")
    requires_deployment_update: bool = Field(
        default=False,
        alias="requiresDeploymentUpdate",
    )
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    stopped_at: str | None = Field(default=None, alias="stoppedAt")
    last_heartbeat_at: str | None = Field(default=None, alias="lastHeartbeatAt")
    deployment_type: str = Field(default="FIXED_SYMBOL", alias="deploymentType")
    screener_id: str | None = Field(default=None, alias="screenerId")
    screener_revision: int | None = Field(default=None, alias="screenerRevision")
    selection_policy: str | None = Field(default=None, alias="selectionPolicy")
    one_shot_state: str | None = Field(default=None, alias="oneShotState")
    deadline_at: str | None = Field(default=None, alias="deadlineAt")
    armed_at: str | None = Field(default=None, alias="armedAt")
    assigned_symbol: str | None = Field(default=None, alias="assignedSymbol")
    assigned_symbol_key: str | None = Field(default=None, alias="assignedSymbolKey")
    assigned_candidate_id: str | None = Field(default=None, alias="assignedCandidateId")
    assigned_event_id: str | None = Field(default=None, alias="assignedEventId")
    assigned_contract: dict[str, object] = Field(default_factory=dict, alias="assignedContract")
    assigned_at: str | None = Field(default=None, alias="assignedAt")
    completion_reason: str | None = Field(default=None, alias="completionReason")
    one_shot_version: int = Field(default=0, alias="oneShotVersion")


class StrategySpecDeploymentEntriesRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    paused: bool
    expected_deployment_version: int = Field(ge=1, alias="expectedDeploymentVersion")


class StrategySpecDeploymentStartResponse(BaseModel):
    """Small acknowledgement for the state-only start command."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    deployment_id: int = Field(alias="deploymentId")
    status: Literal["running"] = "running"
    accepted: bool = True


class StrategySpecDeploymentListItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_id: int = Field(alias="deploymentId")
    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    package_type: str = Field(
        default="STRATEGY_DEFINITION_PACKAGE", alias="packageType"
    )
    deployment_version: int = Field(alias="deploymentVersion")
    version_no: int = Field(alias="versionNo")
    version_label: str = Field(alias="versionLabel")
    runtime_profile_key: str = Field(alias="runtimeProfileKey")
    status: str
    entries_paused: bool = Field(default=False, alias="entriesPaused")
    run_id: str | None = Field(default=None, alias="runId")
    symbol_override: str | None = Field(default=None, alias="symbolOverride")
    symbol: str | None = None
    subscription_bindings: list[dict[str, object]] = Field(
        default_factory=list, alias="subscriptionBindings"
    )
    runtime_state: dict[str, object] = Field(default_factory=dict, alias="runtimeState")
    requires_deployment_update: bool = Field(
        default=False,
        alias="requiresDeploymentUpdate",
    )
    created_at: str | None = Field(default=None, alias="createdAt")
    updated_at: str | None = Field(default=None, alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    stopped_at: str | None = Field(default=None, alias="stoppedAt")
    last_heartbeat_at: str | None = Field(default=None, alias="lastHeartbeatAt")
    deployment_type: str = Field(default="FIXED_SYMBOL", alias="deploymentType")
    one_shot_state: str | None = Field(default=None, alias="oneShotState")
    screener_id: str | None = Field(default=None, alias="screenerId")
    assigned_symbol: str | None = Field(default=None, alias="assignedSymbol")


class StrategySpecDeploymentListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecDeploymentListItem] = Field(default_factory=list)


class StrategySpecRuntimeEventSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: int
    package_id: int | None = Field(default=None, alias="packageId")
    version_id: int | None = Field(default=None, alias="versionId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    run_id: str | None = Field(default=None, alias="runId")
    event_scope: str = Field(alias="eventScope")
    event_type: str = Field(alias="eventType")
    event_name: str = Field(alias="eventName")
    trace_type: str | None = Field(default=None, alias="traceType")
    trace_id: str | None = Field(default=None, alias="traceId")
    node_id: str | None = Field(default=None, alias="nodeId")
    order_id: int | None = Field(default=None, alias="orderId")
    position_group_id: int | None = Field(default=None, alias="positionGroupId")
    correlation_id: str | None = Field(default=None, alias="correlationId")
    severity: str
    payload: dict[str, object] = Field(default_factory=dict)
    occurred_at: str | None = Field(default=None, alias="occurredAt")


class StrategySpecRuntimeEventListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)


class StrategySpecRuntimeParityShadowResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_version: Literal["unified-runtime-shadow-result.v1"] = Field(alias="schemaVersion")
    authority_mode: Literal["shadow"] = Field(alias="authorityMode")
    runner_environment: Literal["paper"] = Field(alias="runnerEnvironment")
    adapter_id: str | None = Field(default=None, alias="adapterId")
    status: Literal["not_configured", "captured", "failed"]
    artifact: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class StrategySpecRuntimeLogGroupsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    subscription: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)
    processing: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)
    signal: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)
    risk: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)
    order: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list)


class StrategySpecRuntimeSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    active_deployment_count: int = Field(alias="activeDeploymentCount")
    deployment_count: int = Field(alias="deploymentCount")
    package_count: int = Field(alias="packageCount")
    latest_events: list[StrategySpecRuntimeEventSummary] = Field(default_factory=list, alias="latestEvents")


class StrategySpecRuntimeRuleIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    severity: Literal["error", "warning"]
    path: str
    message: str


class StrategySpecRiskEESpecPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    risk_management_spec: dict[str, Any] | None = Field(default=None, alias="riskManagementSpec")
    exit_engine_spec: dict[str, Any] | None = Field(default=None, alias="exitEngineSpec")


class StrategySpecRiskEEValidationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    ok: bool
    issues: list[StrategySpecRuntimeRuleIssue] = Field(default_factory=list)


class StrategySpecRuntimeRuleDisplaySection(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    title: str
    status: str
    lines: list[str] = Field(default_factory=list)


class StrategySpecRiskEditableFields(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    risk_spec_id: str | None = Field(default=None, alias="riskSpecId")
    mode: str | None = None
    max_risk_per_trade: float | None = Field(default=None, alias="maxRiskPerTrade")
    daily_max_loss: float | None = Field(default=None, alias="dailyMaxLoss")


class StrategySpecEEEditableFields(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    ee_spec_id: str | None = Field(default=None, alias="eeSpecId")
    timeframe: str | None = None
    hard_stop_value: float | None = Field(default=None, alias="hardStopValue")
    take_profit_rr: float | None = Field(default=None, alias="takeProfitRR")
    break_even_monitor_timeframe: str | None = Field(default=None, alias="breakEvenMonitorTimeframe")
    trailing_monitor_timeframe: str | None = Field(default=None, alias="trailingMonitorTimeframe")


class StrategySpecEditableThreshold(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", allow_inf_nan=False)
    key: str
    value: float = Field(strict=True)
    section: Literal["risk", "ee"] | None = None
    rule: str | None = None
    parameter: str | None = None
    unit: str | None = None
    minimum: float | None = None
    exclusive_minimum: bool = Field(default=False, alias="exclusiveMinimum")
    integer: bool = False


class StrategySpecRiskEEEditablePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    risk: StrategySpecRiskEditableFields
    ee: StrategySpecEEEditableFields
    thresholds: list[StrategySpecEditableThreshold] = Field(default_factory=list)


class StrategySpecRiskEditableFieldsRequest(StrategySpecRiskEditableFields):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class StrategySpecEEEditableFieldsRequest(StrategySpecEEEditableFields):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class StrategySpecRiskEEEditablePayloadRequest(StrategySpecRiskEEEditablePayload):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    risk: StrategySpecRiskEditableFieldsRequest
    ee: StrategySpecEEEditableFieldsRequest


class StrategySpecRiskEEEditableApplyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    kind: Literal["risk", "ee"]
    editable: StrategySpecRiskEEEditablePayloadRequest
    note: str | None = None


class StrategySpecRiskEESummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    _effective: StrategySpecRiskEESpecPayload | None = PrivateAttr(default=None)

    deployment_id: int = Field(alias="deploymentId")
    deployment_version: int = Field(alias="deploymentVersion")
    version_id: int = Field(alias="versionId")
    spec_hash: str | None = Field(default=None, alias="specHash")
    source: Literal["base_spec", "deployment_overlay"] = "base_spec"
    supports_hot_reload: bool = Field(default=True, alias="supportsHotReload")
    requires_deployment_update: bool = Field(default=False, alias="requiresDeploymentUpdate")
    display: dict[str, StrategySpecRuntimeRuleDisplaySection]
    editable: StrategySpecRiskEEEditablePayload
    validation: StrategySpecRiskEEValidationResponse
    upgrade_guidance: SpecUpgradeGuidance | None = Field(default=None, alias="upgradeGuidance")

    @property
    def effective(self) -> StrategySpecRiskEESpecPayload:
        if self._effective is None:
            raise AttributeError("effective")
        return self._effective


class StrategySpecRiskEEOverlayRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    risk_management_spec: dict[str, Any] | None = Field(default=None, alias="riskManagementSpec")
    exit_engine_spec: dict[str, Any] | None = Field(default=None, alias="exitEngineSpec")
    note: str | None = None


class StrategySpecRiskEEApplyResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    deployment: StrategySpecDeploymentSummary
    summary: StrategySpecRiskEESummaryResponse


class StrategySpecPerformanceSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    package_count: int = Field(alias="packageCount")
    version_count: int = Field(alias="versionCount")
    deployment_count: int = Field(alias="deploymentCount")
    active_deployment_count: int = Field(alias="activeDeploymentCount")
    total_realized_pnl: float | None = Field(default=None, alias="totalRealizedPnl")
    total_unrealized_pnl: float | None = Field(default=None, alias="totalUnrealizedPnl")
    total_trade_count: int = Field(default=0, alias="totalTradeCount")
    quality: dict[str, Any] = Field(default_factory=dict)
    reporting_scope: dict[str, Any] | None = Field(default=None, alias="reportingScope")


class StrategySpecDeploymentPerformanceSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_id: int = Field(alias="deploymentId")
    package_id: int = Field(alias="packageId")
    version_id: int = Field(alias="versionId")
    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    version_label: str = Field(alias="versionLabel")
    status: str
    symbol: str | None = None
    run_id: str | None = Field(default=None, alias="runId")
    net_pnl: float | None = Field(default=None, alias="netPnl")
    realized_pnl: float | None = Field(default=None, alias="realizedPnl")
    unrealized_pnl: float | None = Field(default=None, alias="unrealizedPnl")
    commission: float | None = Field(default=None)
    trade_count: int = Field(default=0, alias="tradeCount")
    filled_order_count: int = Field(default=0, alias="filledOrderCount")
    win_rate: float | None = Field(default=None, alias="winRate")
    profit_factor: float | None = Field(default=None, alias="profitFactor")
    max_drawdown: float | None = Field(default=None, alias="maxDrawdown")
    sharpe: float | None = None
    open_position_group_count: int = Field(default=0, alias="openPositionGroupCount")
    closed_position_group_count: int = Field(default=0, alias="closedPositionGroupCount")
    last_heartbeat_at: str | None = Field(default=None, alias="lastHeartbeatAt")
    ledger_revision: str | None = Field(default=None, alias="ledgerRevision")
    calculation_version: str | None = Field(default=None, alias="calculationVersion")
    quality: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = Field(default=None, alias="updatedAt")
    reporting_scope: dict[str, Any] | None = Field(default=None, alias="reportingScope")


class StrategySpecDeploymentPerformanceRangeSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment_count: int = Field(default=0, alias="deploymentCount")
    active_deployment_count: int = Field(default=0, alias="activeDeploymentCount")
    total_net_pnl: float | None = Field(default=None, alias="totalNetPnl")
    total_realized_pnl: float | None = Field(default=None, alias="totalRealizedPnl")
    total_unrealized_pnl: float | None = Field(default=None, alias="totalUnrealizedPnl")
    total_commission: float | None = Field(default=None, alias="totalCommission")
    total_trade_count: int = Field(default=0, alias="totalTradeCount")
    total_filled_order_count: int = Field(default=0, alias="totalFilledOrderCount")
    quality: dict[str, Any] = Field(default_factory=dict)
    reporting_scope: dict[str, Any] | None = Field(default=None, alias="reportingScope")


class StrategySpecDeploymentPerformanceListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: list[StrategySpecDeploymentPerformanceSummary] = Field(default_factory=list)
    summary: StrategySpecDeploymentPerformanceRangeSummary = Field(
        default_factory=StrategySpecDeploymentPerformanceRangeSummary,
    )


class StrategySpecPerformanceDayPoint(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    date: str
    realized_pnl: float | None = Field(default=None, alias="realizedPnl")
    unrealized_pnl: float | None = Field(default=None, alias="unrealizedPnl")
    net_pnl: float | None = Field(default=None, alias="netPnl")
    trade_count: int = Field(default=0, alias="tradeCount")


class StrategySpecPerformanceOrderSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    order_id: int = Field(alias="orderId")
    package_version_id: int | None = Field(default=None, alias="packageVersionId")
    position_group_id: int | None = Field(default=None, alias="positionGroupId")
    symbol: str
    side: str | None = None
    status: str | None = None
    quantity: float | None = None
    filled_quantity: float | None = Field(default=None, alias="filledQuantity")
    avg_fill_price: float | None = Field(default=None, alias="avgFillPrice")
    realized_pnl: float | None = Field(default=None, alias="realizedPnl")
    unrealized_pnl: float | None = Field(default=None, alias="unrealizedPnl")
    commission: float | None = None
    intent_type: str | None = Field(default=None, alias="intentType")
    intent_id: str | None = Field(default=None, alias="intentId")
    signal_node_id: str | None = Field(default=None, alias="signalNodeId")
    correlation_id: str | None = Field(default=None, alias="correlationId")
    executed_at: str | None = Field(default=None, alias="executedAt")
    ledger_revision: str | None = Field(default=None, alias="ledgerRevision")
    calculation_version: str | None = Field(default=None, alias="calculationVersion")
    quality: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = Field(default=None, alias="updatedAt")
    metadata: dict[str, object] = Field(default_factory=dict)


class StrategySpecPositionGroupSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    position_group_id: int = Field(alias="positionGroupId")
    group_key: str | None = Field(default=None, alias="groupKey")
    symbol: str
    status: str
    net_quantity: float | None = Field(default=None, alias="netQuantity")
    realized_pnl: float | None = Field(default=None, alias="realizedPnl")
    unrealized_pnl: float | None = Field(default=None, alias="unrealizedPnl")
    opened_at: str | None = Field(default=None, alias="openedAt")
    closed_at: str | None = Field(default=None, alias="closedAt")
    metadata: dict[str, object] = Field(default_factory=dict)


class StrategySpecPerformanceDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    scope: str
    package_id: int | None = Field(default=None, alias="packageId")
    version_id: int | None = Field(default=None, alias="versionId")
    deployment_id: int | None = Field(default=None, alias="deploymentId")
    package_key: str | None = Field(default=None, alias="packageKey")
    package_name: str | None = Field(default=None, alias="packageName")
    version_label: str | None = Field(default=None, alias="versionLabel")
    deployment_status: str | None = Field(default=None, alias="deploymentStatus")
    realized_pnl: float | None = Field(default=None, alias="realizedPnl")
    unrealized_pnl: float | None = Field(default=None, alias="unrealizedPnl")
    commission: float | None = Field(default=None)
    net_pnl: float | None = Field(default=None, alias="netPnl")
    trade_count: int = Field(default=0, alias="tradeCount")
    filled_order_count: int = Field(default=0, alias="filledOrderCount")
    win_rate: float | None = Field(default=None, alias="winRate")
    profit_factor: float | None = Field(default=None, alias="profitFactor")
    max_drawdown: float | None = Field(default=None, alias="maxDrawdown")
    sharpe: float | None = None
    open_position_group_count: int = Field(default=0, alias="openPositionGroupCount")
    closed_position_group_count: int = Field(default=0, alias="closedPositionGroupCount")
    by_day: list[StrategySpecPerformanceDayPoint] = Field(default_factory=list, alias="byDay")
    recent_orders: list[StrategySpecPerformanceOrderSummary] = Field(default_factory=list, alias="recentOrders")
    position_groups: list[StrategySpecPositionGroupSummary] = Field(default_factory=list, alias="positionGroups")
    current_positions: list[dict[str, Any]] | None = Field(default=None, alias="currentPositions")
    current_positions_quality: dict[str, Any] = Field(
        default_factory=lambda: {"status": "UNAVAILABLE", "code": "NOT_REQUESTED"},
        alias="currentPositionsQuality",
    )
    range_start: str | None = Field(default=None, alias="rangeStart")
    range_end: str | None = Field(default=None, alias="rangeEnd")
    orders_page: int = Field(default=1, alias="ordersPage")
    orders_page_size: int = Field(default=20, alias="ordersPageSize")
    orders_total: int = Field(default=0, alias="ordersTotal")
    ledger_revision: str | None = Field(default=None, alias="ledgerRevision")
    calculation_version: str | None = Field(default=None, alias="calculationVersion")
    quality: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = Field(default=None, alias="updatedAt")
    reporting_scope: dict[str, Any] | None = Field(default=None, alias="reportingScope")


class StrategySpecDeploymentDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    deployment: StrategySpecDeploymentSummary
    runtime_log_groups: StrategySpecRuntimeLogGroupsResponse = Field(alias="runtimeLogGroups")
    performance: StrategySpecPerformanceDetailResponse
    by_day_performance: StrategySpecPerformanceDetailResponse = Field(alias="byDayPerformance")
    risk_ee_summary: StrategySpecRiskEESummaryResponse = Field(alias="riskEESummary")
    bundle: StrategySpecDeploymentDetailBundle

