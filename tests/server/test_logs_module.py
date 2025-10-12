from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from src.server.logs import LogQuery, LogReader


def _write_log_lines(path: Path, payloads: list[dict[str, object]]) -> None:
    lines = "\n".join(json.dumps(payload, ensure_ascii=False) for payload in payloads)
    path.write_text(f"{lines}\n", encoding="utf-8")


def test_log_reader_tail_filters_by_sequence_and_limit(tmp_path: Path) -> None:
    log_path = tmp_path / "app.log"
    _write_log_lines(
        log_path,
        [
            {
                "timestamp": "2024-01-01T00:00:00Z",
                "level": "info",
                "message": "bootstrap",
                "logger": "app",
                "request_id": "req-1",
            },
            {
                "timestamp": "2024-01-02T00:00:00Z",
                "level": "warning",
                "message": "slow query",
                "logger": "db",
                "request_id": "req-2",
            },
            {
                "timestamp": "2024-01-03T00:00:00Z",
                "level": "error",
                "message": "crash",
                "logger": "app",
                "request_id": "req-3",
            },
        ],
    )

    reader = LogReader(log_path)
    stream = reader.tail(LogQuery(page_size=10), after_sequence=0, limit=1)

    assert [entry.message for entry in stream.entries] == ["crash"]
    assert stream.latest_sequence == stream.entries[0].sequence == 2
    assert stream.has_more is True
    assert tuple(stream.available_levels) == ("ERROR", "INFO", "WARNING")
    assert stream.source_path == log_path


def test_log_reader_tail_respects_timestamp_filter(tmp_path: Path) -> None:
    log_path = tmp_path / "service.log"
    _write_log_lines(
        log_path,
        [
            {
                "timestamp": "2024-02-01T12:00:00Z",
                "level": "info",
                "message": "started",
            },
            {
                "timestamp": "2024-02-01T12:05:00Z",
                "level": "debug",
                "message": "heartbeat",
            },
            {
                "timestamp": "2024-02-01T12:10:00Z",
                "level": "info",
                "message": "ready",
            },
        ],
    )

    reader = LogReader(log_path)
    after = datetime(2024, 2, 1, 12, 5, tzinfo=timezone.utc)
    stream = reader.tail(LogQuery(page_size=10), after_timestamp=after, limit=10)

    assert len(stream.entries) == 1
    assert stream.entries[0].message == "ready"
    assert stream.entries[0].timestamp == datetime(2024, 2, 1, 12, 10)
    assert stream.has_more is False
    assert stream.available_levels == ("DEBUG", "INFO")
    assert stream.latest_sequence == stream.entries[0].sequence == 2
