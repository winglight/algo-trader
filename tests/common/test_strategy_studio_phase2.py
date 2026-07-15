from __future__ import annotations

import yaml
import pytest

from src.strategy_studio_service.repository import StrategyStudioWorkflowDefinitionStore
from src.strategy_studio_service.schemas import (
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioWorkflowDefinition,
)
from src.strategy_studio_service.service import StrategyStudioService


def _service(tmp_path) -> StrategyStudioService:
    return StrategyStudioService(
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


@pytest.mark.asyncio
async def test_guest_context_migration_is_removed(tmp_path) -> None:
    service = _service(tmp_path)

    with pytest.raises(RuntimeError, match="guest resource migration has been removed"):
        await service.migrate_guest_resources_to_admin(
            target_user_id="user_admin",
            target_tenant_id="tenant_admin",
        )


class _WorkflowVersionUpdatedAtStore:
    def __init__(self, workflow: StrategyStudioWorkflowDefinition) -> None:
        self._workflow = workflow
        self._version_updated_at = "2026-06-01T07:18:11+00:00"
        self._definition_updated_at = "2026-06-03T08:22:50+00:00"

    @property
    def updated_at(self) -> str:
        return self._definition_updated_at

    def get_workflow(self, workflow_id: str | None = None) -> StrategyStudioWorkflowDefinition:
        if workflow_id not in (None, self._workflow.workflow_id):
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True)

    def workflow_owner_scope(self, workflow_id: str) -> tuple[str, str]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return "user_admin", "tenant_admin"

    async def get_current_version_state(self, workflow_id: str) -> tuple[int | None, str | None]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return 3, self._version_updated_at

    async def get_latest_workflow_version_number(self, workflow_id: str) -> int:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return 3

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None]:
        if workflow_id != self._workflow.workflow_id or version != 3:
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self._version_updated_at

    async def activate_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None]:
        return await self.get_workflow_version(workflow_id, version)

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int,
        page_size: int,
    ) -> tuple[list[dict[str, object]], int]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return (
            [
                {
                    "version": 3,
                    "updatedAt": self._version_updated_at,
                }
            ],
            1,
        )


class _RecordingWorkflowVersionStore:
    def __init__(self, workflow: StrategyStudioWorkflowDefinition) -> None:
        self._workflow = workflow.model_copy(deep=True)
        self._version = 3
        self.recorded_versions: list[bool] = []
        self.recorded_change_notes: list[str | None] = []

    @property
    def updated_at(self) -> str:
        return "2026-06-03T08:22:50+00:00"

    def get_workflow(self, workflow_id: str | None = None) -> StrategyStudioWorkflowDefinition:
        if workflow_id not in (None, self._workflow.workflow_id):
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True)

    def workflow_owner_scope(self, workflow_id: str) -> tuple[str, str]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return "user_admin", "tenant_admin"

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        owner_user_id: str = "user_admin",
        tenant_id: str = "tenant_admin",
        record_version: bool = True,
        change_note: str | None = None,
    ) -> str:
        self._workflow = workflow.model_copy(deep=True)
        self.recorded_versions.append(record_version)
        self.recorded_change_notes.append(change_note)
        if record_version:
            self._version += 1
        return self.updated_at

    async def get_current_version_state(self, workflow_id: str) -> tuple[int | None, str | None]:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return self._version, self.updated_at

    async def get_latest_workflow_version_number(self, workflow_id: str) -> int:
        if workflow_id != self._workflow.workflow_id:
            raise KeyError(workflow_id)
        return self._version

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None]:
        if workflow_id != self._workflow.workflow_id or version != self._version:
            raise KeyError(workflow_id)
        return self._workflow.model_copy(deep=True), self.updated_at


def test_phase2_spec_template_api_service_methods(tmp_path) -> None:
    service = _service(tmp_path)

    risk = service.list_spec_templates("risk")
    ee = service.list_spec_templates("ee")

    assert any(item["ruleId"] == "max_risk_per_trade" for item in risk.items)
    assert any(item["templateId"] == "ee_template.scalping_fixed_rr" for item in ee.items)


@pytest.mark.asyncio
async def test_phase2_workflow_migration_returns_reviewable_diff(tmp_path) -> None:
    workflow = _legacy_workflow()
    workflow_store = StrategyStudioWorkflowDefinitionStore(tmp_path / "workflows.json")
    await workflow_store.initialize()
    await workflow_store.save_workflow(workflow)
    service = StrategyStudioService(
        workflow_store=workflow_store,
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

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
    workflow = _legacy_workflow()
    version_store = _WorkflowVersionUpdatedAtStore(workflow)
    service = StrategyStudioService(
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    detail = await service.get_workflow_detail(workflow.workflow_id)
    versions = await service.list_workflow_versions(workflow.workflow_id)
    activated = await service.activate_workflow_version(workflow.workflow_id, 3)

    assert detail.updated_at == "2026-06-01T07:18:11+00:00"
    assert versions.items[0].updated_at == detail.updated_at
    assert activated.updated_at == detail.updated_at


@pytest.mark.asyncio
async def test_activating_version_replaces_cached_spec_editor_draft(tmp_path) -> None:
    v1 = _legacy_workflow()
    v1.runtime_specs.ee_spec = {"eeSpecId": "version-1"}
    v2 = v1.model_copy(deep=True)
    v2.runtime_specs.ee_spec = {"eeSpecId": "version-2"}

    class _VersionStore:
        def __init__(self) -> None:
            self.current = v2.model_copy(deep=True)

        @property
        def updated_at(self) -> str:
            return "2026-06-03T08:22:50+00:00"

        def get_workflow(self, workflow_id: str | None = None) -> StrategyStudioWorkflowDefinition:
            assert workflow_id in (None, v1.workflow_id)
            return self.current.model_copy(deep=True)

        def workflow_owner_scope(self, workflow_id: str) -> tuple[str, str]:
            assert workflow_id == v1.workflow_id
            return "user_admin", "tenant_admin"

        async def get_workflow_from_repository(self, workflow_id: str):  # type: ignore[no-untyped-def]
            assert workflow_id == v1.workflow_id
            return self.current.model_copy(deep=True), "user_admin", "tenant_admin", self.updated_at

        async def activate_workflow_version(self, workflow_id: str, version: int):  # type: ignore[no-untyped-def]
            assert workflow_id == v1.workflow_id
            assert version == 1
            self.current = v1.model_copy(deep=True)
            return self.current.model_copy(deep=True), self.updated_at

    store = _VersionStore()
    service = StrategyStudioService(
        workflow_store=store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    service._workflow_drafts[v1.workflow_id] = v2.model_copy(deep=True)

    await service.activate_workflow_version(v1.workflow_id, 1)

    assert await service.get_workflow_spec_editor_draft(v1.workflow_id, "ee") == {"eeSpecId": "version-1"}


@pytest.mark.asyncio
async def test_workflow_runtime_config_change_records_new_version(tmp_path) -> None:
    workflow = _legacy_workflow()
    workflow = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )._migrate_workflow_runtime_specs(workflow)[0]
    version_store = _RecordingWorkflowVersionStore(workflow)
    service = StrategyStudioService(
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    updated_workflow = workflow.model_copy(deep=True)
    updated_workflow.runtime_specs.risk_spec["rules"]["position"][0]["params"]["maxOpenPositions"] = 4
    saved = await service.save_workflow(updated_workflow)

    assert version_store.recorded_versions == [True]
    assert saved.active_version_number == 4


@pytest.mark.asyncio
async def test_workflow_save_records_change_note(tmp_path) -> None:
    workflow = _legacy_workflow()
    version_store = _RecordingWorkflowVersionStore(workflow)
    service = StrategyStudioService(
        workflow_store=version_store,  # type: ignore[arg-type]
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )

    updated_workflow = workflow.model_copy(deep=True)
    updated_workflow.description = "Workflow save with release notes"

    await service.save_workflow(
        updated_workflow,
        change_note="Adjusted TrendTracker thresholds for v4",
    )

    assert version_store.recorded_change_notes == ["Adjusted TrendTracker thresholds for v4"]
