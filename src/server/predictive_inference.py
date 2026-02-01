"""Inference utilities for predictive models backed by AI Model Ops artifacts."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence, Protocol

try:  # pragma: no cover - optional torch dependency
    import torch
except Exception:  # pragma: no cover - executed when torch is unavailable
    torch = None  # type: ignore[assignment]

import numpy as np

from src.ai.trend_probability.models.bnn import BNNModel, summarise_predictions
from src.ai.trend_probability.models.config import BNNConfig, RLConfig
from src.ai.trend_probability.models.rl import RLAgent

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


@dataclass
class _PredictiveArtifacts:
    model_version: str
    manifest_path: Path
    bnn_model: BNNModel
    rl_agent: RLAgent

    def infer(self, records: Sequence[Mapping[str, object]]) -> PredictiveInferenceResult:
        probabilities = self.bnn_model.predict(records)
        summary = summarise_predictions(probabilities)
        posterior_mean = float(summary.get("mean", 0.0))
        variance = float(summary.get("variance", 0.0))
        posterior_std = math.sqrt(max(variance, 0.0))
        policy_score = _score_policy(self.rl_agent, probabilities)
        metadata = {"manifest_path": str(self.manifest_path)}
        return PredictiveInferenceResult(
            model_version=self.model_version,
            probabilities=probabilities,
            posterior_mean=posterior_mean,
            posterior_std=posterior_std if posterior_std > 0 else 1.0,
            policy_score=policy_score,
            summary=summary,
            metadata=metadata,
        )


class PredictiveInferenceEngine:
    """Caches predictive model artifacts and executes inference."""

    def __init__(self) -> None:
        self._cache: dict[str, _PredictiveArtifacts] = {}
        self._lock = asyncio.Lock()

    async def infer(
        self,
        *,
        model_version: str,
        artifact_path: str,
        records: Sequence[Mapping[str, object]],
    ) -> PredictiveInferenceResult:
        if not records:
            return PredictiveInferenceResult(
                model_version=model_version,
                probabilities=tuple(),
                posterior_mean=0.0,
                posterior_std=1.0,
                policy_score=0.0,
                summary={"mean": 0.0, "variance": 0.0},
                metadata={"artifact_path": artifact_path},
            )

        artifacts = await self._get_artifacts(model_version, artifact_path)
        return artifacts.infer(records)

    async def _get_artifacts(
        self,
        model_version: str,
        artifact_path: str,
    ) -> _PredictiveArtifacts:
        async with self._lock:
            cached = self._cache.get(model_version)
            if cached is not None and str(cached.manifest_path) == artifact_path:
                return cached
            manifest_path = _resolve_manifest_path(artifact_path)
            bnn_model, rl_agent = _load_artifacts(manifest_path)
            artifacts = _PredictiveArtifacts(
                model_version=model_version,
                manifest_path=manifest_path,
                bnn_model=bnn_model,
                rl_agent=rl_agent,
            )
            self._cache[model_version] = artifacts
            return artifacts


def _resolve_manifest_path(artifact_path: str) -> Path:
    path = Path(artifact_path)
    if path.is_dir():
        return path / "artifact_manifest.json"
    if path.suffix.lower() != ".json":
        return path / "artifact_manifest.json"
    return path


def _load_artifacts(manifest_path: Path) -> tuple[BNNModel, RLAgent]:
    if torch is None:  # pragma: no cover - optional dependency
        raise RuntimeError("Torch is required for predictive inference.")
    if not manifest_path.exists():
        raise FileNotFoundError(f"Predictive model manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bnn_path = Path(manifest["bnn_weights"])
    rl_path = Path(manifest["rl_weights"])

    bnn_payload = torch.load(bnn_path, map_location="cpu")
    rl_payload = torch.load(rl_path, map_location="cpu")

    bnn_config = BNNConfig(**dict(bnn_payload.get("config") or {}))
    bnn_model = BNNModel(bnn_config)
    bnn_model._model.load_state_dict(bnn_payload["state_dict"])  # type: ignore[attr-defined]
    _restore_preprocessor(bnn_model, bnn_payload)

    rl_config = RLConfig(**dict(rl_payload.get("config") or {}))
    rl_agent = RLAgent(rl_config)
    rl_agent._model.load_state_dict(rl_payload["state_dict"])  # type: ignore[attr-defined]

    return bnn_model, rl_agent


def _restore_preprocessor(model: BNNModel, payload: Mapping[str, Any]) -> None:
    feature_mean = payload.get("feature_mean")
    feature_std = payload.get("feature_std")
    if feature_mean is not None:
        model._feature_mean = np.asarray(feature_mean, dtype=np.float32)  # type: ignore[attr-defined]
    if feature_std is not None:
        model._feature_std = np.asarray(feature_std, dtype=np.float32)  # type: ignore[attr-defined]


def _score_policy(agent: RLAgent, probabilities: Sequence[float]) -> float:
    if torch is None:  # pragma: no cover - optional dependency
        return 0.0
    if not probabilities:
        return 0.0
    agent._model.eval()  # type: ignore[attr-defined]
    with torch.no_grad():
        tensor = torch.tensor([[float(value)] for value in probabilities], dtype=torch.float32)
        outputs = agent._model(tensor).squeeze(-1)  # type: ignore[attr-defined]
        if outputs.numel() == 0:
            return 0.0
        return float(outputs.mean().cpu().item())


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
