"""Filesystem-backed registry for trained news sentiment models."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, TYPE_CHECKING

from .evaluator import EvaluationReport

if TYPE_CHECKING:  # pragma: no cover - only used for typing
    from .trainer import SentimentTrainingResult


@dataclass(frozen=True)
class RegisteredModel:
    """Metadata describing a registered news sentiment model."""

    version: str
    path: Path
    metrics: EvaluationReport
    metadata: Mapping[str, object]


class SentimentModelRegistry:
    """Persist trained sentiment model artefacts to the filesystem."""

    def __init__(self, base_path: Path) -> None:
        self._base_path = Path(base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)

    def register(
        self,
        version: str,
        result: "SentimentTrainingResult",
        *,
        additional_metadata: Mapping[str, object],
    ) -> RegisteredModel:
        artefact_dir = self._base_path / version
        artefact_dir.mkdir(parents=True, exist_ok=True)

        self._write_json(artefact_dir / "model.json", result.model.state_dict())
        self._write_json(artefact_dir / "tokenizer.json", result.tokenizer.state_dict().__dict__)
        self._write_json(artefact_dir / "metrics.json", result.metrics.as_dict())
        self._write_json(artefact_dir / "metadata.json", dict(additional_metadata))

        return RegisteredModel(version=version, path=artefact_dir, metrics=result.metrics, metadata=dict(additional_metadata))

    @staticmethod
    def _write_json(path: Path, payload: Mapping[str, object] | Mapping[str, float]) -> None:
        with path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)


__all__ = ["RegisteredModel", "SentimentModelRegistry"]
