from __future__ import annotations

import hashlib
import json

import pytest

from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyReleaseManifest,
    MlStrategyRuntimeSpec,
    compute_ml_strategy_package_hash,
    sign_ml_release_manifest,
)
from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecDocument,
    StrategySpecReleaseMetadata,
    compute_strategy_spec_hash,
)
from ati_shared_sdk.common.strategy_bundle_signing import sign_release_metadata
from src.strategy_spec_service.schemas import StrategySpecImportRequest
from src.strategy_spec_service.service import StrategySpecService


class _Repository:
    def __init__(self) -> None:
        self.imports: list[dict] = []

    async def import_bundle(self, **kwargs):  # type: ignore[no-untyped-def]
        self.imports.append(kwargs)
        return {"id": 1}


class _DeploymentRepository:
    def __init__(self, bundle: StrategyPackageBundle) -> None:
        self.bundle = bundle
        self.status_updates: list[str] = []
        self.row = {
            "deployment_id": 41,
            "package_id": 7,
            "version_id": 11,
            "deployment_version": 1,
            "package_key": "mls_1",
            "package_name": "ML candidate filter",
            "package_type": "ML_STRATEGY_PACKAGE",
            "version_no": 1,
            "version_label": "v1",
            "runtime_profile_key": "strategy-spec-service-default",
            "status": "draft",
            "run_id": "spec-deployment-ml1",
            "runtime_override": {},
            "runtime_state": {},
            "subscription_bindings": [],
            "compatibility_snapshot": {},
            "deployment_validation": {},
        }

    async def get_deployment(self, deployment_id: int):  # type: ignore[no-untyped-def]
        return dict(self.row) if deployment_id == 41 else None

    async def get_version_bundle(self, version_id: int):  # type: ignore[no-untyped-def]
        return self.bundle if version_id == 11 else None

    async def update_deployment_status(self, deployment_id: int, *, status: str):  # type: ignore[no-untyped-def]
        self.status_updates.append(status)
        self.row["status"] = status
        return dict(self.row)


def _artifact(artifact_type: str, schema_version: str, payload: dict) -> dict:
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "artifactType": artifact_type,
        "schemaVersion": schema_version,
        "contentHash": digest,
        "payload": payload,
    }


def _bundle(*, tamper_model: bool = False) -> StrategyPackageBundle:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "strategy_1", "name": "ML candidate filter"},
            "stageGraphSpec": {"nodes": [], "edges": []},
        }
    )
    spec.spec_hash = compute_strategy_spec_hash(spec)
    runtime_payload = {
        "schemaVersion": "ml-strategy-runtime.v1",
        "modelStrategyId": "mls_1",
        "researchRunId": "mlrun_1",
        "decisionContract": "CANDIDATE_FILTER",
        "researchTrack": "SUPERVISED_TABULAR",
        "upstreamStrategySpecRef": {
            "strategyId": "strategy_1",
            "version": 3,
            "specHash": spec.spec_hash,
        },
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-feature-set-manifest.v1",
            {"schemaVersion": "ml-feature-set-manifest.v1", "members": ["x"]},
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1",
            "ml-decision-policy.v1",
            {
                "schemaVersion": "ml-decision-policy.v1",
                "decisionContract": "CANDIDATE_FILTER",
                "mapping": {"acceptWhen": {"gte": 0.6}},
            },
        ),
        "modelBundle": _artifact(
            "ModelBundle.v1",
            "ml-model-bundle.v1",
            {"schemaVersion": "ml-model-bundle.v1", "model": {"algorithm": "LOGISTIC"}},
        ),
        "parityReport": _artifact(
            "FeatureParityReport.v1",
            "ml-feature-parity-report.v1",
            {"schemaVersion": "ml-feature-parity-report.v1", "gatePassed": True},
        ),
        "observationReport": _artifact(
            "ObservationReport.v1",
            "ml-observation-report.v1",
            {"schemaVersion": "ml-observation-report.v1", "gatePassed": True},
        ),
        "runtimeManifest": {
            "schemaVersion": "ml-inference-runtime.v1",
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "supportedContracts": ["CANDIDATE_FILTER"],
            "sourceRevision": "git:1234567",
        },
    }
    parsed = MlStrategyRuntimeSpec.model_validate(runtime_payload)
    ml_manifest = MlStrategyReleaseManifest(
        modelStrategyId="mls_1",
        researchRunId="mlrun_1",
        decisionContract="CANDIDATE_FILTER",
        researchTrack="SUPERVISED_TABULAR",
        strategyPackageHash=compute_ml_strategy_package_hash(parsed),
        releasedBy="admin-1",
        releasedAt="2026-09-04T12:00:00Z",
    )
    runtime_payload["releaseManifest"] = ml_manifest.model_dump(
        by_alias=True, mode="json"
    )
    runtime_payload["signature"] = sign_ml_release_manifest(
        ml_manifest, key_id="ml-research-local", secret="ml-secret"
    ).model_dump(by_alias=True, mode="json")
    if tamper_model:
        runtime_payload["modelBundle"]["payload"]["model"]["algorithm"] = "MUTATED"

    release = StrategySpecReleaseMetadata(
        packageKey="mls_1",
        versionLabel="v1",
        specHash=spec.spec_hash,
        compilerVersion="ml-research-v1",
        exportedAt="2026-09-04T12:00:00Z",
        exportedBy="admin-1",
    )
    release.signature = sign_release_metadata(
        release, key_id="studio-default", secret="spec-secret"
    )
    return StrategyPackageBundle(
        manifest=StrategyPackageManifest(
            packageType="ML_STRATEGY_PACKAGE",
            metadata={"name": spec.metadata.name},
            runtimeSpecs={"mlStrategy": runtime_payload},
        ),
        normalizedSpec=spec,
        compiledSpec={},
        uiLayout={},
        releaseMetadata=release,
        compatibilityReports=[],
    )


@pytest.mark.asyncio
async def test_ml_package_import_verifies_both_spec_and_ml_release_signatures() -> None:
    repository = _Repository()
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    response = await service.import_bundle(
        StrategySpecImportRequest(bundle=_bundle(), source="cloud_release")
    )

    assert response.accepted is True
    assert len(repository.imports) == 1
    stored = repository.imports[0]["bundle"]
    assert stored.manifest.package_type == "ML_STRATEGY_PACKAGE"


@pytest.mark.asyncio
async def test_ml_package_import_rejects_mutated_model_before_persistence() -> None:
    repository = _Repository()
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    response = await service.import_bundle(
        StrategySpecImportRequest(bundle=_bundle(tamper_model=True), source="cloud_release")
    )

    assert response.accepted is False
    assert repository.imports == []
    assert any("inline_payload_hash_mismatch" in issue.message for issue in response.issues)


@pytest.mark.asyncio
async def test_rule_package_cannot_smuggle_ml_runtime_spec() -> None:
    repository = _Repository()
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )
    bundle = _bundle()
    bundle.manifest.package_type = "STRATEGY_DEFINITION_PACKAGE"

    response = await service.import_bundle(
        StrategySpecImportRequest(bundle=bundle, source="cloud_release")
    )

    assert response.accepted is False
    assert repository.imports == []
    assert any("requires packageType" in issue.message for issue in response.issues)


@pytest.mark.asyncio
async def test_ml_deployment_overview_is_hash_only_and_marks_container_isolation() -> None:
    repository = _DeploymentRepository(_bundle())
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    response = await service.get_ml_deployment_overview(41)
    payload = response.model_dump(by_alias=True, mode="json")

    assert payload["deployment"]["packageType"] == "ML_STRATEGY_PACKAGE"
    assert payload["decisionContract"] == "CANDIDATE_FILTER"
    assert payload["runtime"]["isolation"] == "container"
    assert payload["runtime"]["health"] == "NOT_CONNECTED"
    assert {item["role"] for item in payload["artifacts"]} == {
        "featureGraph",
        "decisionPolicy",
        "modelBundle",
        "parityReport",
        "observationReport",
    }
    assert "payload" not in json.dumps(payload["artifacts"])


@pytest.mark.asyncio
async def test_ml_deployment_cannot_fall_through_to_rule_runtime() -> None:
    repository = _DeploymentRepository(_bundle())
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    with pytest.raises(RuntimeError, match="ml_inference_runtime_unavailable"):
        await service.start_deployment(41)

    assert repository.status_updates == []
