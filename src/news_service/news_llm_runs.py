"""Persistence helpers for News LLM trade runs."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any, Mapping, Sequence


class NewsLlmRunStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()
        self._runs: dict[str, dict[str, Any]] = {}
        self._recent: list[str] = []
        self._load()

    def save_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        run = dict(payload)
        run_id = str(run.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("run_id is required")
        now = datetime.now(UTC).isoformat()
        run.setdefault("created_at", now)
        run["updated_at"] = now
        with self._lock:
            self._runs[run_id] = run
            self._recent = [run_id, *[item for item in self._recent if item != run_id]][:200]
            self._persist()
            return dict(run)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            payload = self._runs.get(run_id)
            return dict(payload) if payload is not None else None

    def list_recent(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            for run_id in self._recent[: max(1, limit)]:
                payload = self._runs.get(run_id)
                if payload is not None:
                    items.append(dict(payload))
            return items

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, Mapping):
            return
        items = payload.get("runs")
        recent = payload.get("recent")
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, Mapping):
                    continue
                run = dict(entry)
                run_id = str(run.get("run_id") or "").strip()
                if not run_id:
                    continue
                self._runs[run_id] = run
        if isinstance(recent, Sequence) and not isinstance(recent, (str, bytes, bytearray)):
            self._recent = [str(item) for item in recent if str(item).strip()]
        else:
            self._recent = list(self._runs.keys())

    def _persist(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "runs": [self._runs[run_id] for run_id in self._recent if run_id in self._runs],
            "recent": list(self._recent),
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_news_llm_runs_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("NEWS_LLM_RUNS_PATH") or "data/news/news_llm_runs.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


__all__ = ["NewsLlmRunStore", "resolve_news_llm_runs_path"]
