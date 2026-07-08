from __future__ import annotations

import json
from typing import Any

import pytest

from src.strategy_studio_service.api import _safe_workflow_detail
from src.strategy_studio_service.repository import StrategyStudioWorkflowDefinitionRepository, StrategyStudioWorkflowDefinitionStore
from src.strategy_studio_service.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowDetailResponse,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowNode,
)
from src.strategy_studio_service.service import StrategyStudioService
from src.strategy_studio_service.workflow_encryption import InlineAesGcmWorkflowStorageCodec, UnconfiguredWorkflowStorageCodec
from src.strategy_studio_service.workflow_encryption import StaticWorkflowEncryptionSettingsProvider, WorkflowEncryptionSettings
from src.strategy_studio_service.workflow_encryption_migration import WorkflowEncryptionMigrationService


class _FakeWorkflowRepository:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = [
            {
                "record_kind": "definition",
                "workflow_id": "wf_1",
                "version": 1,
                "workflow_json": json.dumps({"workflowId": "wf_1", "name": "Workflow One"}),
                "storage_mode": "plaintext",
                "encryption_policy_id": None,
                "encrypted_workflow_ref": None,
                "workflow_ciphertext_hash": None,
                "plaintext_workflow_hash": None,
            }
        ]
        self.updated: list[dict[str, Any]] = []

    async def list_workflow_storage_records(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.records]

    async def update_workflow_storage_metadata(self, **payload: Any) -> None:
        self.updated.append(payload)
        for record in self.records:
            if record["record_kind"] != payload["record_kind"]:
                continue
            if record["workflow_id"] != payload["workflow_id"]:
                continue
            if record.get("version") != payload.get("version"):
                continue
            record["storage_mode"] = payload["storage_mode"]
            record["workflow_json"] = payload["workflow_json"] or record["workflow_json"]
            record["encryption_policy_id"] = payload["encryption_policy_id"]
            record["encrypted_workflow_ref"] = payload["encrypted_workflow_ref"]
            record["workflow_ciphertext_hash"] = payload["workflow_ciphertext_hash"]
            record["plaintext_workflow_hash"] = payload["plaintext_workflow_hash"]


@pytest.mark.asyncio()
async def test_encrypt_migration_fails_without_real_codec() -> None:
    repository = _FakeWorkflowRepository()
    service = WorkflowEncryptionMigrationService(
        repository=repository,  # type: ignore[arg-type]
        codec=UnconfiguredWorkflowStorageCodec(),
    )

    result = await service.migrate_all_to_encrypted(
        policy_id="wfenc-default-v1",
        requested_by="admin@example.com",
    )

    assert result.migrated == 0
    assert result.skipped == 0
    assert result.failed == 1
    assert result.items[0].status == "failed"
    assert result.items[0].reason == "WorkflowEncryptionUnavailable"
    assert repository.updated == []


@pytest.mark.asyncio()
async def test_plaintext_migration_skips_plaintext_records() -> None:
    repository = _FakeWorkflowRepository()
    service = WorkflowEncryptionMigrationService(
        repository=repository,  # type: ignore[arg-type]
        codec=UnconfiguredWorkflowStorageCodec(),
    )

    result = await service.migrate_all_to_plaintext(
        requested_by="admin@example.com",
        confirm="DECRYPT_WORKFLOWS_TO_PLAINTEXT",
    )

    assert result.migrated == 0
    assert result.skipped == 1
    assert result.failed == 0
    assert repository.updated == []


@pytest.mark.asyncio()
async def test_encrypt_and_decrypt_migration_with_aes_gcm_codec() -> None:
    repository = _FakeWorkflowRepository()
    service = WorkflowEncryptionMigrationService(
        repository=repository,  # type: ignore[arg-type]
        codec=InlineAesGcmWorkflowStorageCodec(master_key=b"0" * 32),
    )

    encrypted = await service.migrate_all_to_encrypted(
        policy_id="wfenc-default-v1",
        requested_by="admin@example.com",
    )

    assert encrypted.migrated == 1
    assert encrypted.failed == 0
    assert repository.records[0]["storage_mode"] == "encrypted"
    assert "Workflow One" not in repository.records[0]["workflow_json"]
    assert repository.records[0]["encrypted_workflow_ref"].startswith("wfenc://inline/workflow/wf_1/")
    assert repository.records[0]["workflow_ciphertext_hash"].startswith("sha256:")

    decrypted = await service.migrate_all_to_plaintext(
        requested_by="admin@example.com",
        confirm="DECRYPT_WORKFLOWS_TO_PLAINTEXT",
    )

    assert decrypted.migrated == 1
    assert decrypted.failed == 0
    assert repository.records[0]["storage_mode"] == "plaintext"
    assert "Workflow One" in repository.records[0]["workflow_json"]
    assert repository.records[0]["encrypted_workflow_ref"] is None


class _CapturingWorkflowRepository(StrategyStudioWorkflowDefinitionRepository):
    def __init__(self) -> None:
        super().__init__(lambda: None)  # type: ignore[arg-type]
        self.payloads: list[dict[str, Any]] = []

    async def save_workflow(  # type: ignore[override, no-untyped-def]
        self,
        workflow,
        *,
        source_workspace_id,
        owner_user_id="user_admin",
        tenant_id="tenant_admin",
        record_version=True,
        change_note=None,
        storage_payload=None,
    ):
        assert storage_payload is not None
        self.payloads.append({
            "workflowId": workflow.workflow_id,
            "storageMode": storage_payload.storage_mode,
            "workflowJson": storage_payload.workflow_json,
            "encryptedWorkflowRef": storage_payload.encrypted_workflow_ref,
            "ciphertextHash": storage_payload.workflow_ciphertext_hash,
        })
        return "2026-07-02T00:00:00+00:00"


@pytest.mark.asyncio()
async def test_store_save_workflow_encrypts_when_setting_enabled() -> None:
    repository = _CapturingWorkflowRepository()
    store = StrategyStudioWorkflowDefinitionStore(
        repository=repository,
        workflow_encryption_settings_provider=StaticWorkflowEncryptionSettingsProvider(
            WorkflowEncryptionSettings(enabled=True, active_policy_id="wfenc-default-v1")
        ),
        workflow_storage_codec=InlineAesGcmWorkflowStorageCodec(master_key=b"1" * 32),
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf_save_enc",
        name="Save Encrypted",
        nodes=[StrategyStudioWorkflowNode(nodeId="node_1", type="decision.test", title="Node", config={"secret": "do-not-return"})],
    )

    await store.save_workflow(workflow, source_workspace_id="workspace_1")

    payload = repository.payloads[0]
    assert payload["storageMode"] == "encrypted"
    assert payload["encryptedWorkflowRef"].startswith("wfenc://inline/workflow/wf_save_enc/")
    assert "do-not-return" not in payload["workflowJson"]


@pytest.mark.asyncio()
async def test_store_save_workflow_writes_plaintext_when_setting_disabled() -> None:
    repository = _CapturingWorkflowRepository()
    store = StrategyStudioWorkflowDefinitionStore(
        repository=repository,
        workflow_encryption_settings_provider=StaticWorkflowEncryptionSettingsProvider(
            WorkflowEncryptionSettings(enabled=False)
        ),
        workflow_storage_codec=InlineAesGcmWorkflowStorageCodec(master_key=b"1" * 32),
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf_save_plain",
        name="Save Plain",
        nodes=[StrategyStudioWorkflowNode(nodeId="node_1", type="decision.test", title="Node", config={"visible": "plain"})],
    )

    await store.save_workflow(workflow, source_workspace_id="workspace_1")

    payload = repository.payloads[0]
    assert payload["storageMode"] == "plaintext"
    assert payload["encryptedWorkflowRef"] is None
    assert "plain" in payload["workflowJson"]


def test_safe_workflow_detail_strips_plaintext_config_from_public_response() -> None:
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="wf_safe",
        name="Safe",
        nodes=[
            StrategyStudioWorkflowNode(nodeId="node_1", type="source.test", title="Source", config={"secret": "hidden"}),
            StrategyStudioWorkflowNode(nodeId="node_2", type="decision.test", title="Decision", config={"rule": "private"}),
        ],
        edges=[StrategyStudioWorkflowEdge(fromNodeId="node_1", toNodeId="node_2", toInputKey="input")],
        outputNodeId="node_2",
        layout={"nodePositions": {"node_1": {"x": 10, "y": 20}}},
        runtimeSpecs={
            "riskSpec": {"schemaVersion": "risk.v2", "riskSpecId": "risk_template.minimal_guardrails"},
            "eeSpec": {"schemaVersion": "ee.v2", "eeSpecId": "ee_template.default_layered"},
            "orderSpec": {"id": "order_spec.direct_limit"},
        },
        simulationSpec={"schemaVersion": "simulation.v2", "enabled": True},
    )
    detail = StrategyStudioWorkflowDetailResponse(workflow=workflow, sourceWorkspaceId="workspace_1")

    safe = _safe_workflow_detail(detail)

    assert safe.workflow.workflow_id == "wf_safe"
    assert [node.node_id for node in safe.workflow.nodes] == ["node_1", "node_2"]
    assert [node.config for node in safe.workflow.nodes] == [{}, {}]
    assert safe.workflow.edges[0].from_node_id == "node_1"
    assert safe.workflow.edges[0].to_node_id == "node_2"
    assert safe.workflow.output_node_id == "node_2"
    assert safe.workflow.layout == {"nodePositions": {"node_1": {"x": 10, "y": 20}}}
    assert safe.workflow.runtime_specs.risk_spec == {}
    assert safe.workflow.runtime_specs.ee_spec == {}
    assert safe.workflow.runtime_specs.order_spec == {}
    assert safe.workflow.simulation_spec == {}
    assert safe.workflow.metadata["safeSummary"] is True
    assert safe.workflow.metadata["nodeCount"] == 2
    assert safe.workflow.metadata["edgeCount"] == 1
    assert safe.workflow.metadata["nodeConfigAvailable"] is False
    assert safe.workflow.metadata["storageBoundary"] == "workflow_detail_summary"
    assert safe.workflow.metadata["fullDefinitionRequiresPlatformAdmin"] is True
    assert safe.workflow_runs == {}


def test_parse_workflow_source_text_auto_detects_json_and_yaml() -> None:
    json_workflow = StrategyStudioService._parse_workflow_source_text(
        '{"workflow": {"workflowId": "wf_json", "name": "JSON Workflow", "nodes": [], "edges": []}}'
    )
    yaml_workflow = StrategyStudioService._parse_workflow_source_text(
        "workflow:\n  workflowId: wf_yaml\n  name: YAML Workflow\n  nodes: []\n  edges: []\n"
    )

    assert json_workflow.workflow_id == "wf_json"
    assert yaml_workflow.workflow_id == "wf_yaml"


def test_parse_workflow_source_text_reports_invalid_source() -> None:
    with pytest.raises(ValueError, match="valid JSON or YAML|Workflow source must be an object"):
        StrategyStudioService._parse_workflow_source_text("[")
