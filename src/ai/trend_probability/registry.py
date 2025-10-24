"""Model registry helpers for the trend probability workflow."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, MutableMapping, Optional

from src.ai_model_ops.dependencies import AiModelOpsSettings


@dataclass
class RegisteredModel:
    """Represents a single registered model version."""

    model_name: str
    version: str
    metrics: Mapping[str, float]
    job_id: str
    metadata: Optional[Mapping[str, object]]


class TrendModelRegistry:
    """Filesystem backed registry emulating a subset of MLflow interactions."""

    def __init__(
        self,
        *,
        tracking_uri: str,
        registry_uri: str,
        storage_path: Path,
    ) -> None:
        self._tracking_uri = tracking_uri
        self._registry_uri = registry_uri
        self._storage_path = storage_path
        self._storage_path.mkdir(parents=True, exist_ok=True)
        self._index_path = self._storage_path / "registry_index.json"
        self._state: MutableMapping[str, list[dict[str, object]]] = {}
        self._load()

    @classmethod
    def from_settings(
        cls,
        settings: AiModelOpsSettings,
        *,
        base_path: Optional[Path] = None,
    ) -> "TrendModelRegistry":
        if base_path is not None:
            storage_base = Path(base_path)
        else:
            storage_base = Path(settings.artifact_base_path) / "registry"
        return cls(
            tracking_uri=settings.registry.tracking_uri,
            registry_uri=settings.registry.registry_uri,
            storage_path=storage_base,
        )

    def register_model(
        self,
        *,
        model_name: str,
        job_id: str,
        metrics: Mapping[str, float],
        metadata: Optional[Mapping[str, object]] = None,
    ) -> str:
        entries = self._state.setdefault(model_name, [])
        version_number = len(entries) + 1
        version = f"{model_name}-v{version_number}"
        record: MutableMapping[str, object] = {
            "model_name": model_name,
            "version": version,
            "job_id": job_id,
            "metrics": dict(metrics),
            "metadata": dict(metadata) if metadata else None,
        }
        entries.append(dict(record))

        with (self._storage_path / f"{version}.json").open("w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)
        self._persist()
        return version

    def list_versions(self, model_name: str) -> tuple[RegisteredModel, ...]:
        entries = self._state.get(model_name, [])
        return tuple(
            RegisteredModel(
                model_name=model_name,
                version=entry["version"],
                metrics=entry.get("metrics", {}),
                job_id=entry.get("job_id", ""),
                metadata=entry.get("metadata"),
            )
            for entry in entries
        )

    def _load(self) -> None:
        if not self._index_path.exists():
            return
        with self._index_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            self._state = {key: list(value) for key, value in data.items() if isinstance(value, list)}

    def _persist(self) -> None:
        with self._index_path.open("w", encoding="utf-8") as handle:
            json.dump(self._state, handle, ensure_ascii=False, indent=2)

    @property
    def tracking_uri(self) -> str:
        return self._tracking_uri

    @property
    def registry_uri(self) -> str:
        return self._registry_uri

    @property
    def storage_path(self) -> Path:
        return self._storage_path
