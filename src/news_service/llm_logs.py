"""Utilities for logging and reading News LLM request activity."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

_LOGGER_NAME = "news_service.news_llm_requests"
_LOG_HANDLER_LOCK = Lock()


@dataclass(slots=True, frozen=True)
class NewsLlmLogEntry:
    id: str
    timestamp: datetime
    status: str
    symbols: Sequence[str]
    prompt_template_id: str | None
    request_id: str | None
    request_payload: Any
    response_payload: Any
    duration_ms: float | None
    error: str | None
    model: str | None


@dataclass(slots=True, frozen=True)
class NewsLlmLogQuery:
    page: int = 1
    page_size: int = 20
    status: str | None = None
    start: datetime | None = None
    end: datetime | None = None


class NewsLlmLogStore:
    """Log writer/reader for News LLM requests."""

    def __init__(
        self,
        log_path: Path,
        *,
        rotation: str = "midnight",
        retention_days: int = 7,
    ) -> None:
        self._log_path = log_path
        self._rotation = rotation
        self._retention_days = retention_days
        self._logger = self._ensure_logger()

    @property
    def path(self) -> Path:
        return self._log_path

    def log_request(
        self,
        *,
        symbols: Sequence[str] | None,
        prompt_template_id: str | None,
        request_id: str | None,
        request_payload: Any,
        response_payload: Any | None,
        duration_ms: float | None,
        error: str | None,
        model: str | None,
    ) -> None:
        entry = {
            "id": str(uuid4()),
            "timestamp": datetime.now(UTC).isoformat(),
            "status": "failed" if error else "success",
            "symbols": list(symbols or []),
            "prompt_template_id": prompt_template_id,
            "request_id": request_id,
            "request_payload": redact_payload(request_payload),
            "response_payload": redact_payload(response_payload),
            "duration_ms": duration_ms,
            "error": error,
            "model": model,
        }
        self._logger.info(json.dumps(entry, ensure_ascii=False))

    def fetch(self, query: NewsLlmLogQuery) -> tuple[list[NewsLlmLogEntry], int]:
        entries = self._load_entries()
        filtered = self._apply_filters(entries, query)
        total = len(filtered)
        page = max(query.page, 1)
        page_size = max(min(query.page_size, 500), 1)
        offset = (page - 1) * page_size
        return filtered[offset : offset + page_size], total

    def _ensure_logger(self) -> logging.Logger:
        logger = logging.getLogger(_LOGGER_NAME)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self._log_path.parent.mkdir(parents=True, exist_ok=True)

        with _LOG_HANDLER_LOCK:
            if not self._has_handler(logger):
                handler = TimedRotatingFileHandler(
                    self._log_path,
                    when=self._rotation,
                    backupCount=self._retention_days,
                    encoding="utf-8",
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                logger.addHandler(handler)
        return logger

    def _has_handler(self, logger: logging.Logger) -> bool:
        for handler in logger.handlers:
            filename = getattr(handler, "baseFilename", None)
            if filename and Path(str(filename)) == self._log_path:
                return True
        return False

    def _load_entries(self) -> list[NewsLlmLogEntry]:
        entries: list[NewsLlmLogEntry] = []
        for path in _iter_log_files(self._log_path):
            entries.extend(_read_entries_from_file(path))
        entries.sort(key=lambda entry: entry.timestamp, reverse=True)
        return entries

    @staticmethod
    def _apply_filters(
        entries: Iterable[NewsLlmLogEntry],
        query: NewsLlmLogQuery,
    ) -> list[NewsLlmLogEntry]:
        status = query.status.lower() if query.status else None
        filtered: list[NewsLlmLogEntry] = []
        for entry in entries:
            if status and status not in entry.status.lower():
                continue
            if query.start and entry.timestamp < query.start:
                continue
            if query.end and entry.timestamp > query.end:
                continue
            filtered.append(entry)
        return filtered


def resolve_news_llm_log_path() -> Path:
    base_dir = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
    path = Path(base_dir) / "news_llm_requests.log"
    if not path.is_absolute():
        root = Path(__file__).resolve().parents[2]
        path = root / path
    return path


def redact_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _redact_mapping(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def _redact_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, item in value.items():
        if _is_sensitive_key(key):
            redacted[key] = "***"
        else:
            redacted[key] = _redact_value(item)
    return redacted


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered in {
        "token",
        "authorization",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "secret",
        "password",
    }


def _iter_log_files(log_path: Path) -> list[Path]:
    if not log_path.parent.exists():
        return []
    candidates = [path for path in log_path.parent.glob(f"{log_path.name}*") if path.is_file()]
    return sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=True)


def _read_entries_from_file(path: Path) -> list[NewsLlmLogEntry]:
    entries: list[NewsLlmLogEntry] = []
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return entries

    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        entry = _parse_log_line(line)
        if entry is not None:
            entries.append(entry)
    return entries


def _parse_log_line(line: str) -> NewsLlmLogEntry | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None
    timestamp = _parse_timestamp(payload.get("timestamp"))
    if timestamp is None:
        return None
    symbols = payload.get("symbols")
    if isinstance(symbols, list):
        symbol_list = [str(item) for item in symbols]
    else:
        symbol_list = []
    return NewsLlmLogEntry(
        id=str(payload.get("id") or uuid4()),
        timestamp=timestamp,
        status=str(payload.get("status", "unknown")),
        symbols=symbol_list,
        prompt_template_id=_coerce_str(payload.get("prompt_template_id")),
        request_id=_coerce_str(payload.get("request_id")),
        request_payload=payload.get("request_payload"),
        response_payload=payload.get("response_payload"),
        duration_ms=_coerce_float(payload.get("duration_ms")),
        error=_coerce_str(payload.get("error")),
        model=_coerce_str(payload.get("model")),
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "NewsLlmLogEntry",
    "NewsLlmLogQuery",
    "NewsLlmLogStore",
    "resolve_news_llm_log_path",
    "redact_payload",
]
