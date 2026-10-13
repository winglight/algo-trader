"""Minimal, fail-closed ML inference sidecar for local Spec Runtime.

This service deliberately owns no Broker, Order, Risk, Exit Engine, Redis, or
database credentials.  It validates a signed portable package on every request
and executes Candidate Filter, direct Signal Score, and discrete Target Position
contracts.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import numpy as np
from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.ml_feature_streaming import (
    MlFeatureStreamingError,
    stream_registered_ml_features,
)
from ati_shared_sdk.common.ml_model_runtime import (
    MlModelRuntimeError,
    map_candidate_filter_decision,
    map_signal_score_decision,
    map_target_position_decision,
    score_discrete_target_position_policy,
    score_logistic_model_scalar,
)
from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyPackageError,
    verify_ml_strategy_runtime_spec,
)
from ati_shared_sdk.common.ml_signal import (
    CandidateBinding, MlSignalReceipt, build_signal_receipt, validate_signal_policy,
)

_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _running_in_container() -> bool:
    """Reject accidental host-process startup instead of merely labelling it a container."""

    return Path("/.dockerenv").is_file()


class MlInferenceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_hash: str = Field(alias="packageHash", min_length=64, max_length=71)
    runtime_spec: dict[str, Any] = Field(alias="runtimeSpec")
    execution_mode: Literal["SHADOW", "PAPER"] = Field(alias="executionMode")
    timeframe: str = Field(min_length=2, max_length=16)
    bars: list[dict[str, Any]] = Field(min_length=1, max_length=1000)
    context: dict[str, Any] = Field(default_factory=dict)


class MlInferenceDecision(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["ml-decision.v1"] = Field(
        default="ml-decision.v1", alias="schemaVersion"
    )
    package_hash: str = Field(alias="packageHash")
    model_strategy_id: str = Field(alias="modelStrategyId")
    decision_contract: Literal[
        "CANDIDATE_FILTER", "SIGNAL_SCORE", "TARGET_POSITION"
    ] = Field(alias="decisionContract")
    execution_mode: Literal["SHADOW", "PAPER"] = Field(alias="executionMode")
    score: float
    decision: Literal[
        "ACCEPT", "VETO", "BUY", "SELL", "NO_SCORE", "SHORT", "FLAT", "LONG"
    ]
    target_position: Literal[-1, 0, 1] | None = Field(
        default=None, alias="targetPosition"
    )
    action_probabilities: list[float] | None = Field(
        default=None, alias="actionProbabilities"
    )
    features: dict[str, float]
    latency_ms: float = Field(alias="latencyMs")


class StandardMlInferenceDecision(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    schema_version: Literal["ml-decision.v2"] = Field(default="ml-decision.v2", alias="schemaVersion")
    package_hash: str = Field(alias="packageHash")
    model_strategy_id: str = Field(alias="modelStrategyId")
    decision_contract: Literal["CANDIDATE_FILTER", "SIGNAL_SCORE"] = Field(alias="decisionContract")
    execution_mode: Literal["SHADOW"] = Field(alias="executionMode")
    signal_receipt: MlSignalReceipt = Field(alias="signalReceipt")
    features: dict[str, float]
    latency_ms: float = Field(alias="latencyMs")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _standard_identity(payload: MlInferenceRequest) -> tuple[dict[str, Any], CandidateBinding | None]:
    latest = payload.bars[-1]
    clock = datetime.fromisoformat(str(latest.get("end") or latest.get("timestamp") or "").replace("Z", "+00:00"))
    matched = re.fullmatch(r"([1-9][0-9]*)([mhd])", payload.timeframe)
    if clock.tzinfo is None or matched is None or not str(latest.get("symbol") or "").strip():
        raise ValueError("ml_signal_bar_identity_invalid")
    duration = timedelta(seconds=int(matched[1]) * {"m": 60, "h": 3600, "d": 86400}[matched[2]])
    candidate = CandidateBinding.model_validate(payload.context["candidate"]) if "candidate" in payload.context else None
    now = _utc_now()
    if not clock <= now < clock + duration:
        raise ValueError("ml_signal_bar_unavailable_or_expired")
    identity = {"bundleRef": payload.package_hash.removeprefix("sha256:"),
                "symbol": str(latest["symbol"]), "timeframe": payload.timeframe,
                "decisionTime": clock, "informationCutoff": clock,
                "availableAt": now, "validUntil": clock + duration}
    identity["inferenceId"] = hashlib.sha256(json.dumps(
        {"bundle": identity["bundleRef"], "symbol": identity["symbol"], "timeframe": payload.timeframe,
         "clock": clock.isoformat(), "candidate": candidate.model_dump(mode="json") if candidate else None},
        sort_keys=True).encode()).hexdigest()
    return identity, candidate


def _settings() -> dict[str, str]:
    return {
        "key_id": os.getenv(
            "STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_KEY_ID", "ml-research-local"
        ).strip(),
        "secret": os.getenv("STRATEGY_SPEC_ML_BUNDLE_SIGNATURE_SECRET", ""),
        "image_digest": os.getenv("ML_INFERENCE_RUNTIME_IMAGE_DIGEST", "")
        .strip()
        .lower(),
        "source_revision": os.getenv("ML_INFERENCE_RUNTIME_SOURCE_REVISION", "").strip(),
    }


def create_app() -> FastAPI:
    app = FastAPI(
        title="ATI ML Inference Runtime",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        settings = _settings()
        container_runtime = _running_in_container()
        ready = bool(
            container_runtime
            and
            settings["secret"]
            and settings["source_revision"]
            and _IMAGE_DIGEST_RE.fullmatch(settings["image_digest"])
        )
        return {
            "status": "ready" if ready else "unconfigured",
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "supportedContractVersions": ["ml-decision.v1", "ml-decision.v2"],
            "imageDigest": settings["image_digest"] or None,
            "sourceRevision": settings["source_revision"] or None,
            "supportedContracts": [
                "CANDIDATE_FILTER",
                "SIGNAL_SCORE",
                "TARGET_POSITION",
            ],
            "executionEnvironment": "container" if container_runtime else "host-forbidden",
        }

    @app.post("/v1/decisions/evaluate", response_model=MlInferenceDecision | StandardMlInferenceDecision)
    async def evaluate(payload: MlInferenceRequest) -> MlInferenceDecision | StandardMlInferenceDecision:
        started = time.perf_counter()
        settings = _settings()
        if not _running_in_container():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ml_inference_host_execution_forbidden",
            )
        if not settings["secret"]:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ml_package_trust_secret_not_configured",
            )
        standard_contract = None
        standard_identity = None
        candidate = None
        features = {}
        try:
            runtime_spec = verify_ml_strategy_runtime_spec(
                payload.runtime_spec,
                key_id=settings["key_id"],
                secret=settings["secret"],
                require_signature=True,
            )
            release = runtime_spec.release_manifest
            if release is None or release.strategy_package_hash != payload.package_hash.removeprefix("sha256:"):
                raise MlStrategyPackageError("ml_inference_package_hash_mismatch")
            if runtime_spec.decision_contract not in {
                "CANDIDATE_FILTER",
                "SIGNAL_SCORE",
                "TARGET_POSITION",
            }:
                raise MlStrategyPackageError("ml_inference_decision_contract_not_supported")
            if runtime_spec.runtime_manifest.image_digest != settings["image_digest"]:
                raise MlStrategyPackageError("ml_inference_runtime_image_digest_mismatch")
            if runtime_spec.runtime_manifest.source_revision != settings["source_revision"]:
                raise MlStrategyPackageError("ml_inference_runtime_source_revision_mismatch")
            expected_mode = (
                "PAPER" if runtime_spec.package_stage == "PAPER_CANDIDATE" else "SHADOW"
            )
            if payload.execution_mode != expected_mode:
                raise MlStrategyPackageError("ml_inference_execution_mode_mismatch")

            if runtime_spec.runtime_manifest.contract_version == "ml-decision.v2":
                standard_contract, _ = validate_signal_policy(runtime_spec.decision_policy.payload or {})
                standard_identity, candidate = _standard_identity(payload)

            graph = runtime_spec.feature_graph.payload or {}
            members = graph.get("members")
            if not isinstance(members, list):
                raise MlStrategyPackageError("ml_feature_graph_members_missing")
            rows = stream_registered_ml_features(
                payload.bars,
                members=[str(item) for item in members],
                timeframe=payload.timeframe,
            )
            model_payload = runtime_spec.model_bundle.payload or {}
            model = model_payload.get("model")
            if not isinstance(model, dict):
                raise MlModelRuntimeError("local_model_payload_missing")
            if runtime_spec.research_track == "SUPERVISED_TABULAR":
                latest = rows[-1]
                if any(latest.get(str(name)) is None for name in members):
                    raise MlFeatureStreamingError("ml_feature_warmup_incomplete")
                features = {str(name): float(latest[str(name)]) for name in members}
                score = score_logistic_model_scalar(
                    model,
                    [features[str(name)] for name in members],
                    feature_names=[str(name) for name in members],
                )
            elif runtime_spec.research_track == "SUPERVISED_SEQUENCE":
                if model.get("format") != "ONNX" or model.get("pickleAllowed") is not False:
                    raise MlModelRuntimeError("local_sequence_model_safe_format_required")
                input_contract = model.get("inputContract")
                if not isinstance(input_contract, dict):
                    raise MlModelRuntimeError("local_sequence_input_contract_missing")
                sequence_length = input_contract.get("sequenceLength")
                if (
                    not isinstance(sequence_length, int)
                    or isinstance(sequence_length, bool)
                    or sequence_length < 2
                    or input_contract.get("tensorLayout") != "BATCH_TIME_FEATURE"
                    or list(input_contract.get("featureNames") or []) != members
                    or len(rows) < sequence_length
                ):
                    raise MlModelRuntimeError("local_sequence_input_contract_invalid")
                window = rows[-sequence_length:]
                if any(
                    row.get(str(name)) is None for row in window for name in members
                ):
                    raise MlFeatureStreamingError("ml_sequence_feature_warmup_incomplete")
                values = np.asarray(
                    [[float(row[str(name)]) for name in members] for row in window],
                    dtype=np.float32,
                )
                normalization = input_contract.get("normalization") or {}
                mean = np.asarray(normalization.get("mean"), dtype=np.float32)
                scale = np.asarray(normalization.get("scale"), dtype=np.float32)
                if (
                    mean.shape != (len(members),)
                    or scale.shape != (len(members),)
                    or not np.isfinite(mean).all()
                    or not np.isfinite(scale).all()
                    or np.any(scale <= 0)
                ):
                    raise MlModelRuntimeError("local_sequence_normalization_invalid")
                try:
                    import onnxruntime
                except ImportError as exc:
                    raise MlModelRuntimeError(
                        "local_sequence_onnxruntime_dependency_missing"
                    ) from exc
                try:
                    content = base64.b64decode(
                        str(model.get("contentBase64") or ""), validate=True
                    )
                except (binascii.Error, ValueError) as exc:
                    raise MlModelRuntimeError("local_sequence_model_content_invalid") from exc
                if hashlib.sha256(content).hexdigest() != model.get("contentHash"):
                    raise MlModelRuntimeError("local_sequence_model_content_hash_mismatch")
                try:
                    session = onnxruntime.InferenceSession(
                        content, providers=["CPUExecutionProvider"]
                    )
                    output = session.run(
                        ["score"], {"sequence": ((values - mean) / scale)[None, :, :]}
                    )[0]
                except Exception as exc:
                    raise MlModelRuntimeError("local_sequence_onnx_inference_failed") from exc
                logit = float(np.asarray(output).reshape(-1)[0])
                if not math.isfinite(logit):
                    raise MlModelRuntimeError("local_sequence_score_non_finite")
                score = 1.0 / (1.0 + math.exp(-logit)) if logit >= 0 else math.exp(logit) / (1.0 + math.exp(logit))
                latest = window[-1]
                features = {str(name): float(latest[str(name)]) for name in members}
            elif runtime_spec.research_track == "OFFLINE_RL":
                lookback = model.get("observationLookbackBars")
                model_feature_names = model.get("featureNames")
                position_history = payload.context.get("positionHistory")
                if (
                    not isinstance(lookback, int)
                    or isinstance(lookback, bool)
                    or lookback < 1
                    or len(rows) < lookback
                    or not isinstance(position_history, list)
                    or len(position_history) != lookback
                    or any(
                        isinstance(item, bool) or item not in {-1, 0, 1}
                        for item in position_history
                    )
                ):
                    raise MlModelRuntimeError(
                        "local_target_position_observation_context_invalid"
                    )
                window = rows[-lookback:]
                if any(
                    row.get(str(name)) is None for row in window for name in members
                ):
                    raise MlFeatureStreamingError(
                        "ml_target_position_feature_warmup_incomplete"
                    )
                flattened: list[float] = []
                flattened_names: list[str] = []
                for window_index, (row, position) in enumerate(
                    zip(window, position_history, strict=True)
                ):
                    lag = lookback - window_index - 1
                    for name in members:
                        flattened.append(float(row[str(name)]))
                        flattened_names.append(f"{name}@t-{lag}")
                    flattened.append(float(position))
                    flattened_names.append(f"current_position@t-{lag}")
                if list(model_feature_names or []) != flattened_names:
                    raise MlModelRuntimeError(
                        "local_target_position_feature_contract_invalid"
                    )
                target_position, score, action_probabilities = (
                    score_discrete_target_position_policy(
                        model,
                        flattened,
                        feature_names=flattened_names,
                    )
                )
                target_position = map_target_position_decision(
                    runtime_spec.decision_policy.payload or {}, target_position
                )
                decision = {-1: "SHORT", 0: "FLAT", 1: "LONG"}[target_position]
                latest = window[-1]
                features = {str(name): float(latest[str(name)]) for name in members}
            else:
                raise MlModelRuntimeError("local_research_track_not_supported")
            if runtime_spec.decision_contract != "TARGET_POSITION":
                target_position = None
                action_probabilities = None
                decision = (
                    map_candidate_filter_decision(
                        runtime_spec.decision_policy.payload or {}, score
                    )
                    if runtime_spec.decision_contract == "CANDIDATE_FILTER"
                    else map_signal_score_decision(
                        runtime_spec.decision_policy.payload or {}, score
                    )
                ) if standard_contract is None else None
            if standard_contract is not None:
                raw = logit if (runtime_spec.research_track == "SUPERVISED_SEQUENCE" and standard_contract.raw_output_kind == "BINARY_LOGIT") else score
                if runtime_spec.research_track == "SUPERVISED_TABULAR" and standard_contract.raw_output_kind != "BINARY_PROBABILITY":
                    raise MlModelRuntimeError("ml_tabular_output_contract_mismatch")
                receipt = build_signal_receipt(standard_contract, raw, candidate=candidate, **standard_identity)
                return StandardMlInferenceDecision(packageHash=payload.package_hash.removeprefix("sha256:"),
                    modelStrategyId=runtime_spec.model_strategy_id, decisionContract=runtime_spec.decision_contract,
                    executionMode=payload.execution_mode, signalReceipt=receipt, features=features,
                    latencyMs=round((time.perf_counter() - started) * 1000, 3))
        except (MlStrategyPackageError, MlFeatureStreamingError, MlModelRuntimeError) as exc:
            if standard_contract is not None and standard_identity is not None and not isinstance(exc, MlStrategyPackageError):
                receipt = MlSignalReceipt(contractRef=standard_contract.ref, candidate=candidate,
                    status="NOT_READY" if isinstance(exc, MlFeatureStreamingError) and "warmup" in str(exc) else "ERROR",
                    reasonCode=str(exc), signal=None, **standard_identity)
                return StandardMlInferenceDecision(packageHash=payload.package_hash.removeprefix("sha256:"),
                    modelStrategyId=runtime_spec.model_strategy_id, decisionContract=runtime_spec.decision_contract,
                    executionMode=payload.execution_mode, signalReceipt=receipt, features=features,
                    latencyMs=round((time.perf_counter() - started) * 1000, 3))
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"ml_output_contract_mismatch:{exc}") from exc
        return MlInferenceDecision(
            packageHash=payload.package_hash.removeprefix("sha256:"),
            modelStrategyId=runtime_spec.model_strategy_id,
            decisionContract=runtime_spec.decision_contract,
            executionMode=payload.execution_mode,
            score=score,
            decision=decision,
            targetPosition=target_position,
            actionProbabilities=action_probabilities,
            features=features,
            latencyMs=round((time.perf_counter() - started) * 1000.0, 3),
        )

    return app


app = create_app()
