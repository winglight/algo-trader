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
