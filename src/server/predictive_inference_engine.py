"""Inference engine implementation using local AI models."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

try:  # pragma: no cover - optional torch dependency
    import torch
except Exception:  # pragma: no cover - executed when torch is unavailable
    torch = None  # type: ignore[assignment]

import numpy as np

from ati_shared_sdk.common.predictive_models.bnn import BNNModel, summarise_predictions
from ati_shared_sdk.common.predictive_models.config import BNNConfig, RLConfig
from ati_shared_sdk.common.predictive_models.rl import RLAgent
from src.server.predictive_inference import PredictiveInferenceResult

__all__ = ["LocalPredictiveInferenceEngine"]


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


class LocalPredictiveInferenceEngine:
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
