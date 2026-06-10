from __future__ import annotations

import yaml
import pytest

from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.schemas import (
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioPresetValidateRequest,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioWorkflowDefinition,
)
from src.strategy_studio_service.service import StrategyStudioService


def _service(tmp_path) -> StrategyStudioService:
    return StrategyStudioService(
        workspace_store=StrategyStudioWorkspaceStore(tmp_path / "workspace.json"),
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )


def _legacy_workflow() -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-phase2-legacy",
            "name": "Phase2 Legacy",
            "status": "draft",
            "executionProfile": {"mode": "research", "symbol": "MNQ", "timeframe": "5m", "duration": "30d"},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 120},
                }
            ],
            "outputNodeId": "bars",
            "runtimeSpecs": {
                "riskSpec": {
                    "type": "NON_OPTION_RISK_SPEC",
                    "maxRiskPerTrade": 100,
                    "maxOpenPositions": 1,
                    "maxDailyLoss": 500,
                    "maxTradesPerDay": 5,
                },
                "eeSpec": {
                    "type": "NON_OPTION_EE_SPEC",
                    "scope": "asset",
                    "templates": [
                        {
                            "templateId": "FIXED_STOP_TAKE_PROFIT",
                            "params": {"stopLossPct": 0.005, "takeProfitPct": 0.01},
                        }
                    ],
                },
            },
        }
    )


class _WorkflowVersionUpdatedAtStore:
    def __init__(self, workflow: StrategyStudioWorkflowDefinition, source_workspace_id: str) -> None:
        self._workflow = workflow
        self._source_workspace_id = source_workspace_id
        self._version_updated_at = "2026-06-01T07:18:11+00:00"
        self._definition_updated_at = "2026-06-03T08:22:50+00:00"

    @property
    def updated_at(self) -> str:
        return self._definition_updated_at

    def get_workflow(self, workflow_id: str | None = None) -> tuple[StrategyStudioWorkflowDefinition, str]:
        if workflow_id not in (None, self._workflow.workflow_id):
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self._source_workspace_id

    async def get_current_version_state(self, workflow_id: str) -> tuple[int | None, str | None, bool, str | None]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return 3, self._version_updated_at, False, None

    async def get_latest_workflow_version_number(self, workflow_id: str) -> int:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return 3

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None, bool, str | None]:
        if workflow_id != self._workflow.workflow_id or version != 3:
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self._version_updated_at, False, None

    async def activate_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None, bool, str | None]:
        return await self.get_workflow_version(workflow_id, version)

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int,
        page_size: int,
        exclude_synced: bool,
    ) -> tuple[list[dict[str, object]], int]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return (
            [
                {
                    "version": 3,
                    "updatedAt": self._version_updated_at,
                    "syncedToPreset": False,
                    "syncedToPresetAt": None,
                }
            ],
            1,
        )


class _RecordingWorkflowVersionStore:
    def __init__(self, workflow: StrategyStudioWorkflowDefinition, source_workspace_id: str) -> None:
        self._workflow = workflow.model_copy(deep=True)
        self._source_workspace_id = source_workspace_id
        self._version = 3
        self.recorded_versions: list[bool] = []
        self.recorded_change_notes: list[str | None] = []

    @property
    def updated_at(self) -> str:
        return "2026-06-03T08:22:50+00:00"

    def get_workflow(self, workflow_id: str | None = None) -> tuple[StrategyStudioWorkflowDefinition, str]:
        if workflow_id not in (None, self._workflow.workflow_id):
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self._source_workspace_id

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        source_workspace_id: str,
        record_version: bool = True,
        change_note: str | None = None,
    ) -> str:
        self._workflow = workflow.model_copy(deep=True)
        self._source_workspace_id = source_workspace_id
        self.recorded_versions.append(record_version)
        self.recorded_change_notes.append(change_note)
        if record_version:
            self._version += 1
        return self.updated_at

    async def get_current_version_state(self, workflow_id: str) -> tuple[int | None, str | None, bool, str | None]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return self._version, self.updated_at, False, None

    async def get_latest_workflow_version_number(self, workflow_id: str) -> int:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return self._version

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None, bool, str | None]:
        if workflow_id != self._workflow.workflow_id or version != self._version:
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self.updated_at, False, None


def test_phase2_spec_template_api_service_methods(tmp_path) -> None:
    service = _service(tmp_path)

    risk = service.list_spec_templates("risk")
    ee = service.list_spec_templates("ee")

    assert any(item["ruleId"] == "max_risk_per_trade" for item in risk.items)
    assert any(item["templateId"] == "ee_template.scalping_fixed_rr" for item in ee.items)


def test_phase2_preset_validation_normalizes_legacy_runtime_specs(tmp_path) -> None:
    service = _service(tmp_path)
    payload = {
        "preset": {
            "id": "phase2_legacy",
            "version": "1.0.0",
            "name": "Phase2 Legacy",
            "lifecycle": {"status": "draft", "requires_review": True},
            "workflow": _legacy_workflow().model_dump(by_alias=True),
        }
    }

    response = service.validate_preset(
        StrategyStudioPresetValidateRequest(contentType="yaml", content=yaml.safe_dump(payload, sort_keys=False))
    )

    assert response.ok is True
    assert response.normalized_preset is not None
    runtime_specs = response.normalized_preset.workflow.runtime_specs
    assert runtime_specs.risk_spec["schemaVersion"] == "risk.v2"
    assert runtime_specs.ee_spec["schemaVersion"] == "ee.v2"
    assert runtime_specs.order_spec["schemaVersion"] == "order.v2"
    assert any(issue.path == "runtimeSpecs.eeSpec" for issue in response.issues)


@pytest.mark.asyncio
async def test_phase2_workflow_migration_returns_reviewable_diff(tmp_path) -> None:
    service = _service(tmp_path)
    workspace = service._workspace_store.get_workspace().model_copy(deep=True)
    workflow = _legacy_workflow()
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    service._workspace_store._workspaces = {workspace.workspace_id: workspace}
    service._workspace_store._selected_workspace_id = workspace.workspace_id

    response = await service.migrate_workflow_spec_v2(
        workflow.workflow_id,
        StrategyStudioSpecMigrationRequest(apply=False),
    )

    assert response.applied is False
    assert "runtimeSpecs.riskSpec" in response.changed_paths
    assert "runtimeSpecs.eeSpec" in response.changed_paths
    assert response.workflow is not None
    assert response.workflow.runtime_specs.risk_spec["schemaVersion"] == "risk.v2"
    assert response.before_spec_hash != response.after_spec_hash


def test_phase2_validate_and_preview_effective_runtime(tmp_path) -> None:
    service = _service(tmp_path)
    migrated, _, _, _ = service._migrate_workflow_runtime_specs(_legacy_workflow())

    validation = service.validate_risk_ee_spec(StrategyStudioRiskEEValidateRequest(workflow=migrated))
    preview = service.preview_effective_runtime(StrategyStudioEffectiveRuntimePreviewRequest(workflow=migrated))

    assert validation.ok is True
    assert preview.risk_management_spec["schemaVersion"] == "risk.v2"
    assert preview.exit_engine_spec is not None
    assert preview.exit_engine_spec["schemaVersion"] == "ee.v2"


def test_phase2_validate_accepts_frontend_ee_template_id(tmp_path) -> None:
    service = _service(tmp_path)
    migrated, _, _, _ = service._migrate_workflow_runtime_specs(_legacy_workflow())
    ee_spec = dict(migrated.runtime_specs.ee_spec)
    strategy_ee = dict(ee_spec["strategyEESpec"])
    strategy_ee["templateId"] = "ee_template.intraday_trend_atr_trailing"
    ee_spec["strategyEESpec"] = strategy_ee
    migrated.runtime_specs.ee_spec = ee_spec

    validation = service.validate_risk_ee_spec(StrategyStudioRiskEEValidateRequest(workflow=migrated))
    preview = service.preview_effective_runtime(StrategyStudioEffectiveRuntimePreviewRequest(workflow=migrated))

    assert validation.ok is True
    assert preview.exit_engine_spec is not None
    assert preview.exit_engine_spec["strategyEESpec"]["templateId"] == "ee_template.intraday_trend_atr_trailing"


@pytest.mark.asyncio
async def test_workflow_detail_uses_active_version_updated_at(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow = _legacy_workflow()
    workspace = store.get_workspace().model_copy(deep=True)
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    store._workspaces = {workspace.workspace_id: workspace}
    store._selected_workspace_id = workspace.workspace_id
    version_store = _WorkflowVersionUpdatedAtStore(workflow, workspace.workspace_id)
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    detail = await service.get_workflow_detail(workflow.workflow_id)
    versions = await service.list_workflow_versions(workflow.workflow_id, exclude_synced=False)
    activated = await service.activate_workflow_version(workflow.workflow_id, 3)

    assert detail.updated_at == "2026-06-01T07:18:11+00:00"
    assert versions.items[0].updated_at == detail.updated_at
    assert activated.updated_at == detail.updated_at


@pytest.mark.asyncio
async def test_workflow_runtime_config_change_records_new_version(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow = _legacy_workflow()
    workflow = StrategyStudioService(
        workspace_store=store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )._migrate_workflow_runtime_specs(workflow)[0]
    workspace = store.get_workspace().model_copy(deep=True)
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    store._workspaces = {workspace.workspace_id: workspace}
    store._selected_workspace_id = workspace.workspace_id

    async def _persist_workspace_for_test() -> str:
        return "2026-06-03T08:22:50+00:00"

    store._persist = _persist_workspace_for_test  # type: ignore[method-assign]
    version_store = _RecordingWorkflowVersionStore(workflow, workspace.workspace_id)
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    updated_workflow = workflow.model_copy(deep=True)
    updated_workflow.runtime_specs.risk_spec["rules"]["position"][0]["params"]["maxOpenPositions"] = 4
    saved = await service.save_workflow(updated_workflow, source_workspace_id=workspace.workspace_id)

    assert version_store.recorded_versions == [True]
    assert saved.active_version_number == 4


@pytest.mark.asyncio
async def test_workflow_save_records_change_note(tmp_path) -> None:
    store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json")
    workflow = _legacy_workflow()
    workspace = store.get_workspace().model_copy(deep=True)
    workspace.workflow_definitions = [workflow]
    workspace.selected_workflow_id = workflow.workflow_id
    store._workspaces = {workspace.workspace_id: workspace}
    store._selected_workspace_id = workspace.workspace_id

    async def _persist_workspace_for_test() -> str:
        return "2026-06-03T08:22:50+00:00"

    store._persist = _persist_workspace_for_test  # type: ignore[method-assign]
    version_store = _RecordingWorkflowVersionStore(workflow, workspace.workspace_id)
    service = StrategyStudioService(
        workspace_store=store,
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    updated_workflow = workflow.model_copy(deep=True)
    updated_workflow.description = "Workflow save with release notes"

    await service.save_workflow(
        updated_workflow,
        source_workspace_id=workspace.workspace_id,
        change_note="Adjusted TrendTracker thresholds for v4",
    )

    assert version_store.recorded_change_notes == ["Adjusted TrendTracker thresholds for v4"]
