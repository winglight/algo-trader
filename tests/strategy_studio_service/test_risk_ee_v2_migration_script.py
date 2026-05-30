from __future__ import annotations

import json

from scripts.maintenance.migrate_strategy_studio_risk_ee_v2 import (
    StrategyStudioRiskEEMigrator,
    migrate_preset_file,
    migrate_workspace_file,
)


def _legacy_workflow_payload(status: str = "draft") -> dict:
    return {
        "workflowId": "wf-migration-legacy",
        "name": "Migration Legacy",
        "status": status,
        "executionProfile": {
            "mode": "research",
            "symbol": "MNQ",
            "timeframe": "5m",
            "duration": "30d",
        },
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
            "riskSpec": {},
            "eeSpec": {},
        },
    }


def test_migrate_preset_file_writes_reviewable_risk_ee_v2_payload(tmp_path) -> None:
    preset_path = tmp_path / "presets.json"
    preset_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "presetId": "migration_legacy",
                        "name": "Migration Legacy",
                        "lifecycle": {"status": "draft"},
                        "workflow": _legacy_workflow_payload(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    migrator = StrategyStudioRiskEEMigrator()

    migrated, entries = migrate_preset_file(migrator, preset_path, apply=True)

    assert len(entries) == 1
    assert entries[0].requires_review is True
    workflow = migrated["items"][0]["workflow"]
    assert workflow["runtimeSpecs"]["riskSpec"]["schemaVersion"] == "risk.v2"
    assert workflow["runtimeSpecs"]["eeSpec"]["schemaVersion"] == "ee.v2"
    assert workflow["runtimeSpecs"]["eeSpec"]["legacyAssetEESpec"]["schemaVersion"] == "legacy_asset_ee.v1"
    assert workflow["runtimeSpecs"]["orderSpec"]["schemaVersion"] == "order.v2"
    assert workflow["metadata"]["riskEeMigrationRequiresReview"] is True


def test_migrate_workspace_file_marks_active_workflow_for_review(tmp_path) -> None:
    workspace_path = tmp_path / "workspace.json"
    workspace_path.write_text(
        json.dumps(
            {
                "selectedWorkspaceId": "ws-1",
                "items": [
                    {
                        "workspaceId": "ws-1",
                        "name": "Workspace",
                        "strategyName": "Workspace",
                        "workflowDefinitions": [_legacy_workflow_payload(status="active")],
                        "selectedWorkflowId": "wf-migration-legacy",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    migrator = StrategyStudioRiskEEMigrator()

    migrated, entries = migrate_workspace_file(migrator, workspace_path, apply=True)

    assert len(entries) == 1
    assert entries[0].requires_review is True
    workflow = migrated["items"][0]["workflowDefinitions"][0]
    assert workflow["metadata"]["riskEeMigrationRequiresReview"] is True
    assert workflow["runtimeSpecs"]["riskSpec"]["schemaVersion"] == "risk.v2"
