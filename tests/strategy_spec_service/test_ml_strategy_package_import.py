from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyReleaseManifest,
    MlStrategyRuntimeSpec,
    compute_ml_strategy_package_hash,
    sign_ml_release_manifest,
    verify_ml_observation_report,
    verify_ml_paper_report,
)
from ati_shared_sdk.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecDocument,
    StrategySpecReleaseMetadata,
    compute_strategy_spec_hash,
)
from ati_shared_sdk.common.strategy_bundle_signing import sign_release_metadata
from src.strategy_spec_service.schemas import (
    MlStrategyRollbackRequest,
    StrategySpecDeploymentUpdateRequest,
    StrategySpecImportRequest,
)
from src.ml_inference_runtime.application import create_app as create_ml_runtime_app
import src.ml_inference_runtime.application as ml_runtime_module
import src.strategy_spec_service.service as strategy_spec_service_module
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
        runtime = MlStrategyRuntimeSpec.model_validate(
            bundle.manifest.runtime_specs["mlStrategy"]
        )
        self.status_updates: list[str] = []
        self.events: list[dict] = []
        self.runtime_rows: list[dict] = []
        self.order_rows: list[dict] = []
        self.position_groups: list[dict] = []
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
            "deployment_validation": {
                "mlRuntimeVerified": True,
                "mlQuarantineStatus": "VERIFIED",
                "mlStrategyPackageHash": runtime.release_manifest.strategy_package_hash,
            },
            "started_at": None,
            "stopped_at": None,
        }

    async def get_deployment(self, deployment_id: int):  # type: ignore[no-untyped-def]
        return dict(self.row) if deployment_id == 41 else None

    async def get_version_bundle(self, version_id: int):  # type: ignore[no-untyped-def]
        return self.bundle if version_id in {11, 12} else None

    async def get_version(self, version_id: int):  # type: ignore[no-untyped-def]
        return {"id": version_id, "package_id": 7} if version_id in {11, 12} else None

    async def deployment_is_flat_for_version_switch(self, deployment_id: int) -> bool:
        assert deployment_id == 41
        return True

    async def update_deployment(self, deployment_id: int, **kwargs):  # type: ignore[no-untyped-def]
        if deployment_id != 41:
            return None
        expected = kwargs.pop("expected_deployment_version", None)
        if expected is not None and expected != self.row["deployment_version"]:
            return None
        self.row.update(
            {
                "version_id": kwargs["version_id"],
                "version_no": 2 if kwargs["version_id"] == 12 else 1,
                "version_label": "v2" if kwargs["version_id"] == 12 else "v1",
                "runtime_profile_key": kwargs["runtime_profile_key"],
                "symbol_override": kwargs["symbol_override"],
                "runtime_override": kwargs["runtime_override"],
                "runtime_state": kwargs["runtime_state"],
                "subscription_bindings": kwargs["subscription_bindings"],
                "compatibility_snapshot": kwargs["compatibility_snapshot"],
                "deployment_validation": kwargs["deployment_validation"],
                "deployment_version": self.row["deployment_version"] + 1,
            }
        )
        return dict(self.row)

    async def update_ml_deployment_with_event(  # type: ignore[no-untyped-def]
        self, deployment_id: int, **kwargs
    ):
        event = {
            "event_name": kwargs.pop("event_name"),
            "event_type": kwargs.pop("event_type"),
            "severity": kwargs.pop("event_severity"),
            "payload": kwargs.pop("event_payload"),
        }
        kwargs.pop("package_id")
        kwargs.pop("run_id")
        updated = await self.update_deployment(deployment_id, **kwargs)
        if updated is None:
            return None
        self.events.append(event)
        return updated

    async def update_deployment_status(self, deployment_id: int, *, status: str):  # type: ignore[no-untyped-def]
        self.status_updates.append(status)
        self.row["status"] = status
        return dict(self.row)

    async def runtime_event_exists(self, **kwargs):  # type: ignore[no-untyped-def]
        return False

    async def list_runtime_events(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return list(self.runtime_rows)

    async def record_event(self, **kwargs):  # type: ignore[no-untyped-def]
        self.events.append(kwargs)
        return {"id": len(self.events), **kwargs}

    async def list_orders_for_spec(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return list(self.order_rows)

    async def list_position_groups(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        return list(self.position_groups)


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


def _bundle(
    *,
    tamper_model: bool = False,
    shadow_candidate: bool = False,
    decision_contract: str = "CANDIDATE_FILTER",
    package_stage: str | None = None,
) -> StrategyPackageBundle:
    is_signal_score = decision_contract == "SIGNAL_SCORE"
    is_target_position = decision_contract == "TARGET_POSITION"
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {
                "workflowId": "strategy_1",
                "name": (
                    "ML target position"
                    if is_target_position
                    else "ML direct signal score"
                    if is_signal_score
                    else "ML candidate filter"
                ),
            },
            "stageGraphSpec": {
                "nodes": (
                    [
                        {
                            "nodeId": "bars",
                            "type": "source.market_bars",
                            "title": "Bars",
                            "config": {
                                "symbol": "MNQ",
                                "timeframe": "5m",
                                "lookbackBars": 1,
                            },
                        },
                        {
                            "nodeId": "model-decision",
                            "type": "decision.ml_signal_score",
                            "title": "ML Signal Score",
                            "config": {
                                "version": "ml_signal_score.v1",
                                "decisionContract": "SIGNAL_SCORE",
                            },
                        },
                        {
                            "nodeId": "signals",
                            "type": "execution.trade_signal_batch",
                            "title": "Signals",
                            "config": {},
                        },
                    ]
                    if is_signal_score
                    else [
                        {
                            "nodeId": "bars",
                            "type": "source.market_bars",
                            "title": "Bars",
                            "config": {
                                "symbol": "MNQ",
                                "timeframe": "5m",
                                "lookbackBars": 1,
                            },
                        },
                        {
                            "nodeId": "target-position",
                            "type": "decision.ml_target_position",
                            "title": "ML Target Position",
                            "config": {
                                "version": "ml_target_position.v1",
                                "decisionContract": "TARGET_POSITION",
                            },
                        },
                    ]
                    if is_target_position
                    else []
                ),
                "edges": (
                    [
                        {
                            "fromNodeId": "bars",
                            "toNodeId": "model-decision",
                            "toInputKey": "bars",
                            "fromPath": "$.data.bars",
                        },
                        {
                            "fromNodeId": "model-decision",
                            "toNodeId": "signals",
                            "toInputKey": "decision",
                            "fromPath": "$",
                        },
                    ]
                    if is_signal_score
                    else [
                        {
                            "fromNodeId": "bars",
                            "toNodeId": "target-position",
                            "toInputKey": "bars",
                            "fromPath": "$.data.bars",
                        }
                    ]
                    if is_target_position
                    else []
                ),
                "outputNodeId": (
                    "target-position"
                    if is_target_position
                    else "signals"
                    if is_signal_score
                    else None
                ),
            },
        }
    )
    spec.spec_hash = compute_strategy_spec_hash(spec)
    resolved_package_stage = package_stage or (
        "SHADOW_CANDIDATE" if shadow_candidate else "RELEASED"
    )
    runtime_payload = {
        "schemaVersion": "ml-strategy-runtime.v1",
        "packageStage": resolved_package_stage,
        "modelStrategyId": "mls_1",
        "researchRunId": "mlrun_1",
        "decisionContract": decision_contract,
        "researchTrack": "OFFLINE_RL" if is_target_position else "SUPERVISED_TABULAR",
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-feature-set-manifest.v1",
            {
                "schemaVersion": "ml-feature-set-manifest.v1",
                "members": ["session_progress"],
            },
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1",
            "ml-decision-policy.v1",
            {
                "schemaVersion": "ml-decision-policy.v1",
                "decisionContract": decision_contract,
                "mapping": (
                    {
                        "longWhen": {"gte": 0.6},
                        "shortWhen": {"lte": 0.4},
                        "otherwise": "NO_SCORE",
                        "missingInputAction": "NO_SCORE",
                        "modelLoadFailureAction": "NO_SCORE",
                    }
                    if is_signal_score
                    else {
                        "allowedPositions": [-1, 0, 1],
                        "invalidAction": "FLAT",
                        "missingInputAction": "FLAT",
                        "modelLoadFailureAction": "FLAT",
                        "orderAuthority": "NONE",
                    }
                    if is_target_position
                    else {
                        "acceptWhen": {"gte": 0.6},
                        "vetoWhen": {"lt": 0.4},
                        "uncertainAction": "VETO",
                    }
                ),
            },
        ),
        "modelBundle": _artifact(
            "ModelBundle.v1",
            "ml-model-bundle.v1",
            {
                "schemaVersion": "ml-model-bundle.v1",
                "model": {
                    "schemaVersion": "ati-logistic-model.v1",
                    "algorithm": "LOGISTIC_REGRESSION_GRADIENT_DESCENT",
                    "featureNames": ["session_progress"],
                    "weights": [3.0],
                    "intercept": -0.5,
                    "normalization": {"mean": [0.0], "scale": [1.0]},
                },
            },
        ),
        "parityReport": _artifact(
            "PolicyParityReport.v1" if is_target_position else "FeatureParityReport.v1",
            "ml-policy-parity-report.v1" if is_target_position else "ml-feature-parity-report.v1",
            {
                "schemaVersion": (
                    "ml-policy-parity-report.v1"
                    if is_target_position
                    else "ml-feature-parity-report.v1"
                ),
                "gatePassed": True,
            },
        ),
        "runtimeManifest": {
            "schemaVersion": "ml-inference-runtime.v1",
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "supportedContracts": [decision_contract],
            "sourceRevision": "git:1234567",
        },
        "observationThresholds": {
            "minimumSessions": 2,
            "minimumDecisions": 2,
            "maximumMissingRate": 0,
            "maximumErrorRate": 0,
            "maximumP95LatencyMs": 5,
            "requireZeroOrders": True,
        },
    }
    if decision_contract == "CANDIDATE_FILTER":
        runtime_payload["upstreamStrategySpecRef"] = {
            "strategyId": "strategy_1",
            "version": 3,
            "specHash": spec.spec_hash,
        }
    if resolved_package_stage != "SHADOW_CANDIDATE":
        runtime_payload["observationReport"] = _artifact(
            "ObservationReport.v1",
            "ml-observation-report.v1",
            {"schemaVersion": "ml-observation-report.v1", "gatePassed": True},
        )
    if resolved_package_stage == "PAPER_CANDIDATE":
        runtime_payload["paperThresholds"] = {
            "minimumSessions": 1,
            "minimumDecisions": 1,
            "minimumOrdersSubmitted": 1,
            "maximumAbsPosition": 1,
            "maximumOrderRejectRate": 0.1,
            "maximumRuntimeErrors": 0,
        }
        runtime_payload["shadowReportHash"] = "d" * 64
    parsed = MlStrategyRuntimeSpec.model_validate(runtime_payload)
    ml_manifest = MlStrategyReleaseManifest(
        modelStrategyId="mls_1",
        researchRunId="mlrun_1",
        decisionContract=decision_contract,
        researchTrack="OFFLINE_RL" if is_target_position else "SUPERVISED_TABULAR",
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
    runtime = MlStrategyRuntimeSpec.model_validate(
        repository.bundle.manifest.runtime_specs["mlStrategy"]
    )
    repository.row["deployment_validation"] = {
        "mlRuntimeVerified": True,
        "mlQuarantineStatus": "VERIFIED",
        "mlStrategyPackageHash": runtime.release_manifest.strategy_package_hash,
    }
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
    assert payload["runtime"]["health"] == "UNAVAILABLE"
    assert payload["runtime"]["attestation"] is None
    assert payload["quarantineStatus"] == "VERIFIED"
    assert {item["role"] for item in payload["artifacts"]} == {
        "featureGraph",
        "decisionPolicy",
        "modelBundle",
        "parityReport",
        "observationReport",
    }
    assert "payload" not in json.dumps(payload["artifacts"])


@pytest.mark.asyncio
async def test_ml_runtime_bootstrap_cannot_fall_through_to_rule_runtime() -> None:
    repository = _DeploymentRepository(_bundle())
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    with pytest.raises(RuntimeError, match="ml_inference_runtime_unavailable"):
        await service._validate_ml_runtime_readiness(repository.bundle, repository.row)

    assert repository.status_updates == []


@pytest.mark.asyncio
async def test_ml_runtime_bootstrap_rejects_missing_verification_projection(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(_bundle())
    repository.row["deployment_validation"] = {}
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_inference_runtime_url="http://ml-inference-runtime:8120",
    )

    async def healthy(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("blocked package must not probe or start the runtime")

    monkeypatch.setattr(service, "_require_compatible_ml_inference_runtime", healthy)
    with pytest.raises(ValueError, match="ml_strategy_deployment_not_verified"):
        await service._validate_ml_runtime_readiness(repository.bundle, repository.row)

    assert repository.status_updates == []


@pytest.mark.asyncio
async def test_validation_runtime_bootstrap_does_not_select_execution_environment(monkeypatch) -> None:
    repository = _DeploymentRepository(
        _bundle(
            decision_contract="TARGET_POSITION",
            package_stage="PAPER_CANDIDATE",
        )
    )

    async def live_capability():
        return "live-adapter", {"environment": "LIVE"}

    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_inference_runtime_url="http://ml-inference-runtime:8120",
        broker_capability_provider=live_capability,
    )

    from unittest.mock import AsyncMock
    service._broker_capability_provider = AsyncMock(side_effect=AssertionError('Runtime readiness is independent of broker selection'))
    monkeypatch.setattr(service, '_require_compatible_ml_inference_runtime', AsyncMock(return_value={}))
    await service._validate_ml_runtime_readiness(repository.bundle, repository.row)
    service._broker_capability_provider.assert_not_awaited()

    assert repository.status_updates == []


@pytest.mark.asyncio
async def test_stopped_ml_version_switch_is_cas_and_preserves_rollback_pointer() -> None:
    repository = _DeploymentRepository(_bundle())
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )
    service._validate_deployment_workflow = lambda *_args, **_kwargs: {  # type: ignore[method-assign]
        "valid": True,
        "issues": [],
    }

    switched = await service.update_deployment(
        41,
        StrategySpecDeploymentUpdateRequest(
            versionId=12,
            expectedDeploymentVersion=1,
        ),
    )
    activation = switched.deployment_validation["mlActivation"]
    assert switched.version_id == 12
    assert switched.deployment_version == 2
    assert activation["activeVersionId"] == 12
    assert activation["rollbackVersionId"] == 11
    assert [event["event_name"] for event in repository.events] == [
        "ml.deployment.version.switched"
    ]
    assert repository.events[0]["payload"]["deploymentVersion"] == 2

    with pytest.raises(ValueError, match="ml_strategy_deployment_revision_conflict"):
        await service.update_deployment(
            41,
            StrategySpecDeploymentUpdateRequest(
                versionId=11,
                expectedDeploymentVersion=1,
            ),
        )

    saved_activation = repository.row["deployment_validation"]["mlActivation"]
    original_hash = activation["rollbackPackageHash"]
    assert saved_activation.pop("rollbackPackageHash") == original_hash
    request = MlStrategyRollbackRequest(expectedDeploymentVersion=2)
    with pytest.raises(ValueError, match="^ml_strategy_rollback_target_hash_conflict$"):
        await service.rollback_ml_deployment(41, request)
    saved_activation["rollbackPackageHash"] = "0" * 64
    with pytest.raises(ValueError, match="^ml_strategy_rollback_target_hash_conflict$"):
        await service.rollback_ml_deployment(41, request)
    assert repository.row["version_id"] == 12
    assert repository.row["deployment_version"] == 2
    assert len(repository.events) == 1

    saved_activation["rollbackPackageHash"] = original_hash
    rolled_back = await service.rollback_ml_deployment(
        41,
        request,
    )
    assert rolled_back.version_id == 11
    assert rolled_back.deployment_version == 3
    assert rolled_back.deployment_validation["mlActivation"]["rollbackVersionId"] == 12
    assert [event["event_name"] for event in repository.events] == [
        "ml.deployment.version.switched",
        "ml.deployment.rollback.completed",
    ]
    assert repository.events[-1]["payload"]["deploymentVersion"] == 3


@pytest.mark.asyncio
async def test_running_ml_deployment_rejects_version_switch_and_rollback() -> None:
    repository = _DeploymentRepository(_bundle())
    repository.row["status"] = "running"
    repository.row["deployment_validation"]["mlActivation"] = {
        "activeVersionId": 12,
        "rollbackVersionId": 11,
    }
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )

    with pytest.raises(
        ValueError, match="ml_strategy_version_change_requires_stopped_deployment"
    ):
        await service.update_deployment(
            41,
            StrategySpecDeploymentUpdateRequest(
                versionId=12,
                expectedDeploymentVersion=1,
            ),
        )
    with pytest.raises(
        ValueError, match="ml_strategy_rollback_requires_stopped_deployment"
    ):
        await service.rollback_ml_deployment(
            41,
            MlStrategyRollbackRequest(expectedDeploymentVersion=1),
        )


@pytest.mark.asyncio
async def test_strategy_spec_calls_container_runtime_and_validates_response(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "ml-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:1234567")
    runtime_app = create_ml_runtime_app()
    original_client = httpx.AsyncClient

    def asgi_client(**kwargs):  # type: ignore[no-untyped-def]
        return original_client(
            transport=httpx.ASGITransport(app=runtime_app),
            base_url="http://ml-inference-runtime",
            timeout=kwargs.get("timeout", 5.0),
        )

    monkeypatch.setattr(strategy_spec_service_module.httpx, "AsyncClient", asgi_client)
    bundle = _bundle()
    service = StrategySpecService(
        repository=_DeploymentRepository(bundle),  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_inference_runtime_url="http://ml-inference-runtime:8120",
    )
    ml_runtime = service._require_verified_ml_runtime_spec(bundle)
    health = await service._require_compatible_ml_inference_runtime(ml_runtime)
    overview = await service.get_ml_deployment_overview(41)
    decision = await service._evaluate_ml_shadow_decision(
        ml_runtime=ml_runtime,
        workflow=SimpleNamespace(
            execution_profile=SimpleNamespace(timeframe="5m"),
            nodes=[SimpleNamespace(node_id="bars", config={"timeframe": "5m"})],
        ),
        workflow_inputs={
            "bars": [
                {
                    "timestamp": "2026-09-04T12:00:00Z",
                    "open": 100,
                    "high": 102,
                    "low": 99,
                    "close": 101,
                    "volume": 1000,
                }
            ]
        },
        trigger={"timeframe": "5m", "timestamp": "2026-09-04T12:05:00Z"},
        signal={"symbol": "MNQ", "action": "buy"},
    )

    assert health["executionEnvironment"] == "container"
    assert overview.runtime["health"] == "HEALTHY"
    assert overview.runtime["attestation"]["imageDigest"] == "sha256:" + "b" * 64
    assert decision["decisionContract"] == "CANDIDATE_FILTER"
    assert decision["executionMode"] == "SHADOW"


@pytest.mark.asyncio
async def test_strategy_spec_accepts_signal_score_container_decision(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "ml-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:1234567")
    runtime_app = create_ml_runtime_app()
    original_client = httpx.AsyncClient

    def asgi_client(**kwargs):  # type: ignore[no-untyped-def]
        return original_client(
            transport=httpx.ASGITransport(app=runtime_app),
            base_url="http://ml-inference-runtime",
            timeout=kwargs.get("timeout", 5.0),
        )

    monkeypatch.setattr(strategy_spec_service_module.httpx, "AsyncClient", asgi_client)
    bundle = _bundle(decision_contract="SIGNAL_SCORE")
    service = StrategySpecService(
        repository=_DeploymentRepository(bundle),  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_inference_runtime_url="http://ml-inference-runtime:8120",
    )
    ml_runtime = service._require_verified_ml_runtime_spec(bundle)

    decision = await service._evaluate_ml_shadow_decision(
        ml_runtime=ml_runtime,
        workflow=SimpleNamespace(
            execution_profile=SimpleNamespace(timeframe="5m"),
            nodes=[SimpleNamespace(node_id="bars", config={"timeframe": "5m"})],
        ),
        workflow_inputs={
            "bars": [
                {
                    "timestamp": "2026-09-04T12:00:00Z",
                    "open": 100,
                    "high": 102,
                    "low": 99,
                    "close": 101,
                    "volume": 1000,
                }
            ]
        },
        trigger={"timeframe": "5m", "timestamp": "2026-09-04T12:05:00Z"},
        signal=None,
    )

    assert decision["decisionContract"] == "SIGNAL_SCORE"
    assert decision["decision"] in {"BUY", "SELL", "NO_SCORE"}


@pytest.mark.asyncio
async def test_signal_score_shadow_injects_container_receipt_and_never_trades(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(_bundle(decision_contract="SIGNAL_SCORE"))
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )
    workflow = SimpleNamespace(
        workflow_id="ml-signal-score-shadow",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="bars",
                node_type="source.market_bars",
                enabled=True,
                config={"timeframe": "5m"},
            ),
            SimpleNamespace(
                node_id="model-decision",
                node_type="decision.ml_signal_score",
                enabled=True,
                config={"decisionContract": "SIGNAL_SCORE"},
            ),
        ],
    )
    captured_variables: dict = {}

    async def workflow_run(*_args, **kwargs):  # type: ignore[no-untyped-def]
        captured_variables.update(kwargs["variables"])
        return SimpleNamespace(
            status="completed",
            error=None,
            validation_issues=[],
            node_runs=[],
            output={
                "runtimeSignals": [
                    {
                        "action": "BUY",
                        "symbol": "MNQ",
                        "timestamp": "2026-09-04T12:05:00Z",
                        "reason": "verified_ml_signal_score",
                    }
                ]
            },
        )

    async def runtime_inputs(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "bars": [
                {
                    "timestamp": "2026-09-04T12:00:00Z",
                    "open": 100,
                    "high": 102,
                    "low": 99,
                    "close": 101,
                    "volume": 1000,
                }
            ]
        }

    async def no_state(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {}

    async def no_events(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return None

    async def same_deployment(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return repository.row

    async def shadow_decision(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "schemaVersion": "ml-decision.v1",
            "packageHash": "x" * 64,
            "modelStrategyId": "mls_1",
            "decisionContract": "SIGNAL_SCORE",
            "executionMode": "SHADOW",
            "score": 0.72,
            "decision": "BUY",
            "features": {"session_progress": 0.5},
            "latencyMs": 1.2,
        }

    async def forbidden_position_group(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("Signal Score Shadow must not create a position group")

    monkeypatch.setattr(
        strategy_spec_service_module.StrategyStudioWorkflowEngine,
        "run",
        workflow_run,
    )
    service._has_strategy_spec_document = lambda *_args: False  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: workflow  # type: ignore[method-assign]
    service._build_runtime_signal_state = no_state  # type: ignore[method-assign]
    service._build_workflow_runtime_inputs = runtime_inputs  # type: ignore[method-assign]
    service._workflow_market_input_issues = lambda **_kwargs: []  # type: ignore[method-assign]
    service._record_workflow_runtime_events = no_events  # type: ignore[method-assign]
    service._clear_runtime_blocking_error = same_deployment  # type: ignore[method-assign]
    service._record_processed_workflow_bars = same_deployment  # type: ignore[method-assign]
    service._resolve_strategy_runtime_contract_identity = no_state  # type: ignore[method-assign]
    service._resolve_workflow_risk_atr = lambda *_args: None  # type: ignore[method-assign]
    service._resolve_signal_node_id = lambda *_args: "model-decision"  # type: ignore[method-assign]
    service._evaluate_ml_shadow_decision = shadow_decision  # type: ignore[method-assign]
    service._ensure_position_group = forbidden_position_group  # type: ignore[method-assign]
    service._record_paper_runtime_parity_cycle = no_events  # type: ignore[method-assign]

    await service._emit_runtime_signal_flow(
        deployment=repository.row,
        bundle=repository.bundle,
        trigger={"timeframe": "5m", "timestamp": "2026-09-04T12:05:00Z"},
    )

    assert captured_variables["__mlSignalScoreDecision__"]["decision"] == "BUY"
    names = [event["event_name"] for event in repository.events]
    assert "ml.shadow_decision.recorded" in names
    assert "signal.generated" in names
    assert not any(name.startswith("risk.") or name.startswith("order.") for name in names)


def test_signal_score_package_requires_exactly_one_dedicated_workflow_node() -> None:
    service = StrategySpecService(repository=_Repository())  # type: ignore[arg-type]

    assert (
        service._require_ml_signal_score_node_id(
            SimpleNamespace(
                nodes=[
                    SimpleNamespace(
                        node_id="model-decision",
                        node_type="decision.ml_signal_score",
                        enabled=True,
                    )
                ]
            )
        )
        == "model-decision"
    )
    with pytest.raises(RuntimeError, match="ml_signal_score_workflow_node_required"):
        service._require_ml_signal_score_node_id(SimpleNamespace(nodes=[]))
    with pytest.raises(RuntimeError, match="ml_signal_score_workflow_node_required"):
        service._require_ml_signal_score_node_id(
            SimpleNamespace(
                nodes=[
                    SimpleNamespace(
                        node_id="model-a",
                        node_type="decision.ml_signal_score",
                        enabled=True,
                    ),
                    SimpleNamespace(
                        node_id="model-b",
                        node_type="decision.ml_signal_score",
                        enabled=True,
                    ),
                ]
            )
        )


@pytest.mark.asyncio
async def test_candidate_filter_shadow_records_decision_before_any_trade_authority(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(_bundle())
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )
    workflow = SimpleNamespace(
        workflow_id="ml-shadow-workflow",
        execution_profile=SimpleNamespace(symbol="MNQ", timeframe="5m"),
        nodes=[SimpleNamespace(node_id="bars", config={"timeframe": "5m"})],
    )

    async def workflow_run(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            status="completed",
            error=None,
            validation_issues=[],
            node_runs=[],
            output={
                "runtimeSignals": [
                    {
                        "action": "buy",
                        "symbol": "MNQ",
                        "timestamp": "2026-09-04T12:05:00Z",
                        "reason": "candidate",
                    }
                ]
            },
        )

    async def no_state(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {}

    async def no_events(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return None

    async def same_deployment(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return repository.row

    async def shadow_decision(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "packageHash": "x" * 64,
            "modelStrategyId": "mls_1",
            "decisionContract": "CANDIDATE_FILTER",
            "executionMode": "SHADOW",
            "score": 0.72,
            "decision": "ACCEPT",
            "features": {"session_progress": 0.5},
            "latencyMs": 1.2,
        }

    async def forbidden_position_group(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("Shadow must stop before position-group creation")

    monkeypatch.setattr(strategy_spec_service_module.StrategyStudioWorkflowEngine, "run", workflow_run)
    service._has_strategy_spec_document = lambda *_args: False  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: workflow  # type: ignore[method-assign]
    service._build_runtime_signal_state = no_state  # type: ignore[method-assign]
    service._build_workflow_runtime_inputs = no_state  # type: ignore[method-assign]
    service._workflow_market_input_issues = lambda **_kwargs: []  # type: ignore[method-assign]
    service._record_workflow_runtime_events = no_events  # type: ignore[method-assign]
    service._clear_runtime_blocking_error = same_deployment  # type: ignore[method-assign]
    service._record_processed_workflow_bars = same_deployment  # type: ignore[method-assign]
    service._resolve_strategy_runtime_contract_identity = no_state  # type: ignore[method-assign]
    service._resolve_workflow_risk_atr = lambda *_args: None  # type: ignore[method-assign]
    service._resolve_signal_node_id = lambda *_args: "signal-node"  # type: ignore[method-assign]
    service._evaluate_ml_shadow_decision = shadow_decision  # type: ignore[method-assign]
    service._ensure_position_group = forbidden_position_group  # type: ignore[method-assign]
    service._record_paper_runtime_parity_cycle = no_events  # type: ignore[method-assign]

    await service._emit_runtime_signal_flow(
        deployment=repository.row,
        bundle=repository.bundle,
    )

    names = [event["event_name"] for event in repository.events]
    assert "ml.shadow_decision.recorded" in names
    assert not any(name.startswith("risk.") or name.startswith("order.") for name in names)


@pytest.mark.asyncio
async def test_paper_target_position_crosses_into_standard_risk_authority(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(
        _bundle(
            decision_contract="TARGET_POSITION",
            package_stage="PAPER_CANDIDATE",
        )
    )
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
    )
    workflow = SimpleNamespace(
        workflow_id="ml-paper-target-position",
        execution_profile=SimpleNamespace(symbol="AAPL", timeframe="5m"),
        nodes=[
            SimpleNamespace(
                node_id="target-position",
                node_type="decision.ml_target_position",
                type="decision.ml_target_position",
                enabled=True,
                config={"decisionContract": "TARGET_POSITION"},
            )
        ],
    )

    async def workflow_run(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return SimpleNamespace(
            status="completed",
            error=None,
            validation_issues=[],
            node_runs=[],
            output={"decision": "LONG", "targetPosition": 1},
        )

    async def no_state(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {}

    async def no_events(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return None

    async def same_deployment(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return repository.row

    async def paper_decision(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "schemaVersion": "ml-decision.v1",
            "packageHash": "x" * 64,
            "modelStrategyId": "mls_1",
            "decisionContract": "TARGET_POSITION",
            "executionMode": "PAPER",
            "score": 0.8,
            "decision": "LONG",
            "targetPosition": 1,
            "features": {"session_progress": 0.5},
            "latencyMs": 1.2,
        }

    async def position_group(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "position_group_id": 9,
            "status": "closed",
            "net_quantity": 0,
            "metadata": {},
        }

    monkeypatch.setattr(strategy_spec_service_module.StrategyStudioWorkflowEngine, "run", workflow_run)
    service._has_strategy_spec_document = lambda *_args: False  # type: ignore[method-assign]
    service._build_workflow_definition = lambda *_args, **_kwargs: workflow  # type: ignore[method-assign]
    service._build_runtime_signal_state = no_state  # type: ignore[method-assign]
    service._build_workflow_runtime_inputs = no_state  # type: ignore[method-assign]
    service._workflow_market_input_issues = lambda **_kwargs: []  # type: ignore[method-assign]
    service._record_workflow_runtime_events = no_events  # type: ignore[method-assign]
    service._clear_runtime_blocking_error = same_deployment  # type: ignore[method-assign]
    service._record_processed_workflow_bars = same_deployment  # type: ignore[method-assign]
    service._resolve_strategy_runtime_contract_identity = no_state  # type: ignore[method-assign]
    service._resolve_workflow_risk_atr = lambda *_args: None  # type: ignore[method-assign]
    service._evaluate_ml_shadow_decision = paper_decision  # type: ignore[method-assign]
    service._ensure_position_group = position_group  # type: ignore[method-assign]
    service._evaluate_daily_trade_limit = no_events  # type: ignore[method-assign]
    service._record_paper_runtime_parity_cycle = no_events  # type: ignore[method-assign]

    await service._emit_runtime_signal_flow(
        deployment=repository.row,
        bundle=repository.bundle,
        trigger={"timeframe": "5m", "timestamp": "2026-09-05T09:10:00Z"},
    )

    names = [event["event_name"] for event in repository.events]
    assert "ml.paper_decision.recorded" in names
    assert "signal.generated" in names
    assert "risk.checked" in names
    assert "order.submit_skipped" in names


@pytest.mark.asyncio
async def test_stopped_shadow_deployment_seals_signed_observation_report(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(_bundle(shadow_candidate=True))
    repository.row.update(
        {
            "status": "stopped",
            "started_at": "2026-09-03T00:00:00+00:00",
            "stopped_at": "2026-09-04T23:59:00+00:00",
        }
    )
    repository.runtime_rows = [
        {
            "id": 11,
            "event_type": "ml_decision",
            "event_name": "ml.shadow_decision.recorded",
            "severity": "info",
            "payload": {
                "decision": "ACCEPT",
                "score": 0.72,
                "latencyMs": 2.1,
                "timestamp": "2026-09-03T12:00:00+00:00",
                "orderSubmitted": False,
            },
            "occurred_at": "2026-09-03T12:00:01+00:00",
        },
        {
            "id": 12,
            "event_type": "ml_decision",
            "event_name": "ml.shadow_decision.recorded",
            "severity": "info",
            "payload": {
                "decision": "VETO",
                "score": 0.31,
                "latencyMs": 2.8,
                "timestamp": "2026-09-04T12:00:00+00:00",
                "orderSubmitted": False,
            },
            "occurred_at": "2026-09-04T12:00:01+00:00",
        },
    ]
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_observation_signing_key_id="local-observation",
        ml_observation_signing_secret="observation-secret",
    )

    async def healthy(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "sourceRevision": "git:1234567",
            "supportedContracts": ["CANDIDATE_FILTER"],
            "executionEnvironment": "container",
        }

    monkeypatch.setattr(service, "_require_compatible_ml_inference_runtime", healthy)
    envelope = await service.seal_ml_observation_report(
        41,
        research_run_id="mlrun_1",
    )
    verified = verify_ml_observation_report(
        envelope.model_dump(by_alias=True, mode="json"),
        key_id="local-observation",
        secret="observation-secret",
    )

    assert verified.gate_passed is True
    assert verified.metrics.accepted == 1
    assert verified.metrics.vetoed == 1
    assert verified.metrics.orders_submitted == 0
    assert repository.events[-1]["event_name"] == "ml.observation_report.sealed"


@pytest.mark.asyncio
async def test_standard_shadow_import_and_seal_keep_distinct_signal_funnel(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from ati_shared_sdk.common.ml_signal import OutputContract, ConfidencePolicy, build_signal_receipt
    bundle = _bundle(shadow_candidate=True, decision_contract="SIGNAL_SCORE")
    raw = bundle.manifest.runtime_specs["mlStrategy"]
    contract = OutputContract.model_validate({"decisionContract":"SIGNAL_SCORE", "labelSpecRef":"a"*64,
        "horizonBars":3, "rawOutputKind":"BINARY_PROBABILITY", "rawOutputUnit":"PROBABILITY", "probabilitySource":"NATIVE",
        "positiveClass":"UP", "mutuallyExclusiveExhaustive":True,
        "classes":[{"label":"UP","event":"positive forward return","action":"BUY"},
                   {"label":"NOT_UP","event":"non-positive forward return","action":"HOLD"}]})
    policy = {"schemaVersion":"ml-decision-policy.v2", "decisionContract":"SIGNAL_SCORE",
        "outputContract":contract.model_dump(by_alias=True,mode="json"), "outputContractRef":contract.ref,
        "confidencePolicy":ConfidencePolicy(confidenceThreshold=.60).model_dump(by_alias=True,mode="json"),
        "missingInputAction":"BLOCK_NEW_ENTRY"}
    raw["decisionPolicy"] = _artifact("DecisionPolicy.v1", "ml-decision-policy.v2", policy)
    raw["runtimeManifest"]["contractVersion"] = "ml-decision.v2"
    raw.pop("releaseManifest"); raw.pop("signature")
    runtime = MlStrategyRuntimeSpec.model_validate(raw)
    digest = compute_ml_strategy_package_hash(runtime)
    manifest = MlStrategyReleaseManifest(modelStrategyId="mls_1", researchRunId="mlrun_1", decisionContract="SIGNAL_SCORE",
        researchTrack="SUPERVISED_TABULAR", strategyPackageHash=digest, releasedBy="admin-1", releasedAt="2026-09-04T12:00:00Z")
    raw["releaseManifest"] = manifest.model_dump(by_alias=True, mode="json")
    raw["signature"] = sign_ml_release_manifest(manifest, key_id="ml-research-local", secret="ml-secret").model_dump(by_alias=True,mode="json")
    importer = _Repository()
    imported = await StrategySpecService(repository=importer, bundle_signature_secret="spec-secret", ml_bundle_signature_secret="ml-secret").import_bundle(
        StrategySpecImportRequest(bundle=bundle, source="cloud_release"))
    assert imported.accepted is True, imported.issues
    repository = _DeploymentRepository(bundle)
    repository.row.update({"status":"stopped", "started_at":"2026-09-03T00:00:00+00:00"})
    now = datetime(2026, 9, 3, 12, tzinfo=timezone.utc)
    for index, probability in enumerate([.15, .58, .8, .5, .5, .5]):
        stamp = now+timedelta(days=index)
        receipt = build_signal_receipt(contract, probability, bundleRef=digest, inferenceId=f"infer-{index}",
            symbol="MNQ", timeframe="5m", decisionTime=stamp, informationCutoff=stamp, availableAt=stamp, validUntil=stamp+timedelta(minutes=5))
        payload = receipt.model_dump(by_alias=True, mode="json")
        if index >= 4:
            payload.update({"status":"NOT_READY" if index == 4 else "ERROR", "reasonCode":"FIXTURE_STATE"})
        repository.runtime_rows.append({"id":index+1, "event_type":"ml_decision", "event_name":"ml.shadow_decision.recorded",
            "severity":"info", "payload":{"signalReceipt":payload,"packageHash":digest,"latencyMs":2,"orderSubmitted":False},
            "occurred_at":stamp.isoformat()})
    service = StrategySpecService(repository=repository, bundle_signature_secret="spec-secret", ml_bundle_signature_secret="ml-secret",
        ml_observation_signing_key_id="local-observation", ml_observation_signing_secret="observation-secret")
    async def healthy(*_args, **_kwargs):
        return {**raw["runtimeManifest"], "executionEnvironment":"container"}
    monkeypatch.setattr(service, "_require_compatible_ml_inference_runtime", healthy)
    envelope = await service.seal_ml_observation_report(41, research_run_id="mlrun_1")
    report = verify_ml_observation_report(envelope.model_dump(by_alias=True,mode="json"), key_id="local-observation", secret="observation-secret")
    assert report.metrics.signal_funnel == {"BUY":2,"SELL":0,"MODEL_HOLD":1,"LOW_CONFIDENCE":1,"CONFIDENCE_PASSED":1,"ABSTAIN":1,"NOT_READY":1,"ERROR":1}
    assert report.metrics.runtime_errors == report.metrics.missing_inputs == 1
    assert report.metrics.orders_submitted == 0 and report.gate_passed is False


@pytest.mark.asyncio
async def test_stopped_target_position_shadow_seals_signed_observation_report(
    monkeypatch,
) -> None:
    repository = _DeploymentRepository(
        _bundle(shadow_candidate=True, decision_contract="TARGET_POSITION")
    )
    repository.row.update(
        {
            "status": "stopped",
            "started_at": "2026-09-03T00:00:00+00:00",
            "stopped_at": "2026-09-04T23:59:00+00:00",
        }
    )
    repository.runtime_rows = [
        {
            "id": event_id,
            "event_type": "ml_decision",
            "event_name": "ml.shadow_decision.recorded",
            "severity": "info",
            "payload": {
                "decision": decision,
                "targetPosition": target_position,
                "score": 0.8,
                "latencyMs": 2.0 + event_id / 100,
                "timestamp": timestamp,
                "orderSubmitted": False,
            },
            "occurred_at": timestamp,
        }
        for event_id, decision, target_position, timestamp in (
            (11, "SHORT", -1, "2026-09-03T12:00:00+00:00"),
            (12, "FLAT", 0, "2026-09-03T13:00:00+00:00"),
            (13, "LONG", 1, "2026-09-04T12:00:00+00:00"),
        )
    ]
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_observation_signing_secret="observation-secret",
    )

    async def healthy(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "sourceRevision": "git:1234567",
            "supportedContracts": ["TARGET_POSITION"],
            "executionEnvironment": "container",
        }

    monkeypatch.setattr(service, "_require_compatible_ml_inference_runtime", healthy)
    envelope = await service.seal_ml_observation_report(
        41,
        research_run_id="mlrun_1",
    )
    verified = verify_ml_observation_report(
        envelope.model_dump(by_alias=True, mode="json"),
        key_id="local-spec-runtime-observation",
        secret="observation-secret",
    )

    assert verified.decision_contract == "TARGET_POSITION"
    assert verified.gate_passed is True
    assert verified.metrics.short_positions == 1
    assert verified.metrics.flat_positions == 1
    assert verified.metrics.long_positions == 1
    assert verified.metrics.orders_submitted == 0


@pytest.mark.asyncio
async def test_running_deployment_cannot_seal_moving_observation_window() -> None:
    repository = _DeploymentRepository(_bundle())
    repository.row["status"] = "running"
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_observation_signing_secret="observation-secret",
    )

    with pytest.raises(ValueError, match="requires_stopped_deployment"):
        await service.seal_ml_observation_report(
            41,
            research_run_id="mlrun_1",
        )


@pytest.mark.asyncio
async def test_stopped_paper_candidate_seals_signed_rl13_report(monkeypatch) -> None:
    repository = _DeploymentRepository(
        _bundle(
            decision_contract="TARGET_POSITION",
            package_stage="PAPER_CANDIDATE",
        )
    )
    repository.row.update(
        {
            "status": "stopped",
            "started_at": "2026-09-05T09:00:00+00:00",
            "stopped_at": "2026-09-05T10:00:00+00:00",
        }
    )
    repository.runtime_rows = [
        {
            "id": 21,
            "event_type": "ml_decision",
            "event_name": "ml.paper_decision.recorded",
            "severity": "info",
            "payload": {
                "decision": "LONG",
                "targetPosition": 1,
                "timestamp": "2026-09-05T09:10:00+00:00",
            },
            "occurred_at": "2026-09-05T09:10:00+00:00",
        }
    ]
    repository.order_rows = [
        {
            "id": 1,
            "side": "buy",
            "quantity": 1,
            "filled_quantity": 1,
            "status": "filled",
            "created_at": "2026-09-05T09:11:00+00:00",
        },
        {
            "id": 2,
            "side": "sell",
            "quantity": 1,
            "filled_quantity": 1,
            "status": "filled",
            "created_at": "2026-09-05T09:50:00+00:00",
        },
    ]
    repository.position_groups = [
        {"position_group_id": 1, "status": "closed", "net_quantity": 0}
    ]
    service = StrategySpecService(
        repository=repository,  # type: ignore[arg-type]
        bundle_signature_secret="spec-secret",
        ml_bundle_signature_secret="ml-secret",
        ml_observation_signing_secret="observation-secret",
        broker_capability_provider=lambda: _paper_capability(),
    )

    async def healthy(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "sourceRevision": "git:1234567",
            "supportedContracts": ["TARGET_POSITION"],
            "executionEnvironment": "container",
        }

    async def _paper_capability():
        return "ibkr-paper", {"environment": "PAPER"}

    monkeypatch.setattr(service, "_require_compatible_ml_inference_runtime", healthy)
    envelope = await service.seal_ml_paper_report(41, research_run_id="mlrun_1")
    verified = verify_ml_paper_report(
        envelope.model_dump(by_alias=True, mode="json"),
        key_id="local-spec-runtime-observation",
        secret="observation-secret",
    )

    assert verified.gate_passed is True
    assert verified.metrics.orders_submitted == 2
    assert verified.metrics.maximum_abs_position == 1
    assert verified.rollback_verified is True
