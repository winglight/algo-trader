from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tools import service_scheduler
from tools.service_scheduler import (
    ScheduledHttpJob,
    latest_due_time,
    parse_scheduled_jobs,
    run_due_jobs,
)


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_latest_due_time_uses_run_window() -> None:
    job = ScheduledHttpJob(
        name="research",
        cron="0 8 * * *",
        timezone="UTC",
        url="http://example.test/run",
        run_window_seconds=300,
    )

    due = latest_due_time(job, now=_utc("2026-06-11T08:03:20Z"))

    assert due == _utc("2026-06-11T08:00:00Z")


def test_latest_due_time_returns_none_outside_window() -> None:
    job = ScheduledHttpJob(
        name="research",
        cron="0 8 * * *",
        timezone="UTC",
        url="http://example.test/run",
        run_window_seconds=120,
    )

    assert latest_due_time(job, now=_utc("2026-06-11T08:03:20Z")) is None


@pytest.mark.asyncio
async def test_run_due_jobs_records_success_and_skips_duplicate(monkeypatch) -> None:
    calls: list[str] = []

    def fake_send(job: ScheduledHttpJob) -> tuple[int, str]:
        calls.append(job.name)
        return 200, '{"ok":true}'

    monkeypatch.setattr(service_scheduler, "_send_http_request", fake_send)
    job = ScheduledHttpJob(
        name="spec",
        cron="0 1 * * *",
        timezone="America/New_York",
        url="http://example.test/spec",
        run_window_seconds=300,
    )
    states = {}
    now = _utc("2026-06-11T05:02:00Z")

    await run_due_jobs([job], states, now=now)
    await run_due_jobs([job], states, now=now)

    assert calls == ["spec"]
    assert states["spec"].last_status == "succeeded"
    assert states["spec"].success_count == 1
    assert states["spec"].failure_count == 0


@pytest.mark.asyncio
async def test_run_due_jobs_records_http_failure(monkeypatch) -> None:
    def fake_send(_job: ScheduledHttpJob) -> tuple[int, str]:
        return 503, "unavailable"

    monkeypatch.setattr(service_scheduler, "_send_http_request", fake_send)
    job = ScheduledHttpJob(
        name="research",
        cron="* * * * *",
        timezone="UTC",
        url="http://example.test/research",
    )
    states = {}

    await run_due_jobs([job], states, now=datetime(2026, 6, 11, 8, 0, tzinfo=timezone.utc))

    assert states["research"].last_status == "failed"
    assert states["research"].failure_count == 1
    assert "HTTP 503" in (states["research"].last_error or "")


def test_parse_scheduled_jobs_rejects_duplicate_names() -> None:
    raw = """
    [
      {"name":"job","cron":"* * * * *","url":"http://example.test/a"},
      {"name":"job","cron":"* * * * *","url":"http://example.test/b"}
    ]
    """

    with pytest.raises(ValueError, match="duplicate"):
        parse_scheduled_jobs(raw)


@pytest.mark.asyncio
async def test_run_due_jobs_records_command_success(monkeypatch) -> None:
    calls: list[str] = []

    def fake_run(job: ScheduledHttpJob) -> tuple[int, str]:
        calls.append(job.command)
        return 200, "done"

    monkeypatch.setattr(service_scheduler, "_run_command", fake_run)
    jobs = parse_scheduled_jobs(
        """
        [
          {
            "name": "cleanup",
            "type": "command",
            "cron": "0 2 * * *",
            "timezone": "UTC",
            "command": "scripts/maintenance/cleanup_old_logs.sh",
            "timeoutSeconds": 60
          }
        ]
        """
    )
    states = {}

    await run_due_jobs(jobs, states, now=datetime(2026, 6, 11, 2, 0, tzinfo=timezone.utc))

    assert calls == ["scripts/maintenance/cleanup_old_logs.sh"]
    assert states["cleanup"].last_status == "succeeded"
    assert states["cleanup"].success_count == 1


def test_parse_scheduled_jobs_requires_command_for_command_job() -> None:
    raw = """
    [
      {"name":"cleanup","type":"command","cron":"0 2 * * *"}
    ]
    """

    with pytest.raises(ValueError, match="command is required"):
        parse_scheduled_jobs(raw)
