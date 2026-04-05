"""Base contracts for pluggable news ingestion sources."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Mapping, MutableMapping, Sequence

from src.news_service.background.ingestor import RawNewsRecord
from src.news_service.config import SourceSettings


@dataclass(slots=True, frozen=True)
class SourceRequestTrace:
    """Single upstream request trace emitted by a source execution."""

    target: str
    symbol: str | None = None
    provider: str | None = None
    con_id: int | None = None
    latency_ms: float | None = None
    status: str = "ok"
    error_class: str | None = None
    item_count: int = 0
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class SourceFetchResult:
    """Result returned by one source fetch invocation."""

    source_id: str
    source_type: str
    records: Sequence[RawNewsRecord] = field(default_factory=tuple)
    request_traces: Sequence[SourceRequestTrace] = field(default_factory=tuple)
    diagnostics: Mapping[str, Any] = field(default_factory=dict)
    error_class: str | None = None
    error_message: str | None = None


class SourceExecutionError(RuntimeError):
    """Structured exception describing source execution failures."""

    def __init__(
        self,
        *,
        error_class: str,
        message: str,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.message = message
        self.diagnostics = dict(diagnostics or {})


class NewsSource(ABC):
    """Abstract source interface used by the source registry."""

    def __init__(self, settings: SourceSettings) -> None:
        self._settings = settings

    @property
    def settings(self) -> SourceSettings:
        return self._settings

    def resolve_params(self, overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
        merged: dict[str, Any] = dict(self._settings.params)
        if overrides:
            merged.update(dict(overrides))
        return merged

    @abstractmethod
    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        """Fetch records from this source."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def normalize_symbols(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        token = value.strip().upper()
        return [token] if token else []
    if not isinstance(value, Sequence):
        return []
    symbols: list[str] = []
    for item in value:
        token = str(item).strip().upper()
        if token:
            symbols.append(token)
    return symbols


def normalize_mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        token = str(key).strip()
        if not token:
            continue
        normalized[token] = item
    return normalized


def normalize_runtime_status(value: object) -> MutableMapping[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items()}


__all__ = [
    "NewsSource",
    "SourceExecutionError",
    "SourceFetchResult",
    "SourceRequestTrace",
    "normalize_mapping",
    "normalize_runtime_status",
    "normalize_symbols",
    "utc_now",
]
