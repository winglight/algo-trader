from __future__ import annotations

import hashlib
import json

from fastapi.testclient import TestClient

from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyReleaseManifest,
    MlStrategyRuntimeSpec,
    compute_ml_strategy_package_hash,
    sign_ml_release_manifest,
)
import src.ml_inference_runtime.application as ml_runtime_module
from src.ml_inference_runtime.application import create_app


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


def _signed_runtime(
    decision_contract: str = "CANDIDATE_FILTER",
) -> tuple[dict, str]:
    policy = (
        {
            "schemaVersion": "ml-decision-policy.v1",
            "decisionContract": "CANDIDATE_FILTER",
            "mapping": {
                "acceptWhen": {"gte": 0.6},
                "vetoWhen": {"lt": 0.4},
                "uncertainAction": "VETO",
            },
        }
        if decision_contract == "CANDIDATE_FILTER"
        else {
            "schemaVersion": "ml-decision-policy.v1",
            "decisionContract": "SIGNAL_SCORE",
            "mapping": {
                "longWhen": {"gte": 0.6},
                "shortWhen": {"lte": 0.4},
                "otherwise": "NO_SCORE",
                "missingInputAction": "NO_SCORE",
                "modelLoadFailureAction": "NO_SCORE",
            },
        }
    )
    unsigned = {
        "schemaVersion": "ml-strategy-runtime.v1",
        "modelStrategyId": "mls_local_1",
        "researchRunId": "mlrun_local_1",
        "decisionContract": decision_contract,
        "researchTrack": "SUPERVISED_TABULAR",
        **(
            {
                "upstreamStrategySpecRef": {
                    "strategyId": "rule_1",
                    "version": 1,
                    "specHash": "a" * 64,
                }
            }
            if decision_contract == "CANDIDATE_FILTER"
            else {}
        ),
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-feature-set-manifest.v1",
            {"schemaVersion": "ml-feature-set-manifest.v1", "members": ["session_progress"]},
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1",
            "ml-decision-policy.v1",
            policy,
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
            "supportedContracts": ["CANDIDATE_FILTER", "SIGNAL_SCORE"],
            "sourceRevision": "git:runtime-test",
        },
        "observationThresholds": {
            "minimumSessions": 1,
            "minimumDecisions": 1,
            "maximumMissingRate": 0.01,
            "maximumErrorRate": 0.01,
            "maximumP95LatencyMs": 8.0,
            "requireZeroOrders": True,
        },
    }
    parsed = MlStrategyRuntimeSpec.model_validate(unsigned)
    package_hash = compute_ml_strategy_package_hash(parsed)
    release = MlStrategyReleaseManifest(
        modelStrategyId=parsed.model_strategy_id,
        researchRunId=parsed.research_run_id,
        decisionContract=parsed.decision_contract,
        researchTrack=parsed.research_track,
        strategyPackageHash=package_hash,
        releasedBy="admin-1",
        releasedAt="2026-09-04T12:00:00Z",
    )
    payload = parsed.model_dump(by_alias=True, mode="json")
    payload["releaseManifest"] = release.model_dump(by_alias=True, mode="json")
    payload["signature"] = sign_ml_release_manifest(
        release, key_id="ml-research-local", secret="runtime-secret"
    ).model_dump(by_alias=True, mode="json")
    return payload, package_hash


def _request(runtime: dict, package_hash: str) -> dict:
    return {
        "packageHash": package_hash,
        "runtimeSpec": runtime,
        "executionMode": "SHADOW",
        "timeframe": "5m",
        "bars": [
            {
                "timestamp": "2026-09-04T12:00:00Z",
                "open": 100,
                "high": 102,
                "low": 99,
                "close": 101,
                "volume": 1000,
            }
        ],
    }


def test_runtime_health_and_candidate_filter_decision(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_runtime()
    client = TestClient(create_app())

    health = client.get("/healthz")
    response = client.post("/v1/decisions/evaluate", json=_request(runtime, package_hash))

    assert health.json()["status"] == "ready"
    assert response.status_code == 200
    assert response.json()["decisionContract"] == "CANDIDATE_FILTER"
    assert response.json()["executionMode"] == "SHADOW"


def test_runtime_maps_signal_score_to_standard_signal_action(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_runtime("SIGNAL_SCORE")
    client = TestClient(create_app())

    health = client.get("/healthz")
    response = client.post(
        "/v1/decisions/evaluate", json=_request(runtime, package_hash)
    )

    assert health.json()["supportedContracts"] == [
        "CANDIDATE_FILTER",
        "SIGNAL_SCORE",
    ]
    assert response.status_code == 200
    assert response.json()["decisionContract"] == "SIGNAL_SCORE"
    assert response.json()["decision"] == "BUY"


def test_runtime_rejects_image_identity_mismatch(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "c" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_runtime()

    response = TestClient(create_app()).post(
        "/v1/decisions/evaluate", json=_request(runtime, package_hash)
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "ml_inference_runtime_image_digest_mismatch"


def test_runtime_rejects_host_process_execution(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: False)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_runtime()
    client = TestClient(create_app())

    health = client.get("/healthz")
    response = client.post("/v1/decisions/evaluate", json=_request(runtime, package_hash))

    assert health.json()["status"] == "unconfigured"
    assert health.json()["executionEnvironment"] == "host-forbidden"
    assert response.status_code == 503
    assert response.json()["detail"] == "ml_inference_host_execution_forbidden"
