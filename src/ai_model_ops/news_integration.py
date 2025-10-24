"""Utilities for integrating external news sentiment models."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, MutableMapping, Optional, Sequence


@dataclass(frozen=True)
class NewsModelRecord:
    """Metadata describing an external news sentiment model."""

    version: str
    label: str
    latency_ms: Optional[int]
    metadata: Mapping[str, object]
    metrics: Mapping[str, float]
    artifact_path: Optional[str]

    @property
    def id(self) -> str:
        """Identifier exposed to API consumers (aliasing the version)."""

        return self.version


class NewsModelCatalog:
    """In-memory catalog of registered news sentiment models."""

    def __init__(self) -> None:
        self._models: MutableMapping[str, NewsModelRecord] = {}
        self._active_version: Optional[str] = None

    def register(
        self,
        version: str,
        *,
        label: str,
        latency_ms: Optional[int],
        metadata: Mapping[str, object],
        metrics: Mapping[str, float],
        artifact_path: Optional[str] = None,
    ) -> NewsModelRecord:
        record = NewsModelRecord(
            version=version,
            label=label,
            latency_ms=latency_ms,
            metadata=dict(metadata),
            metrics=dict(metrics),
            artifact_path=artifact_path,
        )
        self._models[version] = record
        if self._active_version is None:
            self._active_version = version
        return record

    def has(self, version: str) -> bool:
        return version in self._models

    def get(self, version: str) -> Optional[NewsModelRecord]:
        return self._models.get(version)

    def list(self) -> Sequence[NewsModelRecord]:
        return tuple(self._models.values())

    def mark_active(self, version: str) -> None:
        if version not in self._models:
            raise KeyError(f"news model version {version!r} not registered")
        self._active_version = version

    @property
    def active_version(self) -> Optional[str]:
        return self._active_version

    def clear(self) -> None:
        self._models.clear()
        self._active_version = None

    def as_summary(self) -> Sequence[Mapping[str, object]]:
        payloads: list[Dict[str, object]] = []
        for record in self._models.values():
            payload: Dict[str, object] = {
                "id": record.id,
                "label": record.label,
            }
            if record.latency_ms is not None:
                payload["latency_ms"] = record.latency_ms
            if self._active_version == record.version:
                payload["active"] = True
            payloads.append(payload)
        return tuple(payloads)


class NewsActivationBridge:
    """Bridge that syncs activation events from the news service into the catalog."""

    def __init__(self, catalog: NewsModelCatalog, activation_channel: str) -> None:
        self._catalog = catalog
        self._activation_channel = activation_channel

    @property
    def activation_channel(self) -> str:
        return self._activation_channel

    def handle_event(self, channel: str, payload: Mapping[str, object]) -> None:
        if channel != self._activation_channel:
            return
        version = payload.get("version")
        if isinstance(version, str) and version:
            try:
                self._catalog.mark_active(version)
            except KeyError:
                # Activation may arrive before registration; ignore in that case.
                return

    def mark_active(self, version: str) -> None:
        self._catalog.mark_active(version)


__all__ = ["NewsModelCatalog", "NewsModelRecord", "NewsActivationBridge"]
