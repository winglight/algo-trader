from __future__ import annotations

import asyncio
import json
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence
from urllib import error as urllib_error
from urllib import request as urllib_request
from zoneinfo import ZoneInfo


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if value in (None, ""):
        return {}
    try:
        parsed = json.loads(str(value))
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


class CronExpression:
    def __init__(self, expression: str) -> None:
        parts = str(expression or "").strip().split()
        if len(parts) != 5:
            raise ValueError("cron expression must contain 5 fields")
        self._minutes = self._compile_part(parts[0], 0, 59)
        self._hours = self._compile_part(parts[1], 0, 23)
        self._days = self._compile_part(parts[2], 1, 31)
        self._months = self._compile_part(parts[3], 1, 12)
        self._weekdays = self._compile_part(parts[4], 0, 6, sunday_alias=True)

    def matches(self, value: datetime) -> bool:
        # Python weekday: Monday=0. Cron accepts Sunday as 0 or 7.
        weekday = (value.weekday() + 1) % 7
        return (
            value.minute in self._minutes
            and value.hour in self._hours
            and value.day in self._days
            and value.month in self._months
            and weekday in self._weekdays
        )

    @staticmethod
    def _compile_part(
        part: str,
        minimum: int,
        maximum: int,
        *,
        sunday_alias: bool = False,
    ) -> set[int]:
        values: set[int] = set()
        for raw_token in str(part or "").split(","):
            token = raw_token.strip()
            if not token:
                continue
            if "/" in token:
                base, raw_step = token.split("/", 1)
                try:
                    step = int(raw_step)
                except ValueError as exc:
                    raise ValueError(f"invalid cron step: {token}") from exc
                if step <= 0:
                    raise ValueError(f"invalid cron step: {token}")
            else:
                base = token
                step = 1
            if base == "*":
                start, end = minimum, maximum
            elif "-" in base:
                raw_start, raw_end = base.split("-", 1)
                start = CronExpression._parse_int(raw_start, sunday_alias=sunday_alias)
                end = CronExpression._parse_int(raw_end, sunday_alias=sunday_alias)
            else:
                start = end = CronExpression._parse_int(base, sunday_alias=sunday_alias)
            if start < minimum or end > maximum or start > end:
                raise ValueError(f"cron value out of range: {token}")
            values.update(range(start, end + 1, step))
        if not values:
            raise ValueError("cron field must not be empty")
        return values

    @staticmethod
    def _parse_int(value: str, *, sunday_alias: bool) -> int:
        parsed = int(str(value).strip())
        if sunday_alias and parsed == 7:
            return 0
        return parsed


@dataclass(frozen=True)
class ScheduledHttpJob:
    name: str
    cron: str
    url: str = ""
    method: str = "POST"
    timezone: str = "UTC"
    enabled: bool = True
    job_type: str = "http"
    command: str = ""
    cwd: str = ""
    body: Any = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 10.0
    run_window_seconds: float = 180.0

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "ScheduledHttpJob":
        headers = _json_mapping(payload.get("headers"))
        body = payload.get("body")
        if body is None:
            body = {}
        return cls(
            name=str(payload.get("name") or "").strip(),
            cron=str(payload.get("cron") or "").strip(),
            url=str(payload.get("url") or "").strip(),
            method=str(payload.get("method") or "POST").strip().upper(),
            timezone=str(payload.get("timezone") or "UTC").strip() or "UTC",
            enabled=_parse_bool(payload.get("enabled"), default=True),
            job_type=str(payload.get("type") or payload.get("jobType") or payload.get("job_type") or "http").strip().lower(),
            command=str(payload.get("command") or "").strip(),
            cwd=str(payload.get("cwd") or "").strip(),
            body=body,
            headers={str(key): str(value) for key, value in headers.items()},
            timeout_seconds=max(0.2, float(payload.get("timeoutSeconds") or payload.get("timeout_seconds") or 10.0)),
            run_window_seconds=max(60.0, float(payload.get("runWindowSeconds") or payload.get("run_window_seconds") or 180.0)),
        )

    def validate(self) -> None:
        if not self.name:
            raise ValueError("scheduled job name is required")
        if self.job_type not in {"http", "command"}:
            raise ValueError(f"scheduled job {self.name} type is not supported: {self.job_type}")
        if self.job_type == "http" and not self.url:
            raise ValueError(f"scheduled job {self.name} url is required")
        if self.job_type == "command" and not self.command:
            raise ValueError(f"scheduled job {self.name} command is required")
        if self.job_type == "http" and self.method not in {"POST", "PUT", "PATCH", "GET"}:
            raise ValueError(f"scheduled job {self.name} method is not supported: {self.method}")
        CronExpression(self.cron)
        ZoneInfo(self.timezone)


@dataclass
class ScheduledJobState:
    last_scheduled_at: datetime | None = None
    last_started_at: datetime | None = None
    last_finished_at: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None
    success_count: int = 0
    failure_count: int = 0

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> "ScheduledJobState":
        if not isinstance(payload, Mapping):
            return cls()
        return cls(
            last_scheduled_at=_parse_timestamp(payload.get("last_scheduled_at")),
            last_started_at=_parse_timestamp(payload.get("last_started_at")),
            last_finished_at=_parse_timestamp(payload.get("last_finished_at")),
            last_status=str(payload.get("last_status") or "") or None,
            last_error=str(payload.get("last_error") or "") or None,
            success_count=max(0, int(payload.get("success_count") or 0)),
            failure_count=max(0, int(payload.get("failure_count") or 0)),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "last_scheduled_at": self.last_scheduled_at.isoformat() if self.last_scheduled_at else None,
            "last_started_at": self.last_started_at.isoformat() if self.last_started_at else None,
            "last_finished_at": self.last_finished_at.isoformat() if self.last_finished_at else None,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
        }


def parse_scheduled_jobs(raw: str | None) -> list[ScheduledHttpJob]:
    text = str(raw or "").strip()
    if not text:
        return []
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("scheduled jobs config must be a JSON array")
    jobs = [ScheduledHttpJob.from_mapping(item) for item in parsed if isinstance(item, Mapping)]
    names: set[str] = set()
    for job in jobs:
        job.validate()
        if job.name in names:
            raise ValueError(f"duplicate scheduled job name: {job.name}")
        names.add(job.name)
    return jobs


def restore_job_states(payload: Mapping[str, Any] | None) -> dict[str, ScheduledJobState]:
    if not isinstance(payload, Mapping):
        return {}
    return {
        str(name): ScheduledJobState.from_payload(value)
        for name, value in payload.items()
        if isinstance(value, Mapping)
    }


def _floor_minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def latest_due_time(job: ScheduledHttpJob, *, now: datetime | None = None) -> datetime | None:
    current = (now or _utc_now()).astimezone(timezone.utc)
    cursor = _floor_minute(current)
    cutoff = current - timedelta(seconds=job.run_window_seconds)
    zone = ZoneInfo(job.timezone)
    matcher = CronExpression(job.cron)
    while cursor >= cutoff:
        local = cursor.astimezone(zone)
        if matcher.matches(local):
            return local
        cursor -= timedelta(minutes=1)
    return None


def next_due_time(job: ScheduledHttpJob, *, now: datetime | None = None) -> datetime | None:
    """Compute the next real cron instant; never sample an API on a clock tick."""
    if not job.enabled:
        return None
    current = (now or _utc_now()).astimezone(timezone.utc)
    zone = ZoneInfo(job.timezone)
    first = current.astimezone(zone).date()
    matcher = CronExpression(job.cron)
    for offset in range(366 * 8):
        day = first + timedelta(days=offset)
        if (day.month not in matcher._months or day.day not in matcher._days
                or (day.weekday()+1) % 7 not in matcher._weekdays):
            continue
        candidates = []
        for hour in matcher._hours:
            for minute in matcher._minutes:
                for fold in (0, 1):
                    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=fold)
                    at = local.astimezone(timezone.utc)
                    back = at.astimezone(zone)
                    if (back.replace(tzinfo=None) == local.replace(tzinfo=None)
                            and at > current and matcher.matches(back)):
                        candidates.append(at)
        if candidates:
            return min(candidates)
    raise ValueError(f"scheduled job {job.name} has no real cron occurrence in eight years")


async def run_due_jobs(
    jobs: Sequence[ScheduledHttpJob],
    states: dict[str, ScheduledJobState],
    *,
    now: datetime | None = None,
    logger: Any | None = None,
) -> None:
    current = now or _utc_now()
    for job in jobs:
        if not job.enabled:
            continue
        state = states.setdefault(job.name, ScheduledJobState())
        due_at = latest_due_time(job, now=current)
        if due_at is None:
            continue
        due_at_utc = due_at.astimezone(timezone.utc)
        if state.last_scheduled_at is not None and state.last_scheduled_at >= due_at_utc:
            continue
        state.last_scheduled_at = due_at_utc
        state.last_started_at = _utc_now()
        state.last_status = "running"
        state.last_error = None
        if logger is not None:
            logger(f"scheduled job {job.name} triggering {_job_target_label(job)} scheduled_at={due_at_utc.isoformat()}")
        try:
            status_code, response_text = await asyncio.to_thread(_run_job, job)
            state.last_finished_at = _utc_now()
            if 200 <= status_code < 300:
                state.last_status = "succeeded"
                state.success_count += 1
                if logger is not None:
                    logger(f"scheduled job {job.name} succeeded status={status_code}")
            else:
                state.last_status = "failed"
                state.failure_count += 1
                state.last_error = f"HTTP {status_code}: {response_text[:500]}"
                if logger is not None:
                    logger(f"scheduled job {job.name} failed status={status_code}")
        except Exception as exc:
            state.last_finished_at = _utc_now()
            state.last_status = "failed"
            state.failure_count += 1
            state.last_error = str(exc)
            if logger is not None:
                logger(f"scheduled job {job.name} failed error_type={type(exc).__name__}")


def _job_target_label(job: ScheduledHttpJob) -> str:
    # Persist only execution metadata. Commands, URLs and response/error text
    # can contain credentials or private job output; retain them only in the
    # existing execution/state paths, never in the diagnostic logger callback.
    if job.job_type == "command":
        return "type=command"
    return f"type=http method={job.method}"


def _run_job(job: ScheduledHttpJob) -> tuple[int, str]:
    if job.job_type == "command":
        return _run_command(job)
    return _send_http_request(job)


def _run_command(job: ScheduledHttpJob) -> tuple[int, str]:
    try:
        result = subprocess.run(
            job.command,
            cwd=job.cwd or None,
            shell=True,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=job.timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"command timed out after {job.timeout_seconds:.1f}s: {job.command}") from exc
    output = (result.stdout or "").strip()
    return (200 if result.returncode == 0 else 500), output


def _send_http_request(job: ScheduledHttpJob) -> tuple[int, str]:
    data: bytes | None = None
    headers = dict(job.headers)
    if job.method != "GET":
        data = json.dumps(job.body if job.body is not None else {}, ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib_request.Request(job.url, method=job.method, data=data, headers=headers)
    try:
        with urllib_request.urlopen(req, timeout=job.timeout_seconds) as response:
            body = response.read(4096).decode("utf-8", errors="replace")
            return int(getattr(response, "status", 200)), body
    except urllib_error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace")
        return int(exc.code), body
    except (urllib_error.URLError, TimeoutError, socket.timeout) as exc:
        raise RuntimeError(str(exc)) from exc
