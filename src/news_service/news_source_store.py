"""File-backed persistence for managed news ingestion sources."""

from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from typing import Any, Mapping, Sequence

from .config import SourceSettings


class NewsSourceStore:
    """Persists source settings so UI changes survive restart."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()

    def load_sources(self) -> tuple[SourceSettings, ...]:
        if not self._path.exists():
            return ()
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ()
        raw_sources = payload.get("sources") if isinstance(payload, Mapping) else None
        if not isinstance(raw_sources, list):
            return ()
        items: list[SourceSettings] = []
        for raw in raw_sources:
            if not isinstance(raw, Mapping):
                continue
            source_id = str(
                raw.get("source_id")
                or raw.get("sourceId")
                or raw.get("id")
                or raw.get("name")
                or ""
            ).strip()
            if not source_id:
                continue
            schedule = raw.get("schedule")
            params = raw.get("params")
            runtime_status = raw.get("runtime_status", raw.get("runtimeStatus"))
            items.append(
                SourceSettings(
                    source_id=source_id,
                    type=str(raw.get("type") or "web_crawler").strip().lower() or "web_crawler",
                    enabled=bool(raw.get("enabled", True)),
                    schedule=dict(schedule) if isinstance(schedule, Mapping) else {},
                    params=dict(params) if isinstance(params, Mapping) else {},
                    runtime_status=dict(runtime_status) if isinstance(runtime_status, Mapping) else {},
                    interval_seconds=max(1, int(raw.get("interval_seconds", raw.get("intervalSeconds", 300)))),
                    name=str(raw.get("name") or source_id).strip() or source_id,
                )
            )
        return tuple(items)

    def save_sources(self, sources: Sequence[SourceSettings]) -> tuple[SourceSettings, ...]:
        normalized = tuple(sources)
        payload = {
            "sources": [
                {
                    "source_id": source.source_id,
                    "type": source.type,
                    "enabled": source.enabled,
                    "schedule": dict(source.schedule),
                    "params": dict(source.params),
                    "runtime_status": dict(source.runtime_status),
                    "interval_seconds": source.interval_seconds,
                    "name": source.source_name,
                }
                for source in normalized
            ]
        }
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return normalized


def resolve_news_sources_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("NEWS_SERVICE_SOURCES_PATH") or "data/news/news_sources.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


__all__ = ["NewsSourceStore", "resolve_news_sources_path"]
