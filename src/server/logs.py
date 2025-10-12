"""Utilities for reading and filtering application log files."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

__all__ = [
    "LogEntry",
    "LogQuery",
    "LogPage",
    "LogReader",
    "LogStream",
]


_DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S,%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S",
)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(value, fmt)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _normalize_level(level: str | None) -> str | None:
    if not level:
        return None
    return level.strip().upper() or None


@dataclass(slots=True, frozen=True)
class LogEntry:
    """Represents a single log entry extracted from a log file."""

    timestamp: datetime | None
    level: str | None
    message: str
    logger: str | None
    request_id: str | None
    context: dict[str, Any]
    raw: str
    sequence: int

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp": self.timestamp.replace(tzinfo=timezone.utc).isoformat()
            if self.timestamp
            else None,
            "level": self.level,
            "message": self.message,
            "logger": self.logger,
            "request_id": self.request_id,
            "sequence": self.sequence,
        }
        if self.context:
            payload["context"] = self.context
        if not self.context:
            payload["raw"] = self.raw
        return payload


@dataclass(slots=True, frozen=True)
class LogQuery:
    """Filtering options applied when reading logs."""

    page: int = 1
    page_size: int = 100
    levels: tuple[str, ...] = ()
    start: datetime | None = None
    end: datetime | None = None
    search: str | None = None


@dataclass(slots=True, frozen=True)
class LogPage:
    """Paginated collection of log entries."""

    entries: tuple[LogEntry, ...]
    total: int
    page: int
    page_size: int
    available_levels: tuple[str, ...]
    has_next: bool
    generated_at: datetime
    source_path: Path
    source_updated_at: datetime | None


@dataclass(slots=True, frozen=True)
class LogStream:
    """Incremental batch of log entries for realtime streaming."""

    entries: tuple[LogEntry, ...]
    latest_sequence: int | None
    has_more: bool
    generated_at: datetime
    source_path: Path
    source_updated_at: datetime | None
    available_levels: tuple[str, ...]


class LogReader:
    """Read and filter log entries from a log file."""

    def __init__(self, log_path: Path) -> None:
        self._path = log_path

    @property
    def path(self) -> Path:
        return self._path

    def _load_entries(self) -> tuple[LogEntry, ...]:
        if not self._path.exists():
            return tuple()

        entries: list[LogEntry] = []
        with self._path.open("r", encoding="utf-8", errors="ignore") as handle:
            for index, raw_line in enumerate(handle):
                line = raw_line.strip()
                if not line:
                    continue
                entry = self._parse_line(line, index)
                if entry is not None and not self._should_skip(entry):
                    entries.append(entry)
        return tuple(entries)

    @staticmethod
    def _should_skip(entry: LogEntry) -> bool:
        if entry.logger and entry.logger.lower() == "httpx" and entry.message.startswith(
            "HTTP Request"
        ):
            return True
        return False

    def _parse_line(self, line: str, sequence: int) -> LogEntry | None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            payload = None

        if isinstance(payload, dict):
            timestamp = _parse_timestamp(str(payload.get("timestamp")))
            raw_level = payload.get("level")
            if isinstance(raw_level, str):
                level = _normalize_level(raw_level)
            elif raw_level is None:
                level = None
            else:
                level = _normalize_level(str(raw_level))
            logger = payload.get("logger")
            request_id = payload.get("request_id")
            message = payload.get("message")
            message_text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
            context = {
                key: value
                for key, value in payload.items()
                if key
                not in {"timestamp", "level", "logger", "message", "request_id"}
            }
            return LogEntry(
                timestamp=timestamp,
                level=level,
                message=message_text,
                logger=str(logger) if logger is not None else None,
                request_id=str(request_id) if request_id is not None else None,
                context=context,
                raw=line,
                sequence=sequence,
            )

        parts = line.split(" - ", 4)
        timestamp: datetime | None = None
        level: str | None = None
        logger: str | None = None
        request_id: str | None = None
        message = line

        if len(parts) >= 4:
            timestamp = _parse_timestamp(parts[0])
            logger = parts[1] or None
            level = _normalize_level(parts[2])
            request_id = parts[3] or None
            message = parts[4] if len(parts) >= 5 else ""
        return LogEntry(
            timestamp=timestamp,
            level=level,
            message=message,
            logger=logger,
            request_id=request_id,
            context={},
            raw=line,
            sequence=sequence,
        )

    def fetch(self, query: LogQuery) -> LogPage:
        entries = list(self._load_entries())
        available_levels = {
            entry.level for entry in entries if entry.level
        }
        filtered = self._apply_filters(entries, query)

        page = max(query.page, 1)
        page_size = max(min(query.page_size, 500), 1)
        offset = (page - 1) * page_size
        paginated = tuple(filtered[offset : offset + page_size])
        total = len(filtered)
        has_next = offset + len(paginated) < total

        generated_at = datetime.now(timezone.utc)
        updated_at = None
        if self._path.exists():
            updated_at = datetime.fromtimestamp(
                self._path.stat().st_mtime,
                tz=timezone.utc,
            )

        return LogPage(
            entries=paginated,
            total=total,
            page=page,
            page_size=page_size,
            available_levels=tuple(sorted(available_levels)),
            has_next=has_next,
            generated_at=generated_at,
            source_path=self._path,
            source_updated_at=updated_at,
        )

    @staticmethod
    def _normalize_query_datetime(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def tail(
        self,
        query: LogQuery,
        after_sequence: int | None = None,
        after_timestamp: datetime | None = None,
        limit: int = 100,
    ) -> LogStream:
        entries = list(self._load_entries())
        available_levels = {
            entry.level for entry in entries if entry.level
        }

        filtered = self._apply_filters(entries, query)
        after_timestamp = self._normalize_query_datetime(after_timestamp)

        incremental: list[LogEntry] = []
        for entry in filtered:
            if after_sequence is not None and entry.sequence <= after_sequence:
                continue
            if after_timestamp is not None:
                if entry.timestamp is None:
                    continue
                if entry.timestamp <= after_timestamp:
                    continue
            incremental.append(entry)

        max_limit = max(min(limit, 500), 1)
        limited = incremental[:max_limit]
        has_more = len(incremental) > len(limited)

        generated_at = datetime.now(timezone.utc)
        updated_at = None
        if self._path.exists():
            updated_at = datetime.fromtimestamp(
                self._path.stat().st_mtime,
                tz=timezone.utc,
            )

        latest_sequence = limited[0].sequence if limited else after_sequence

        return LogStream(
            entries=tuple(limited),
            latest_sequence=latest_sequence,
            has_more=has_more,
            generated_at=generated_at,
            source_path=self._path,
            source_updated_at=updated_at,
            available_levels=tuple(sorted(available_levels)),
        )

    def _apply_filters(
        self,
        entries: Iterable[LogEntry],
        query: LogQuery,
    ) -> list[LogEntry]:
        levels = {level.upper() for level in query.levels if level}
        start = self._normalize_query_datetime(query.start)
        end = self._normalize_query_datetime(query.end)
        search = query.search.strip().lower() if query.search else None

        filtered: list[LogEntry] = []
        for entry in entries:
            if levels and (entry.level or "").upper() not in levels:
                continue
            if start is not None and entry.timestamp is not None and entry.timestamp < start:
                continue
            if end is not None and entry.timestamp is not None and entry.timestamp > end:
                continue
            if search:
                haystacks: Iterable[str] = (
                    entry.message,
                    entry.logger or "",
                    entry.request_id or "",
                    json.dumps(entry.context, ensure_ascii=False) if entry.context else "",
                )
                combined = " ".join(haystacks).lower()
                if search not in combined:
                    continue
            filtered.append(entry)

        filtered.sort(
            key=lambda entry: (
                entry.timestamp or datetime.min,
                entry.sequence,
            ),
            reverse=True,
        )
        return filtered
