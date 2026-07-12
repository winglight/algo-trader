from __future__ import annotations

import asyncio
from pathlib import Path
from urllib import error as urllib_error

from tools.service_watchdog import (
    CollectorConfig,
    EventCollector,
    _flush_collector_events,
    _send_json_response,
)


def _collector(tmp_path: Path) -> EventCollector:
    config = CollectorConfig(
        enabled=True,
        host="127.0.0.1",
        port=18110,
        max_buffer=100,
        flush_batch_size=10,
        forward_timeout=0.5,
        audit_service_url="http://127.0.0.1:8109",
        queue_path=str(tmp_path / "collector.queue.jsonl"),
        auth_token=None,
    )
    return EventCollector(config)


def _event(event_id: str) -> dict[str, object]:
    return {
        "event_id": event_id,
        "event_name": "http.request.completed",
        "event_time": "2026-02-26T08:00:00+00:00",
        "service": "orders",
        "stage": "order",
        "level": "info",
        "params": {"status_code": 200},
    }


def test_collector_persist_and_restore(tmp_path: Path) -> None:
    collector = _collector(tmp_path)

    accepted, dropped = collector.enqueue_many([_event("evt-1"), _event("evt-2")])
    assert accepted == 2
    assert dropped == 0
    assert collector.queue_size() == 2

    queue_file = tmp_path / "collector.queue.jsonl"
    assert queue_file.exists()

    restored = _collector(tmp_path)
    assert restored.queue_size() == 2
    stats = restored.stats()
    assert stats["restored"] == 2


def test_collector_flush_failure_requeues(monkeypatch, tmp_path: Path) -> None:
    collector = _collector(tmp_path)
    collector.enqueue_many([_event("evt-err-1")])

    def _raise_url_error(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise urllib_error.URLError("timed out")

    monkeypatch.setattr("tools.service_watchdog.urllib_request.urlopen", _raise_url_error)

    asyncio.run(_flush_collector_events(collector))

    assert collector.queue_size() == 1
    stats = collector.stats()
    assert stats["forward_failures"] == 1
    assert stats["forwarded"] == 0
    assert len(stats["recent_forward_failures"]) == 1
    failure = stats["recent_forward_failures"][0]
    assert failure["reason"] == "POST http://127.0.0.1:8109/audit/events/ingest timed out after 0.5s"
    assert failure["method"] == "POST"
    assert failure["operation"] == "forward_audit_events"
    assert failure["target_url"] == "http://127.0.0.1:8109/audit/events/ingest"
    assert failure["timeout_seconds"] == 0.5
    assert failure["error_type"] == "URLError"
    assert failure["error_message"] == "timed out"


def test_collector_flush_success_dequeues(monkeypatch, tmp_path: Path) -> None:
    collector = _collector(tmp_path)
    collector.enqueue_many([_event("evt-ok-1"), _event("evt-ok-2")])

    class _Response:
        status = 200

        def read(self) -> bytes:
            return b"{}"

        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore[no-untyped-def]
            return None

        def getcode(self) -> int:
            return 200

    monkeypatch.setattr("tools.service_watchdog.urllib_request.urlopen", lambda *_a, **_k: _Response())

    asyncio.run(_flush_collector_events(collector))

    assert collector.queue_size() == 0
    stats = collector.stats()
    assert stats["forward_failures"] == 0
    assert stats["forwarded"] == 2


def test_json_response_ignores_client_disconnect() -> None:
    class _DisconnectedHandler:
        wfile: object

        def __init__(self) -> None:
            self.wfile = self

        def send_response(self, _status_code: int) -> None:
            return None

        def send_header(self, _name: str, _value: str) -> None:
            return None

        def end_headers(self) -> None:
            return None

        def write(self, _body: bytes) -> None:
            raise BrokenPipeError()

    _send_json_response(_DisconnectedHandler(), 200, {"ok": True})  # type: ignore[arg-type]
