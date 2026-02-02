"""Inference utilities for predictive models backed by AI Model Ops artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence, Protocol

__all__ = [
    "PredictiveInferenceClient",
    "PredictiveInferenceEngine",
    "PredictiveInferenceResult",
]


class _ModelOpsClient(Protocol):
    async def get_overview(self) -> Any:
        ...

    async def list_model_versions(self, model_name: str) -> Any:
        ...


@dataclass(frozen=True)
class PredictiveInferenceResult:
    """Container describing the inference output for a predictive model."""

    model_version: str
    probabilities: Sequence[float]
    posterior_mean: float
    posterior_std: float
    policy_score: float
    summary: Mapping[str, float]
    metadata: Mapping[str, Any]


class PredictiveInferenceEngine(Protocol):
    """Protocol for predictive inference engines."""

    async def infer(
        self,
        *,
        model_version: str,
        artifact_path: str,
        records: Sequence[Mapping[str, object]],
    ) -> PredictiveInferenceResult:
        ...


class PredictiveInferenceClient:
    """Resolve active model artifacts and delegate to the inference engine."""

    def __init__(
        self,
        model_ops_client: _ModelOpsClient,
        engine: PredictiveInferenceEngine,
    ) -> None:
        self._client = model_ops_client
        self._engine = engine

    async def infer(
        self,
        *,
        model_version: str | None,
        records: Sequence[Mapping[str, object]],
        symbol: str | None = None,
        timeframe: str | None = None,
    ) -> Mapping[str, object]:
        overview = await self._client.get_overview()
        resolved_version = model_version
        if not resolved_version and getattr(overview, "active_model", None) is not None:
            resolved_version = getattr(overview.active_model, "version", None)
        model_name = getattr(overview, "model_name", None) or "trend_probability"
        if not resolved_version:
            raise LookupError("No active predictive model is configured")

        versions = await self._client.list_model_versions(model_name)
        artifact_path = None
        metadata = None
        for entry in getattr(versions, "versions", []) or []:
            if getattr(entry, "version", None) != resolved_version:
                continue
            metadata = getattr(entry, "metadata", None) or {}
            for key in ("artifact_path", "artifact_uri", "artifact", "source"):
                candidate = metadata.get(key) if isinstance(metadata, Mapping) else None
                if isinstance(candidate, str) and candidate.strip():
                    artifact_path = candidate.strip()
                    break
            break

        if not artifact_path:
            raise FileNotFoundError("Predictive model artifact path is missing")

        result = await self._engine.infer(
            model_version=str(resolved_version),
            artifact_path=artifact_path,
            records=records,
        )
        return {
            "model_version": result.model_version,
            "probabilities": result.probabilities,
            "posterior_mean": result.posterior_mean,
            "posterior_std": result.posterior_std,
            "policy_score": result.policy_score,
            "summary": result.summary,
            "metadata": metadata or result.metadata,
            "symbol": symbol,
            "timeframe": timeframe,
        }
