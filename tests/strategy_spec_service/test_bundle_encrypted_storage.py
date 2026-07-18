from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecDocument,
    StrategySpecReleaseMetadata,
    compute_strategy_spec_hash,
)
from ati_shared_sdk.common.workflow_storage_encryption import (
    InlineAesGcmJsonStorageCodec,
    StaticWorkflowEncryptionSettingsProvider,
    WorkflowEncryptionSettings,
)
from ati_shared_sdk.database.engine import _prepare_sqlalchemy_statement
from src.strategy_spec_service.repository import StrategySpecRepository


def _bundle() -> StrategyPackageBundle:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-secret", "name": "Encrypted SPEC"},
            "stageGraphSpec": {
                "nodes": [
                    {
                        "nodeId": "secret-node",
                        "type": "signal",
                        "title": "Secret Node",
                        "config": {"rule": "do-not-store-as-plaintext"},
                    }
                ],
                "edges": [],
            },
            "riskManagementSpec": {
                "strategyRules": [
                    {
                        "ruleId": "secret-risk",
                        "scope": "strategy",
                        "config": {"maxOpenPositions": 1},
                    }
                ]
            },
        }
    )
    spec.spec_hash = compute_strategy_spec_hash(spec)
    return StrategyPackageBundle(
        manifest=StrategyPackageManifest(metadata={"workflowId": spec.metadata.workflow_id}),
        normalizedSpec=spec,
        compiledSpec={"workflowId": spec.metadata.workflow_id, "secret": "compiled-secret"},
        uiLayout={"secretLayout": True},
        releaseMetadata=StrategySpecReleaseMetadata(
            packageKey="pkg-secret",
            versionLabel="v1",
            specHash=spec.spec_hash,
            compilerVersion="test",
            exportedAt="2026-07-08T00:00:00+00:00",
            exportedBy="test",
        ),
        compatibilityReports=[],
    )


class _RecordingResult:
    def __init__(self, lastrowid: int | None = None) -> None:
        self.lastrowid = lastrowid


class _RecordingRepository(StrategySpecRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.version_id = 22
        self.version_storage_row: dict[str, object] | None = None
        super().__init__(
            lambda: None,  # type: ignore[arg-type]
            bundle_encryption_settings_provider=StaticWorkflowEncryptionSettingsProvider(
                WorkflowEncryptionSettings(enabled=True, active_policy_id="test-policy")
            ),
            bundle_storage_codec=InlineAesGcmJsonStorageCodec(master_key=os.urandom(32)),
        )

    async def fetch_one(self, statement: str, parameters=None):
        if "FROM strategy_packages WHERE package_key" in statement:
            return None
        if "WHERE package_id = ? AND version_label = ?" in statement:
            return None
        if "COALESCE(MAX(version_no)" in statement:
            return {"max_version_no": 0}
        if "FROM strategy_package_versions" in statement and "package_manifest_json" in statement:
            return self.version_storage_row
        if "FROM strategy_package_versions v" in statement and "WHERE v.id = ?" in statement:
            return {
                "id": self.version_id,
                "package_id": 11,
                "package_key": "pkg-secret",
                "package_name": "Encrypted SPEC",
                "version_no": 1,
                "version_label": "v1",
                "state": "published",
                "schema_version": "spec.v2",
                "spec_hash": "hash",
                "compiler_version": "test",
                "import_source": "cloud_release",
                "import_bundle_hash": "bundle-hash",
                "imported_at": None,
                "imported_by": "test",
                "remote_package_key": None,
                "remote_version_label": None,
                "remote_published_at": None,
                "update_channel": None,
                "installed_from_release_uri": None,
                "import_diagnostics_json": "{}",
                "created_at": None,
                "updated_at": None,
            }
        return None

    async def execute(self, statement: str, parameters=None, *, commit: bool = True):
        params = tuple(parameters or ())
        self.executed.append((statement, params))
        if "INSERT INTO strategy_packages" in statement:
            return _RecordingResult(lastrowid=11)
        if "INSERT INTO strategy_package_versions" in statement:
            self.version_storage_row = {
                "package_manifest_json": params[4],
                "normalized_spec_json": params[5],
                "compiled_spec_json": params[6],
                "ui_layout_json": params[11],
                "compile_diagnostics_json": params[7],
                "simulation_summary_json": params[8],
                "release_metadata_json": params[10],
                "compatibility_reports_json": params[9],
                "bundle_storage_mode": params[12],
                "bundle_encryption_policy_id": params[13],
                "encrypted_bundle_json": params[14],
            }
            return _RecordingResult(lastrowid=self.version_id)
        return _RecordingResult()


@pytest.mark.asyncio
async def test_import_bundle_encrypts_full_bundle_storage_without_plaintext_workflow() -> None:
    repository = _RecordingRepository()
    bundle = _bundle()

    await repository.import_bundle(
        bundle=bundle,
        source="cloud_release",
        overwrite_existing=False,
    )

    version_insert_entry = next(
        ((statement, params) for statement, params in repository.executed if "INSERT INTO strategy_package_versions" in statement),
        None,
    )
    assert version_insert_entry is not None
    version_insert_statement, version_insert = version_insert_entry
    _prepare_sqlalchemy_statement(version_insert_statement, version_insert)
    joined_params = "\n".join(str(item) for item in version_insert if item is not None)
    assert "do-not-store-as-plaintext" not in joined_params
    assert "compiled-secret" not in joined_params
    assert "secret-node" not in joined_params
    assert "encrypted" in version_insert
    assert "wfenc://inline/strategy-spec-bundle/pkg-secret:v1/" in joined_params

    restored = await repository.get_version_bundle(repository.version_id)
    assert restored is not None
    assert restored.normalized_spec.metadata.workflow_id == bundle.normalized_spec.metadata.workflow_id
    assert restored.compiled_spec["secret"] == "compiled-secret"
