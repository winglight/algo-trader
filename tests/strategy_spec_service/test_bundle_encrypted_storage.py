from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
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
from fastapi import HTTPException
from src.strategy_spec_service import api as spec_api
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


def test_stored_legacy_order_and_simulation_fields_are_ignored_by_shared_schema() -> None:
    payload = _bundle().model_dump(by_alias=True, mode="json")
    spec = payload["normalizedSpec"]
    spec["runtimeSemanticsSpec"] = {"orderOwner": "order_spec"}
    spec["orderSpec"] = {"orderSpecId": "legacy-order"}
    spec["simulationSpec"] = {"defaultProfileId": "legacy-simulation"}

    restored = StrategyPackageBundle.model_validate(payload)

    assert restored.normalized_spec.metadata.workflow_id == "wf-secret"
    assert restored.release_metadata.spec_hash == payload["releaseMetadata"]["specHash"]
    assert spec["orderSpec"]["orderSpecId"] == "legacy-order"
    assert spec["simulationSpec"]["defaultProfileId"] == "legacy-simulation"
    assert spec["runtimeSemanticsSpec"]["orderOwner"] == "order_spec"
    spec["unsupportedNewField"] = True
    restored_with_extra = StrategyPackageBundle.model_validate(payload)
    serialized = restored_with_extra.normalized_spec.model_dump(by_alias=True)
    assert "orderSpec" not in serialized
    assert "simulationSpec" not in serialized
    assert "unsupportedNewField" not in serialized
    assert "orderOwner" not in serialized["runtimeSemanticsSpec"]


class _RecordingResult:
    def __init__(self, lastrowid: int | None = None) -> None:
        self.lastrowid = lastrowid


class _RecordingRepository(StrategySpecRepository):
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.version_id = 22
        self.version_storage_row: dict[str, object] | None = None
        super().__init__(
            self.recording_session,  # type: ignore[arg-type]
            bundle_encryption_settings_provider=StaticWorkflowEncryptionSettingsProvider(
                WorkflowEncryptionSettings(enabled=True, active_policy_id="test-policy")
            ),
            bundle_storage_codec=InlineAesGcmJsonStorageCodec(master_key=os.urandom(32)),
        )

    @asynccontextmanager
    async def recording_session(self):
        async def query(statement, parameters=None):
            if statement.strip().startswith('SELECT'):
                row = await self.fetch_one(statement, parameters)
                return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row))
            return await self.execute(statement, parameters)

        async def commit():
            pass

        yield SimpleNamespace(execute=query, commit=commit)

    async def fetch_one(self, statement: str, parameters=None):
        if "FROM strategy_packages WHERE package_key" in statement:
            return {"id": 11}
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


@pytest.mark.asyncio
async def test_same_cloud_version_refresh_preserves_deployment_and_records_one_new_revision() -> None:
    from ati_shared_sdk.database import DatabaseSettings, create_async_engine

    dsn = os.environ.get("ATI_SPEC_REVISION_TEST_DSN", "")
    if not dsn.endswith("/ati_spec_revision_test"):
        pytest.skip("Set ATI_SPEC_REVISION_TEST_DSN to the isolated SPEC revision test database")
    engine = create_async_engine(DatabaseSettings(dsn=dsn))
    repository = StrategySpecRepository(engine.session_factory())
    try:
        await repository.ensure_compat_schema()

        original = _bundle()
        source = dict(source="cloud_release", remote_workflow_id="wf-secret", remote_version_label="v1")
        first = await repository.import_bundle(bundle=original, overwrite_existing=False, **source)
        deployment = await repository.create_deployment(
            package_id=first["package_id"], version_id=first["id"], runtime_profile_key="fixture",
            run_id="retained-paper-run", symbol_override=None, runtime_override={}, runtime_state={},
            subscription_bindings=[], compatibility_snapshot={}, deployment_validation={},
        )
        deployment_id = deployment["deployment_id"]
        await repository.execute("UPDATE strategy_deployments SET status='running' WHERE id=?", (deployment_id,))

        revised = original.model_copy(deep=True)
        revised.normalized_spec.metadata.name = "Corrected SPEC"
        revised.release_metadata.spec_hash = compute_strategy_spec_hash(revised.normalized_spec)
        revised.normalized_spec.spec_hash = revised.release_metadata.spec_hash
        retry = revised.model_copy(deep=True)
        retry.release_metadata.exported_at = "2026-07-09T00:00:00+00:00"
        updates = await asyncio.gather(*(
            repository.import_bundle(bundle=payload, overwrite_existing=True, **source)
            for payload in (revised, retry)
        ))

        stored = updates[0]
        assert stored["id"] == updates[1]["id"] != first["id"]
        assert stored["version_label"].startswith("v1-r") and stored["remote_version_label"] == "v1"
        assert stored["spec_hash"] == revised.release_metadata.spec_hash
        replayed = await repository.import_bundle(bundle=original, overwrite_existing=True, **source)
        assert replayed["id"] == first["id"]
        assert (await repository.get_package(first["package_id"]))["latest_version_id"] == stored["id"]
        assert (await repository.get_deployment(deployment_id))["version_id"] == first["id"]
        assert (await repository.get_version_bundle(first["id"])).model_dump() == original.model_dump()
        assert (await repository.get_version_bundle(stored["id"])).release_metadata.version_label == "v1"
        versions = await repository.fetch_all(
            "SELECT id FROM strategy_package_versions WHERE package_id=?", (first["package_id"],),
        )
        assert {row["id"] for row in versions} == {first["id"], stored["id"]}
        events = await repository.fetch_all(
            "SELECT version_id FROM spec_runtime_events WHERE package_id=? AND event_name='strategy_spec.imported'",
            (first["package_id"],),
        )
        assert sorted(row["version_id"] for row in events) == sorted((first["id"], stored["id"]))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_plaintext_legacy_bundle_loads_through_repository() -> None:
    repository = _RecordingRepository()
    payload = _bundle().model_dump(by_alias=True, mode="json")
    payload["normalizedSpec"]["runtimeSemanticsSpec"] = {"orderOwner": "order_spec"}
    payload["normalizedSpec"]["orderSpec"] = {"orderSpecId": "legacy-order"}
    payload["normalizedSpec"]["simulationSpec"] = {"defaultProfileId": "legacy-simulation"}
    repository.version_storage_row = {
        "bundle_storage_mode": "plaintext",
        "package_manifest_json": json.dumps(payload["manifest"]),
        "normalized_spec_json": json.dumps(payload["normalizedSpec"]),
        "compiled_spec_json": json.dumps(payload["compiledSpec"]),
        "ui_layout_json": json.dumps(payload["uiLayout"]),
        "compile_diagnostics_json": json.dumps(payload["compileDiagnostics"]),
        "simulation_summary_json": json.dumps(payload["simulationSummary"]),
        "release_metadata_json": json.dumps(payload["releaseMetadata"]),
        "compatibility_reports_json": json.dumps(payload["compatibilityReports"]),
    }

    restored = await repository.get_version_bundle(repository.version_id)

    assert restored is not None
    assert restored.normalized_spec.metadata.workflow_id == "wf-secret"
    assert "orderSpec" in json.loads(repository.version_storage_row["normalized_spec_json"])


@pytest.mark.asyncio
async def test_invalid_stored_spec_details_return_conflict_instead_of_500(monkeypatch) -> None:
    class InvalidStoredSpecService:
        async def get_package(self, _package_id):
            StrategySpecDocument.model_validate({"metadata": {"workflowId": "bad", "name": "Bad"}, "kind": "InvalidKind"})

        async def get_deployment_detail(self, _deployment_id, **_kwargs):
            await self.get_package(0)

    monkeypatch.setattr(spec_api, "_get_service", lambda _request: InvalidStoredSpecService())
    with pytest.raises(HTTPException) as package_error:
        await spec_api.get_package(1, None)
    assert package_error.value.status_code == 409
    with pytest.raises(HTTPException) as deployment_error:
        await spec_api.get_deployment_detail(1, None)
    assert deployment_error.value.status_code == 409
