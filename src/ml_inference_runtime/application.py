"""Minimal, fail-closed ML inference sidecar for local Spec Runtime.

This service deliberately owns no Broker, Order, Risk, Exit Engine, Redis, or
database credentials.  It validates a signed portable package on every request
and executes the CPU tabular Candidate Filter and direct Signal Score contracts.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Literal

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
    score_logistic_model_scalar,
)
from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyPackageError,
    verify_ml_strategy_runtime_spec,
)

_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _running_in_container() -> bool:
    """Reject accidental host-process startup instead of merely labelling it a container."""

    return Path("/.dockerenv").is_file()


class MlInferenceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    package_hash: str = Field(alias="packageHash", min_length=64, max_length=71)
    runtime_spec: dict[str, Any] = Field(alias="runtimeSpec")
    execution_mode: Literal["SHADOW"] = Field(alias="executionMode")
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
    decision_contract: Literal["CANDIDATE_FILTER", "SIGNAL_SCORE"] = Field(
        alias="decisionContract"
    )
    execution_mode: Literal["SHADOW"] = Field(alias="executionMode")
    score: float
    decision: Literal["ACCEPT", "VETO", "BUY", "SELL", "NO_SCORE"]
    features: dict[str, float]
    latency_ms: float = Field(alias="latencyMs")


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
            "imageDigest": settings["image_digest"] or None,
            "sourceRevision": settings["source_revision"] or None,
            "supportedContracts": ["CANDIDATE_FILTER", "SIGNAL_SCORE"],
            "executionEnvironment": "container" if container_runtime else "host-forbidden",
        }

    @app.post("/v1/decisions/evaluate", response_model=MlInferenceDecision)
    async def evaluate(payload: MlInferenceRequest) -> MlInferenceDecision:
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
            }:
                raise MlStrategyPackageError("ml_inference_decision_contract_not_supported")
            if runtime_spec.runtime_manifest.image_digest != settings["image_digest"]:
                raise MlStrategyPackageError("ml_inference_runtime_image_digest_mismatch")
            if runtime_spec.runtime_manifest.source_revision != settings["source_revision"]:
                raise MlStrategyPackageError("ml_inference_runtime_source_revision_mismatch")

            graph = runtime_spec.feature_graph.payload or {}
            members = graph.get("members")
            if not isinstance(members, list):
                raise MlStrategyPackageError("ml_feature_graph_members_missing")
            rows = stream_registered_ml_features(
                payload.bars,
                members=[str(item) for item in members],
                timeframe=payload.timeframe,
            )
            latest = rows[-1]
            if any(latest.get(str(name)) is None for name in members):
                raise MlFeatureStreamingError("ml_feature_warmup_incomplete")
            features = {str(name): float(latest[str(name)]) for name in members}
            model_payload = runtime_spec.model_bundle.payload or {}
            model = model_payload.get("model")
            if not isinstance(model, dict):
                raise MlModelRuntimeError("local_model_payload_missing")
            score = score_logistic_model_scalar(
                model,
                [features[str(name)] for name in members],
                feature_names=[str(name) for name in members],
            )
            decision = (
                map_candidate_filter_decision(
                    runtime_spec.decision_policy.payload or {}, score
                )
                if runtime_spec.decision_contract == "CANDIDATE_FILTER"
                else map_signal_score_decision(
                    runtime_spec.decision_policy.payload or {}, score
                )
            )
        except (MlStrategyPackageError, MlFeatureStreamingError, MlModelRuntimeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc
        return MlInferenceDecision(
            packageHash=payload.package_hash.removeprefix("sha256:"),
            modelStrategyId=runtime_spec.model_strategy_id,
            decisionContract=runtime_spec.decision_contract,
            executionMode="SHADOW",
            score=score,
            decision=decision,
            features=features,
            latencyMs=round((time.perf_counter() - started) * 1000.0, 3),
        )

    return app


app = create_app()
