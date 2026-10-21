from __future__ import annotations

import base64
import hashlib
import json
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np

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


def _signed_target_position_runtime(*, paper: bool = False) -> tuple[dict, str]:
    policy = {
        "schemaVersion": "ml-decision-policy.v1",
        "decisionContract": "TARGET_POSITION",
        "mapping": {
            "allowedPositions": [-1, 0, 1],
            "invalidAction": "FLAT",
            "missingInputAction": "FLAT",
            "modelLoadFailureAction": "FLAT",
            "orderAuthority": "NONE",
        },
    }
    unsigned = {
        "schemaVersion": "ml-strategy-runtime.v1",
        "packageStage": "PAPER_CANDIDATE" if paper else "RELEASED",
        "modelStrategyId": "mls_rl_1",
        "researchRunId": "mlrun_rl_1",
        "decisionContract": "TARGET_POSITION",
        "researchTrack": "OFFLINE_RL",
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-feature-set-manifest.v1",
            {
                "schemaVersion": "ml-feature-set-manifest.v1",
                "members": ["session_progress"],
            },
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1", "ml-decision-policy.v1", policy
        ),
        "modelBundle": _artifact(
            "ModelBundle.v1",
            "ml-model-bundle.v1",
            {
                "schemaVersion": "ml-model-bundle.v1",
                "model": {
                    "schemaVersion": "ati-discrete-target-position-policy.v1",
                    "algorithm": "LINEAR_DISCRETE_IQL_V1",
                    "featureNames": [
                        "session_progress@t-0",
                        "current_position@t-0",
                    ],
                    "observationLookbackBars": 1,
                    "actions": [-1, 0, 1],
                    "normalization": {"mean": [0.0, 0.0], "scale": [1.0, 1.0]},
                    "policy": {
                        "weights": [[0.0, 0.0], [0.0, 0.0], [0.0, 0.0]],
                        "bias": [0.0, 0.0, 2.0],
                    },
                },
            },
        ),
        "parityReport": _artifact(
            "PolicyParityReport.v1",
            "ml-policy-parity-report.v1",
            {"schemaVersion": "ml-policy-parity-report.v1", "gatePassed": True},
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
            "supportedContracts": ["TARGET_POSITION"],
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
    if paper:
        unsigned["paperThresholds"] = {
            "minimumSessions": 1,
            "minimumDecisions": 1,
            "minimumOrdersSubmitted": 1,
            "maximumAbsPosition": 1,
            "maximumOrderRejectRate": 0.1,
            "maximumRuntimeErrors": 0,
        }
        unsigned["shadowReportHash"] = "d" * 64
    parsed = MlStrategyRuntimeSpec.model_validate(unsigned)
    package_hash = compute_ml_strategy_package_hash(parsed)
    release = MlStrategyReleaseManifest(
        modelStrategyId=parsed.model_strategy_id,
        researchRunId=parsed.research_run_id,
        decisionContract=parsed.decision_contract,
        researchTrack=parsed.research_track,
        strategyPackageHash=package_hash,
        releasedBy="admin-1",
        releasedAt="2026-09-05T12:00:00Z",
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


def _signed_sequence_runtime() -> tuple[dict, str, bytes]:
    content = b"onnx-sequence-fixture"
    content_hash = hashlib.sha256(content).hexdigest()
    policy = {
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
    unsigned = {
        "schemaVersion": "ml-strategy-runtime.v1",
        "modelStrategyId": "mls_sequence_1",
        "researchRunId": "mlrun_sequence_1",
        "decisionContract": "SIGNAL_SCORE",
        "researchTrack": "SUPERVISED_SEQUENCE",
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-sequence-feature-manifest.v1",
            {
                "schemaVersion": "ml-sequence-feature-manifest.v1",
                "members": ["session_progress"],
                "sequenceLength": 2,
                "tensorLayout": "BATCH_TIME_FEATURE",
                "boundaryPolicy": "NO_CROSS_SESSION",
            },
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1", "ml-decision-policy.v1", policy
        ),
        "modelBundle": _artifact(
            "ModelBundle.v1",
            "ml-model-bundle.v1",
            {
                "schemaVersion": "ml-model-bundle.v1",
                "model": {
                    "format": "ONNX",
                    "contentHash": content_hash,
                    "contentBase64": base64.b64encode(content).decode("ascii"),
                    "pickleAllowed": False,
                    "inputContract": {
                        "featureNames": ["session_progress"],
                        "sequenceLength": 2,
                        "tensorLayout": "BATCH_TIME_FEATURE",
                        "normalization": {"mean": [0.0], "scale": [1.0]},
                    },
                    "outputContract": {
                        "name": "score",
                        "dtype": "float32",
                        "shape": ["batch"],
                    },
                },
            },
        ),
        "parityReport": _artifact(
            "InferenceParityReport.v1",
            "ml-sequence-inference-parity-report.v1",
            {
                "schemaVersion": "ml-sequence-inference-parity-report.v1",
                "gatePassed": True,
            },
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
            "supportedContracts": ["SIGNAL_SCORE"],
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
        releasedAt="2026-09-05T12:00:00Z",
    )
    payload = parsed.model_dump(by_alias=True, mode="json")
    payload["releaseManifest"] = release.model_dump(by_alias=True, mode="json")
    payload["signature"] = sign_ml_release_manifest(
        release, key_id="ml-research-local", secret="runtime-secret"
    ).model_dump(by_alias=True, mode="json")
    return payload, package_hash, content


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
        "TARGET_POSITION",
    ]
    assert response.status_code == 200
    assert response.json()["decisionContract"] == "SIGNAL_SCORE"
    assert response.json()["decision"] == "BUY"


def test_runtime_evaluates_discrete_target_position_without_order_authority(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_target_position_runtime()
    request = _request(runtime, package_hash)
    request["context"] = {"positionHistory": [0]}
    client = TestClient(create_app())

    health = client.get("/healthz")
    response = client.post("/v1/decisions/evaluate", json=request)

    assert "TARGET_POSITION" in health.json()["supportedContracts"]
    assert response.status_code == 200, response.text
    assert response.json()["decisionContract"] == "TARGET_POSITION"
    assert response.json()["decision"] == "LONG"
    assert response.json()["targetPosition"] == 1
    assert response.json()["score"] > 0.7
    assert len(response.json()["actionProbabilities"]) == 3


def test_runtime_accepts_paper_only_for_signed_paper_candidate(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_target_position_runtime(paper=True)
    request = _request(runtime, package_hash)
    request["executionMode"] = "PAPER"
    request["context"] = {"positionHistory": [0]}
    client = TestClient(create_app())

    response = client.post("/v1/decisions/evaluate", json=request)

    assert response.status_code == 200, response.text
    assert response.json()["executionMode"] == "PAPER"
    assert response.json()["targetPosition"] == 1


def test_target_position_requires_explicit_position_history(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash = _signed_target_position_runtime()
    client = TestClient(create_app())

    response = client.post(
        "/v1/decisions/evaluate", json=_request(runtime, package_hash)
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "local_target_position_observation_context_invalid"
    )


def test_runtime_executes_sequence_onnx_in_container(monkeypatch) -> None:
    monkeypatch.setattr(ml_runtime_module, "_running_in_container", lambda: True)
    monkeypatch.setenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", "runtime-secret")
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "sha256:" + "b" * 64)
    monkeypatch.setenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "git:runtime-test")
    runtime, package_hash, expected_content = _signed_sequence_runtime()

    class FakeSession:
        def __init__(self, content: bytes, *, providers: list[str]) -> None:
            assert content == expected_content
            assert providers == ["CPUExecutionProvider"]

        def run(self, outputs: list[str], inputs: dict[str, np.ndarray]) -> np.ndarray:
            assert outputs == ["score"]
            assert inputs["sequence"].shape == (1, 2, 1)
            return [np.asarray([[2.0]], dtype=np.float32)]

    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(InferenceSession=FakeSession, get_available_providers=lambda: ["CPUExecutionProvider"]),
    )
    request = _request(runtime, package_hash)
    request["bars"] = [
        {
            "timestamp": f"2026-09-04T12:{minute:02d}:00Z",
            "open": 100 + minute,
            "high": 101 + minute,
            "low": 99 + minute,
            "close": 100.5 + minute,
            "volume": 1000,
        }
        for minute in (0, 5, 10)
    ]

    response = TestClient(create_app()).post(
        "/v1/decisions/evaluate", json=request
    )

    assert response.status_code == 200
    assert response.json()["modelStrategyId"] == "mls_sequence_1"
    assert response.json()["decision"] == "BUY"
    assert response.json()["score"] > 0.8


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


def _standard_signed_runtime(role="SIGNAL_SCORE"):
    from ati_shared_sdk.common.ml_signal import OutputContract, ConfidencePolicy
    runtime, _ = _signed_runtime(role)
    contract=OutputContract.model_validate({'decisionContract':role,'labelSpecRef':'a'*64,'horizonBars':3,'rawOutputKind':'BINARY_PROBABILITY','rawOutputUnit':'PROBABILITY','probabilitySource':'NATIVE','positiveClass':'UP' if role=='SIGNAL_SCORE' else 'ACCEPT','mutuallyExclusiveExhaustive':True,'classes':[{'label':'UP' if role=='SIGNAL_SCORE' else 'ACCEPT','event':'positive future outcome','action':'BUY' if role=='SIGNAL_SCORE' else 'CANDIDATE'},{'label':'NOT_UP' if role=='SIGNAL_SCORE' else 'REJECT','event':'complement','action':'HOLD'}]})
    policy={'schemaVersion':'ml-decision-policy.v2','decisionContract':role,'outputContract':contract.model_dump(by_alias=True,mode='json'),'outputContractRef':contract.ref,'confidencePolicy':ConfidencePolicy(confidenceThreshold=.55).model_dump(by_alias=True,mode='json'),'missingInputAction':'BLOCK_NEW_ENTRY'}
    runtime['decisionPolicy']=_artifact('DecisionPolicy.v1','ml-decision-policy.v2',policy)
    runtime['runtimeManifest']['contractVersion']='ml-decision.v2'
    runtime.pop('releaseManifest');runtime.pop('signature')
    parsed=MlStrategyRuntimeSpec.model_validate(runtime); digest=compute_ml_strategy_package_hash(parsed)
    release=MlStrategyReleaseManifest(modelStrategyId=parsed.model_strategy_id,researchRunId=parsed.research_run_id,decisionContract=role,researchTrack=parsed.research_track,strategyPackageHash=digest,releasedBy='admin-1',releasedAt='2026-09-04T12:00:00Z')
    runtime['releaseManifest']=release.model_dump(by_alias=True,mode='json');runtime['signature']=sign_ml_release_manifest(release,key_id='ml-research-local',secret='runtime-secret').model_dump(by_alias=True,mode='json')
    return runtime,digest


def test_standard_runtime_preserves_hold_and_error_states(monkeypatch):
    from datetime import datetime,timezone
    from ati_shared_sdk.common.ml_feature_streaming import MlFeatureStreamingError
    monkeypatch.setattr(ml_runtime_module,'_running_in_container',lambda:True)
    monkeypatch.setattr(ml_runtime_module,'_utc_now',lambda:datetime(2026,9,4,12,0,1,tzinfo=timezone.utc))
    monkeypatch.setenv('STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET','runtime-secret')
    monkeypatch.setenv('ML_INFERENCE_RUNTIME_IMAGE_DIGEST','sha256:'+'b'*64)
    monkeypatch.setenv('ML_INFERENCE_RUNTIME_SOURCE_REVISION','git:runtime-test')
    runtime,digest=_standard_signed_runtime()
    payload=_request(runtime,digest);payload['bars'][0]['symbol']='MNQ'
    client=TestClient(create_app())
    monkeypatch.setattr(ml_runtime_module,'score_logistic_model_scalar',lambda *args,**kwargs:.15)
    result=client.post('/v1/decisions/evaluate',json=payload)
    assert result.status_code==200,result.text
    assert result.json()['signalReceipt']['signal']=={'action':'HOLD','confidence':.85}
    assert 'score' not in result.json() and 'decision' not in result.json()
    def warmup(*args,**kwargs): raise MlFeatureStreamingError('ml_feature_warmup_incomplete')
    monkeypatch.setattr(ml_runtime_module,'stream_registered_ml_features',warmup)
    result=client.post('/v1/decisions/evaluate',json=payload)
    assert result.json()['signalReceipt']['status']=='NOT_READY'
    assert result.json()['signalReceipt']['signal'] is None
    monkeypatch.setattr(ml_runtime_module,'_utc_now',lambda:datetime(2026,9,4,12,5,tzinfo=timezone.utc))
    assert client.post('/v1/decisions/evaluate',json=payload).status_code==422
