from __future__ import annotations

import json
from datetime import datetime, timezone
import importlib
import os
import time
from pathlib import Path

import pytest

from src.server.logs import AggregateLogReader, LogQuery, LogReader, discover_log_files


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


def test_parse_timestamp_localizes_naive_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    original_tz = os.environ.get("TZ")

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()

    import src.server.logs as logs
    try:
        reloaded = importlib.reload(logs)
        parsed = reloaded._parse_timestamp("2024-06-01 12:00:00")

        assert parsed == datetime(2024, 6, 1, 4, 0)
    finally:
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        if hasattr(time, "tzset"):
            time.tzset()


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


def test_aggregate_log_reader_combines_multiple_sources(tmp_path: Path) -> None:
    base_dir = tmp_path
    server_dir = base_dir / "server"
    account_dir = base_dir / "account_service"
    server_dir.mkdir(parents=True)
    account_dir.mkdir(parents=True)

    server_log = server_dir / "server.log"
    account_log = account_dir / "account_service.log"

    _write_log_lines(
        server_log,
        [
            {
                "timestamp": "2024-05-01T10:05:00Z",
                "level": "info",
                "message": "server ready",
                "logger": "server",
            },
            {
                "timestamp": "2024-05-01T10:00:00Z",
                "level": "warning",
                "message": "server start",
                "logger": "server",
            },
        ],
    )

    _write_log_lines(
        account_log,
        [
            {
                "timestamp": "2024-05-01T10:06:00Z",
                "level": "info",
                "message": "account sync",
                "logger": "account",
            },
            {
                "timestamp": "2024-05-01T10:02:00Z",
                "level": "debug",
                "message": "account start",
                "logger": "account",
            },
        ],
    )

    aggregator = AggregateLogReader(
        (
            ("server", LogReader(server_log)),
            ("account_service", LogReader(account_log)),
        )
    )

    page = aggregator.fetch(LogQuery(page=1, page_size=10))

    assert page.total == 4
    assert [entry.message for entry in page.entries] == [
        "account sync",
        "server ready",
        "account start",
        "server start",
    ]
    assert len({entry.sequence for entry in page.entries}) == len(page.entries)
    assert tuple(sorted(level.upper() for level in page.available_levels)) == (
        "DEBUG",
        "INFO",
        "WARNING",
    )
    assert set(page.source_paths) == {server_log, account_log}


def test_aggregate_log_reader_tail_filters_across_sources(tmp_path: Path) -> None:
    base_dir = tmp_path
    first_dir = base_dir / "service_a"
    second_dir = base_dir / "service_b"
    first_dir.mkdir(parents=True)
    second_dir.mkdir(parents=True)

    first_log = first_dir / "service_a.log"
    second_log = second_dir / "service_b.log"

    _write_log_lines(
        first_log,
        [
            {
                "timestamp": "2024-05-10T08:00:00Z",
                "level": "info",
                "message": "a-start",
                "logger": "svc_a",
            },
            {
                "timestamp": "2024-05-10T08:01:00Z",
                "level": "info",
                "message": "a-ready",
                "logger": "svc_a",
            },
        ],
    )

    _write_log_lines(
        second_log,
        [
            {
                "timestamp": "2024-05-10T08:02:00Z",
                "level": "info",
                "message": "b-start",
                "logger": "svc_b",
            },
        ],
    )

    aggregator = AggregateLogReader(
        (
            ("service_a", LogReader(first_log)),
            ("service_b", LogReader(second_log)),
        )
    )

    initial_stream = aggregator.tail(LogQuery(page_size=10), limit=10)
    assert [entry.message for entry in initial_stream.entries] == [
        "b-start",
        "a-ready",
        "a-start",
    ]

    after_sequence = next(
        entry.sequence for entry in initial_stream.entries if entry.message == "a-ready"
    )
    follow_up = aggregator.tail(LogQuery(page_size=10), after_sequence=after_sequence, limit=10)

    assert [entry.message for entry in follow_up.entries] == ["b-start"]
    assert follow_up.latest_sequence == follow_up.entries[0].sequence


def test_discover_log_files(tmp_path: Path) -> None:
    base_dir = tmp_path
    server_dir = base_dir / "server"
    server_dir.mkdir()
    (server_dir / "server.log").write_text("", encoding="utf-8")

    alt_dir = base_dir / "account"
    alt_dir.mkdir()
    (alt_dir / "account_2024.log").write_text("", encoding="utf-8")

    loose_log = base_dir / "gateway.log"
    loose_log.write_text("", encoding="utf-8")

    mapping = discover_log_files(base_dir)

    assert mapping["server"] == server_dir / "server.log"
    assert mapping["account"] == alt_dir / "account_2024.log"
    assert mapping["gateway"] == loose_log
