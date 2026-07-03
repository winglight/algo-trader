"""Workflow encryption domain models for Strategy Studio."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .schemas import StrategyStudioWorkflowDefinition, StrategyStudioWorkflowSummary


WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID = "wfenc-default-v1"
WORKFLOW_DECRYPT_CONFIRM_TEXT = "DECRYPT_WORKFLOWS_TO_PLAINTEXT"


class WorkflowEncryptionUnavailable(RuntimeError):
    """Raised when a real workflow encryption codec/provider is not configured."""


@dataclass(frozen=True)
class WorkflowEncryptionSettings:
    enabled: bool = False
    active_policy_id: str = WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID
    mode: str = "encrypt_on_save"
    updated_at: str | None = None
    updated_by: str | None = None


@dataclass(frozen=True)
class WorkflowStorageState:
    workflow_id: str
    version: int | None
    storage_mode: str
    encryption_policy_id: str | None = None
    encrypted_workflow_ref: str | None = None
    workflow_ciphertext_hash: str | None = None
    plaintext_workflow_hash: str | None = None


@dataclass(frozen=True)
class WorkflowStoragePayload:
    storage_mode: str
    workflow_json: str | None
    encryption_policy_id: str | None = None
    encrypted_workflow_ref: str | None = None
    workflow_ciphertext_hash: str | None = None
    plaintext_workflow_hash: str | None = None


@dataclass(frozen=True)
class WorkflowMigrationItemResult:
    workflow_id: str
    version: int | None
    status: str
    storage_mode: str
    reason: str | None = None


@dataclass(frozen=True)
class WorkflowEncryptionMigrationResult:
    target_mode: str
    requested_by: str
    migrated: int
    skipped: int
    failed: int
    items: list[WorkflowMigrationItemResult]


class WorkflowEncryptionSettingsProvider(Protocol):
    async def current(self) -> WorkflowEncryptionSettings:
        ...


class WorkflowStorageCodec(Protocol):
    async def encode_for_storage(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        settings: WorkflowEncryptionSettings,
    ) -> WorkflowStoragePayload:
        ...

    async def decode_for_internal_use(
        self,
        row: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        ...


class StaticWorkflowEncryptionSettingsProvider:
    def __init__(self, settings: WorkflowEncryptionSettings | None = None) -> None:
        self._settings = settings or WorkflowEncryptionSettings()

    async def current(self) -> WorkflowEncryptionSettings:
        return self._settings


class CloudPlatformWorkflowEncryptionProvider:
    def __init__(
        self,
        *,
        platform_base_url: str,
        service_secret: str | None,
    ) -> None:
        self._platform_base_url = platform_base_url.rstrip("/")
        self._service_secret = service_secret
        self._cached_settings: WorkflowEncryptionSettings | None = None
        self._cached_key: bytes | None = None

    async def current(self) -> WorkflowEncryptionSettings:
        await self._ensure_loaded()
        return self._cached_settings or WorkflowEncryptionSettings()

    async def codec(self) -> WorkflowStorageCodec:
        await self._ensure_loaded()
        if self._cached_key is None:
            return UnconfiguredWorkflowStorageCodec()
        return InlineAesGcmWorkflowStorageCodec(master_key=self._cached_key)

    async def _ensure_loaded(self) -> None:
        headers = {}
        if self._service_secret:
            headers["X-Cloud-Service-Secret"] = self._service_secret
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{self._platform_base_url}/internal/security/workflow-encryption/storage-key",
                headers=headers,
            )
        response.raise_for_status()
        payload = response.json()
        settings_payload = payload.get("settings") if isinstance(payload, dict) else {}
        if not isinstance(settings_payload, dict):
            settings_payload = {}
        self._cached_settings = WorkflowEncryptionSettings(
            enabled=bool(settings_payload.get("enabled")),
            active_policy_id=str(settings_payload.get("activePolicyId") or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID),
            mode=str(settings_payload.get("mode") or "encrypt_on_save"),
            updated_at=settings_payload.get("updatedAt"),
            updated_by=settings_payload.get("updatedBy"),
        )
        key = payload.get("storageKey") if isinstance(payload, dict) else None
        if isinstance(key, str) and key:
            self._cached_key = base64.b64decode(key)


class CloudPlatformWorkflowStorageCodec:
    def __init__(self, provider: CloudPlatformWorkflowEncryptionProvider) -> None:
        self._provider = provider

    async def encode_for_storage(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        settings: WorkflowEncryptionSettings,
    ) -> WorkflowStoragePayload:
        codec = await self._provider.codec()
        return await codec.encode_for_storage(workflow, settings=settings)

    async def decode_for_internal_use(
        self,
        row: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        codec = await self._provider.codec()
        return await codec.decode_for_internal_use(row)


class UnconfiguredWorkflowStorageCodec:
    async def encode_for_storage(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        settings: WorkflowEncryptionSettings,
    ) -> WorkflowStoragePayload:
        if settings.enabled:
            raise WorkflowEncryptionUnavailable("workflow encryption codec is not configured")
        return WorkflowStoragePayload(
            storage_mode="plaintext",
            workflow_json=workflow.model_dump_json(by_alias=True),
        )

    async def decode_for_internal_use(
        self,
        row: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        if str(row.get("storage_mode") or "plaintext").strip().lower() == "encrypted":
            raise WorkflowEncryptionUnavailable("workflow encryption codec is not configured")
        return StrategyStudioWorkflowDefinition.model_validate_json(str(row.get("workflow_json") or "{}"))


class InlineAesGcmWorkflowStorageCodec:
    """AES-GCM codec that stores ciphertext envelopes in the workflow_json column."""

    def __init__(self, *, master_key: bytes) -> None:
        if len(master_key) < 32:
            raise ValueError("workflow encryption master key must be at least 32 bytes")
        self._master_key = master_key

    async def encode_for_storage(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        settings: WorkflowEncryptionSettings,
    ) -> WorkflowStoragePayload:
        if not settings.enabled:
            workflow_json = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
            return WorkflowStoragePayload(
                storage_mode="plaintext",
                workflow_json=workflow_json,
                plaintext_workflow_hash=_sha256_text(workflow_json),
            )
        workflow_json = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
        policy_id = settings.active_policy_id or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID
        key = self._derive_key(policy_id=policy_id, workflow_id=workflow.workflow_id)
        nonce = os.urandom(12)
        aad_payload = {
            "schemaVersion": "wfenc.inline.v1",
            "policyId": policy_id,
            "workflowId": workflow.workflow_id,
            "storageMode": "encrypted",
        }
        aad = _canonical_json(aad_payload).encode("utf-8")
        ciphertext = AESGCM(key).encrypt(nonce, workflow_json.encode("utf-8"), aad)
        ciphertext_hash = _sha256_bytes(ciphertext)
        envelope = {
            **aad_payload,
            "nonce": _b64(nonce),
            "ciphertext": _b64(ciphertext),
            "aad": aad_payload,
        }
        encrypted_ref = f"wfenc://inline/workflow/{workflow.workflow_id}/{ciphertext_hash.removeprefix('sha256:')}"
        return WorkflowStoragePayload(
            storage_mode="encrypted",
            workflow_json=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            encryption_policy_id=policy_id,
            encrypted_workflow_ref=encrypted_ref,
            workflow_ciphertext_hash=ciphertext_hash,
            plaintext_workflow_hash=_sha256_text(workflow_json),
        )

    async def decode_for_internal_use(
        self,
        row: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        storage_mode = str(row.get("storage_mode") or "plaintext").strip().lower()
        raw_json = str(row.get("workflow_json") or "{}")
        if storage_mode != "encrypted":
            return StrategyStudioWorkflowDefinition.model_validate_json(raw_json)
        envelope = json.loads(raw_json)
        policy_id = str(envelope.get("policyId") or row.get("encryption_policy_id") or WORKFLOW_ENCRYPTION_DEFAULT_POLICY_ID)
        workflow_id = str(envelope.get("workflowId") or row.get("workflow_id") or "")
        key = self._derive_key(policy_id=policy_id, workflow_id=workflow_id)
        aad_payload = envelope.get("aad") if isinstance(envelope.get("aad"), dict) else {
            "schemaVersion": "wfenc.inline.v1",
            "policyId": policy_id,
            "workflowId": workflow_id,
            "storageMode": "encrypted",
        }
        plaintext = AESGCM(key).decrypt(
            base64.b64decode(str(envelope["nonce"])),
            base64.b64decode(str(envelope["ciphertext"])),
            _canonical_json(aad_payload).encode("utf-8"),
        )
        return StrategyStudioWorkflowDefinition.model_validate_json(plaintext.decode("utf-8"))

    def _derive_key(self, *, policy_id: str, workflow_id: str) -> bytes:
        return HKDF(
            algorithm=SHA256(),
            length=32,
            salt=hashlib.sha256(f"{policy_id}:{workflow_id}".encode("utf-8")).digest(),
            info=b"wfenc:v1:workflow-storage",
        ).derive(self._master_key)


def workflow_safe_summary(
    workflow: StrategyStudioWorkflowDefinition,
    *,
    owner_user_id: str = "user_admin",
    tenant_id: str = "tenant_admin",
    updated_at: str | None = None,
) -> StrategyStudioWorkflowSummary:
    return StrategyStudioWorkflowSummary(
        workflowId=workflow.workflow_id,
        name=workflow.name,
        category=workflow.category,
        description=workflow.description,
        tags=workflow.tags,
        status=workflow.status,
        publishable=workflow.output_contract.publishable,
        ownerUserId=owner_user_id,
        tenantId=tenant_id,
        origin=workflow.origin,
        metadata=workflow.metadata or {},
        updatedAt=updated_at,
    )


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode("utf-8"))


def _sha256_bytes(value: bytes) -> str:
    return f"sha256:{hashlib.sha256(value).hexdigest()}"
