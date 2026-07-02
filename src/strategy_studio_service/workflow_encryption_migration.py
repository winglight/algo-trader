"""Workflow encryption migration service for Strategy Studio."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from .repository import StrategyStudioWorkflowDefinitionRepository
from .schemas import StrategyStudioWorkflowDefinition
from .workflow_encryption import (
    WORKFLOW_DECRYPT_CONFIRM_TEXT,
    WorkflowEncryptionMigrationResult,
    WorkflowEncryptionSettings,
    WorkflowMigrationItemResult,
    WorkflowStorageCodec,
    WorkflowStoragePayload,
    WorkflowEncryptionUnavailable,
)


def _sha256_text(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


class WorkflowEncryptionMigrationService:
    def __init__(
        self,
        *,
        repository: StrategyStudioWorkflowDefinitionRepository,
        codec: WorkflowStorageCodec,
    ) -> None:
        self._repository = repository
        self._codec = codec

    async def migrate_all_to_encrypted(
        self,
        *,
        policy_id: str,
        requested_by: str,
    ) -> WorkflowEncryptionMigrationResult:
        return await self._migrate_all(
            target_mode="encrypted",
            policy_id=policy_id,
            requested_by=requested_by,
        )

    async def migrate_all_to_plaintext(
        self,
        *,
        requested_by: str,
        confirm: str,
    ) -> WorkflowEncryptionMigrationResult:
        if confirm != WORKFLOW_DECRYPT_CONFIRM_TEXT:
            raise ValueError("decrypt confirmation is required")
        return await self._migrate_all(
            target_mode="plaintext",
            policy_id=None,
            requested_by=requested_by,
        )

    async def migrate_workflow_to_encrypted(
        self,
        workflow_id: str,
        *,
        policy_id: str,
    ) -> WorkflowMigrationItemResult:
        records = [
            item
            for item in await self._repository.list_workflow_storage_records()
            if str(item.get("workflow_id") or "") == workflow_id
        ]
        results = [await self._migrate_record(item, target_mode="encrypted", policy_id=policy_id) for item in records]
        failed = next((item for item in results if item.status == "failed"), None)
        if failed is not None:
            return failed
        migrated = next((item for item in results if item.status == "migrated"), None)
        return migrated or WorkflowMigrationItemResult(workflow_id=workflow_id, version=None, status="skipped", storage_mode="encrypted")

    async def migrate_workflow_to_plaintext(
        self,
        workflow_id: str,
    ) -> WorkflowMigrationItemResult:
        records = [
            item
            for item in await self._repository.list_workflow_storage_records()
            if str(item.get("workflow_id") or "") == workflow_id
        ]
        results = [await self._migrate_record(item, target_mode="plaintext", policy_id=None) for item in records]
        failed = next((item for item in results if item.status == "failed"), None)
        if failed is not None:
            return failed
        migrated = next((item for item in results if item.status == "migrated"), None)
        return migrated or WorkflowMigrationItemResult(workflow_id=workflow_id, version=None, status="skipped", storage_mode="plaintext")

    async def _migrate_all(
        self,
        *,
        target_mode: str,
        policy_id: str | None,
        requested_by: str,
    ) -> WorkflowEncryptionMigrationResult:
        items: list[WorkflowMigrationItemResult] = []
        for record in await self._repository.list_workflow_storage_records():
            items.append(await self._migrate_record(record, target_mode=target_mode, policy_id=policy_id))
        return WorkflowEncryptionMigrationResult(
            target_mode=target_mode,
            requested_by=requested_by,
            migrated=sum(1 for item in items if item.status == "migrated"),
            skipped=sum(1 for item in items if item.status == "skipped"),
            failed=sum(1 for item in items if item.status == "failed"),
            items=items,
        )

    async def _migrate_record(
        self,
        record: Mapping[str, Any],
        *,
        target_mode: str,
        policy_id: str | None,
    ) -> WorkflowMigrationItemResult:
        workflow_id = str(record.get("workflow_id") or "")
        version = int(record["version"]) if record.get("version") is not None else None
        record_kind = str(record.get("record_kind") or "definition")
        current_mode = str(record.get("storage_mode") or "plaintext").strip().lower()
        if current_mode == target_mode:
            return WorkflowMigrationItemResult(
                workflow_id=workflow_id,
                version=version,
                status="skipped",
                storage_mode=current_mode,
            )
        try:
            if target_mode == "encrypted":
                workflow = StrategyStudioWorkflowDefinition.model_validate_json(str(record.get("workflow_json") or "{}"))
                payload = await self._codec.encode_for_storage(
                    workflow,
                    settings=WorkflowEncryptionSettings(enabled=True, active_policy_id=policy_id or "wfenc-default-v1"),
                )
            else:
                workflow = await self._codec.decode_for_internal_use(record)
                workflow_json = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
                payload = WorkflowStoragePayload(
                    storage_mode="plaintext",
                    workflow_json=workflow_json,
                    plaintext_workflow_hash=_sha256_text(workflow_json),
                )
            await self._repository.update_workflow_storage_metadata(
                workflow_id=workflow_id,
                version=version,
                record_kind=record_kind,
                storage_mode=payload.storage_mode,
                workflow_json=payload.workflow_json,
                encryption_policy_id=payload.encryption_policy_id,
                encrypted_workflow_ref=payload.encrypted_workflow_ref,
                workflow_ciphertext_hash=payload.workflow_ciphertext_hash,
                plaintext_workflow_hash=payload.plaintext_workflow_hash,
            )
            return WorkflowMigrationItemResult(
                workflow_id=workflow_id,
                version=version,
                status="migrated",
                storage_mode=target_mode,
            )
        except (WorkflowEncryptionUnavailable, ValueError, KeyError, TypeError) as exc:
            return WorkflowMigrationItemResult(
                workflow_id=workflow_id,
                version=version,
                status="failed",
                storage_mode=current_mode,
                reason=exc.__class__.__name__,
            )
