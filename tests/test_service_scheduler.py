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



@pytest.mark.asyncio
async def test_command_diagnostics_omit_command_cwd_and_output(monkeypatch) -> None:
    messages: list[str] = []
    calls: list[ScheduledHttpJob] = []
    job = ScheduledHttpJob(
        name="cleanup",
        cron="* * * * *",
        job_type="command",
        command="cleanup --password synthetic_command_secret",
        cwd="/synthetic_private_directory",
    )

    def fake_run(request: ScheduledHttpJob) -> tuple[int, str]:
        calls.append(request)
        return 200, "synthetic_private_output"

    monkeypatch.setattr(service_scheduler, "_run_job", fake_run)
    states = {}
    now = datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc)
    await run_due_jobs([job], states, now=now, logger=messages.append)
    await run_due_jobs([job], states, now=now, logger=messages.append)

    assert calls == [job]
    assert messages == [
        "scheduled job cleanup triggering type=command scheduled_at=2026-10-17T07:00:00+00:00",
        "scheduled job cleanup succeeded status=200",
    ]
    assert states[job.name].success_count == 1
    assert states[job.name].last_error is None
    assert all("synthetic_" not in message for message in messages)


@pytest.mark.asyncio
async def test_http_failure_diagnostics_omit_request_and_response_but_preserve_state(monkeypatch) -> None:
    messages: list[str] = []
    job = ScheduledHttpJob(
        name="refresh",
        cron="* * * * *",
        url="https://synthetic_private_host/secret-path?token=synthetic_query_secret",
        headers={"Authorization": "Bearer synthetic_header_secret"},
        body={"private": "synthetic_private_body"},
    )
    response = "synthetic_private_response " + "x" * 600
    calls: list[ScheduledHttpJob] = []

    def fake_run(request: ScheduledHttpJob) -> tuple[int, str]:
        calls.append(request)
        return 503, response

    monkeypatch.setattr(service_scheduler, "_run_job", fake_run)
    states = {}
    await run_due_jobs(
        [job], states, now=datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc), logger=messages.append,
    )

    assert calls == [job]
    assert messages == [
        "scheduled job refresh triggering type=http method=POST scheduled_at=2026-10-17T07:00:00+00:00",
        "scheduled job refresh failed status=503",
    ]
    assert states[job.name].last_status == "failed"
    assert states[job.name].failure_count == 1
    assert states[job.name].last_error == f"HTTP 503: {response[:500]}"
    assert all("synthetic_" not in message for message in messages)


@pytest.mark.asyncio
async def test_command_timeout_diagnostics_omit_command_but_preserve_last_error(monkeypatch) -> None:
    messages: list[str] = []
    command = "cleanup --password synthetic_command_secret"
    job = ScheduledHttpJob(
        name="cleanup", cron="* * * * *", job_type="command", command=command,
        timeout_seconds=2.0,
    )
    calls = []

    def timeout(request, **kwargs):
        calls.append((request, kwargs))
        raise service_scheduler.subprocess.TimeoutExpired(request, kwargs["timeout"])

    monkeypatch.setattr(service_scheduler.subprocess, "run", timeout)
    states = {}
    await run_due_jobs(
        [job], states, now=datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc), logger=messages.append,
    )

    assert calls[0][0] == command
    assert calls[0][1]["timeout"] == 2.0
    assert states[job.name].last_status == "failed"
    assert states[job.name].failure_count == 1
    assert states[job.name].last_error == f"command timed out after 2.0s: {command}"
    assert messages[-1] == "scheduled job cleanup failed error_type=RuntimeError"
    assert all("synthetic_command_secret" not in message for message in messages)


@pytest.mark.asyncio
async def test_exception_diagnostics_omit_value_but_preserve_last_error(monkeypatch) -> None:
    messages: list[str] = []
    job = ScheduledHttpJob(name="refresh", cron="* * * * *", url="https://synthetic.invalid")
    failure = ValueError("synthetic_private_exception")

    def fail(_job):
        raise failure

    monkeypatch.setattr(service_scheduler, "_run_job", fail)
    states = {}
    await run_due_jobs(
        [job], states, now=datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc), logger=messages.append,
    )

    assert states[job.name].last_error == str(failure)
    assert states[job.name].failure_count == 1
    assert messages[-1] == "scheduled job refresh failed error_type=ValueError"
    assert all("synthetic_private_exception" not in message for message in messages)
