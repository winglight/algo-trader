from __future__ import annotations

import argparse
import asyncio
import http.client as http_client
import importlib
import importlib.util
import json
import logging
import re
import hmac
import hashlib
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from ati_shared_sdk.common.market_hours import is_market_open
from ati_shared_sdk.common.license_state import LocalLicenseManager
from ati_shared_sdk.common.runtime_control import DockerRuntimeController
from tools.studio_worker_desired import WorkerDesiredConfig, DesiredActionRevoked, run_pinned_action  # noqa: E402
from tools.service_scheduler import (
    ScheduledHttpJob,
    ScheduledJobState,
    parse_scheduled_jobs,
    restore_job_states,
    run_due_jobs,
)

_LICENSE_BOOTSTRAP_SERVICES = frozenset({"api", "frontend", "service-watchdog"})


COLLECTOR_HEALTH_PATH = "/watchdog/collect/healthz"
DEFAULT_STATE_PATH = "logs/service_watchdog.state.json"
_STATE_FILE_LOCK = threading.RLock()
DISABLED_SCHEDULED_JOB_NAMES = frozenset({"sync_market_data_to_vps"})
DEFAULT_SERVICES = (
    "api|http://127.0.0.1:8000/healthz|./scripts/run/backend.sh restart api;"
    "account|http://127.0.0.1:8100/healthz|./scripts/run/backend.sh restart account;"
    "orders|http://127.0.0.1:8101/healthz|./scripts/run/backend.sh restart orders;"
    "market_data|http://127.0.0.1:8102/healthz|./scripts/run/backend.sh restart market_data;"
    "risk|http://127.0.0.1:8103/healthz|./scripts/run/backend.sh restart risk;"
)
_RETIRED_TRADING_SERVICES = frozenset({"strategy", "strategy-service", "simulation", "simulation-service"})

_LICENSE_SERVICE_NAME_MAP = {
    "audit-service": "audit",
    "market-data": "market_data",
    "broker-runner": "broker_runner",
    "broker-runner-service": "broker_runner",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _env_truthy(value: str | None) -> bool:
    text = (value or "").strip().lower()
    return text in {"1", "true", "yes", "on"}


def _send_json_response(
    handler: BaseHTTPRequestHandler,
    status_code: int,
    payload: Mapping[str, Any],
) -> None:
    """Send a JSON response, tolerating clients that disconnect mid-request."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status_code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
        # A caller can time out or cancel a request after the action completed.
        # The response is no longer deliverable, but this is not a server error.
        return


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value
        return value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
    if isinstance(value, (float, int)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    return None


def _state_path() -> Path:
    override = os.getenv("SERVICE_WATCHDOG_STATE_PATH")
    if override:
        return Path(override).expanduser()
    root = Path(__file__).resolve().parents[1]
    return (root / DEFAULT_STATE_PATH).resolve()


def _collector_queue_path() -> Path:
    override = os.getenv("SERVICE_WATCHDOG_COLLECTOR_QUEUE_PATH")
    if override:
        return Path(override).expanduser()
    root = Path(__file__).resolve().parents[1]
    return (root / "logs/service_watchdog.collector.queue.jsonl").resolve()


def _load_state() -> dict[str, Any]:
    path = _state_path()
    with _STATE_FILE_LOCK:
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text())
        except Exception:
            return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _save_state(payload: Mapping[str, Any]) -> None:
    path = _state_path()
    with _STATE_FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            persisted = dict(payload)
            if "maintenance" not in persisted and path.exists():
                try:
                    previous = json.loads(path.read_text())
                except Exception:
                    previous = None
                if isinstance(previous, Mapping) and isinstance(previous.get("maintenance"), Mapping):
                    persisted["maintenance"] = dict(previous["maintenance"])
            temporary_path.write_text(json.dumps(persisted, ensure_ascii=False, indent=2))
            os.replace(temporary_path, path)
        except Exception:
            try:
                temporary_path.unlink(missing_ok=True)
            except Exception:
                pass


PHASE1_MAINTENANCE_SERVICES = (
    "strategy-spec",
    "risk",
    "account",
    "orders",
    "broker-runner",
)
PHASE1_MAINTENANCE_RELEASE_ORDER = (
    "broker-runner",
    "orders",
    "account",
    "risk",
    "strategy-spec",
)


def _maintenance_payload(*, now: datetime | None = None) -> dict[str, Any] | None:
    raw = _load_state().get("maintenance")
    if not isinstance(raw, Mapping):
        return None
    payload = dict(raw)
    expires_at = _parse_timestamp(payload.get("expires_at"))
    current = now or _utc_now()
    if payload.get("status") == "active" and expires_at is not None and expires_at <= current:
        payload["status"] = "expired_requires_operator"
        payload["expired_at"] = current.isoformat()
        state = _load_state()
        state["maintenance"] = payload
        state["updated_at"] = current.isoformat()
        _save_state(state)
    return payload


def _maintenance_blocks_service(service_name: str) -> bool:
    payload = _maintenance_payload()
    if not payload or payload.get("status") in {None, "inactive", "released"}:
        return False
    services = payload.get("services")
    return isinstance(services, list) and service_name in services


_LOG_LOCK = threading.RLock()
_DIAGNOSTIC_FILE_SINK: Callable[[Path, str], None] | None = None
_LOG_RECENT: dict[str, float] = {}
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUPS = 3
_LOG_WRITE_FAILURE_AT = float("-inf")
_LOG_DETAIL_MAX_BYTES = 32768
_LOG_STDERR_MAX_BYTES = 8192
_LOG_OUTPUT_SCAN_BYTES = 65536
_LOG_MAX_FRAMES = 64
_LOG_MAX_CHAINS = 8
_LOG_MAX_WORKERS = 32


def configure_diagnostic_file_sink(sink: Callable[[Path, str], None] | None) -> None:
    """Configure an embedding application's file sink before starting main.

    Receives the existing path and already serialized/redacted JSON (no newline).
    stdout stays independent. None preserves the standalone legacy file sink.
    The embedding application owns sink resources and must close them on exit.
    """
    if sink is not None and not callable(sink):
        raise TypeError("diagnostic file sink must be callable")
    global _DIAGNOSTIC_FILE_SINK
    with _LOG_LOCK:
        _DIAGNOSTIC_FILE_SINK = sink


def _diagnostic_log_path() -> Path:
    # Both profiles already mount the state directory: /app/logs (Trading)
    # and /logs (Cloud). No source-only helper or new volume is required.
    return _state_path().parent / "service_watchdog" / "service_watchdog.log"


def _redact_log_text(value: str) -> str:
    # Drop whole URLs (including userinfo, paths and query secrets), auth headers,
    # common key/value secrets and long opaque tokens. Never log event payloads.
    value = re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+", "[url]", str(value))
    value = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+", "[auth]", value)
    secret_key = r"(?<![\w.-])[\w.-]{0,80}(?:password|passwd|secret|token|api[_-]?key|authorization|cookie)[\w.-]{0,80}"
    value = re.sub(r"(?i)(" + secret_key + r"[\"']?\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')", r"\1[redacted]", value)
    value = re.sub(r"(?i)(" + secret_key + r"[\"']?\s*[:=]\s*)[^,;\s]+", r"\1[redacted]", value)
    value = re.sub(r"(?i)(--" + secret_key.removeprefix(r"(?<![\w.-])") + r"\s+)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|\S+)", r"\1[redacted]", value)
    value = re.sub(r"\b[A-Za-z0-9_+/=-]{40,}\b", "[opaque]", value)
    return value


def _emit_log(record: Mapping[str, Any]) -> None:
    global _LOG_WRITE_FAILURE_AT
    line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":"))
    # stdout and disk are independent, best-effort sinks; neither failure may
    # escape into service monitoring or recursively invoke the logger.
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        path = _diagnostic_log_path()
        if _DIAGNOSTIC_FILE_SINK is not None:
            _DIAGNOSTIC_FILE_SINK(path, line)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size + len(line.encode("utf-8")) + 1 > _LOG_MAX_BYTES:
            for index in range(_LOG_BACKUPS, 0, -1):
                source = path if index == 1 else Path(f"{path}.{index - 1}")
                destination = Path(f"{path}.{index}")
                if source.exists():
                    source.replace(destination)
        with path.open("a", encoding="utf-8") as output:
            output.write(line + "\n")
            output.flush()
    except Exception as exc:
        now = time.monotonic()
        if now - _LOG_WRITE_FAILURE_AT >= 60:
            _LOG_WRITE_FAILURE_AT = now
            try:
                print(json.dumps({"timestamp": _utc_now().isoformat(), "level": "WARNING",
                    "logger": "service_watchdog", "message": "diagnostic file sink unavailable",
                    "error_type": type(exc).__name__}), flush=True)
            except Exception:
                pass


def _log(message: str, *, level: str = "INFO", key: str | None = None,
         interval: float = 30.0, context: Mapping[str, Any] | None = None) -> None:
    message = str(message).encode("utf-8", errors="replace").decode("utf-8")
    if len(message.encode("utf-8")) > 65536:
        message = "oversized diagnostic message omitted [truncated]"
    message = _redact_log_text(message)
    if level == "INFO" and any(word in message.lower() for word in ("failed", "unhealthy", "unavailable")):
        level = "WARNING"
    # Stable keys suppress changing counters/latencies without hiding a transition.
    key = key or (level + ":" + re.sub(r"\d+(?:\.\d+)?", "#", message))
    with _LOG_LOCK:
        now = time.monotonic()
        previous = _LOG_RECENT.get(key)
        if previous is not None and now - previous < interval:
            return
        if len(_LOG_RECENT) >= 512 and key not in _LOG_RECENT:
            _LOG_RECENT.pop(next(iter(_LOG_RECENT)))
        _LOG_RECENT[key] = now
        record = {"timestamp": _utc_now().isoformat(), "level": level,
                  "logger": "service_watchdog", "message": message}
        if context is not None:
            record["context"] = _safe_log_context(context)
        _emit_log(record)


def _diagnostic_identifier(value: Any, *, filename: bool = False) -> str:
    if not isinstance(value, str):
        return "[omitted]"
    if filename:
        value = value.replace("\\", "/").rsplit("/", 1)[-1]
    # Diagnostic identifiers, never arbitrary repr(), source code or values.
    if len(value) > 128 or not re.fullmatch(r"[\w.<>:-]+", value, flags=re.ASCII):
        return "[omitted]"
    return _redact_log_text(value)


def _exception_details(exc: BaseException) -> dict[str, Any]:
    """Bounded exception topology, without values, source lines or locals."""
    chain: list[dict[str, Any]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    remaining = _LOG_MAX_FRAMES
    truncated = False
    relation = None
    while current is not None and id(current) not in seen and len(chain) < _LOG_MAX_CHAINS:
        seen.add(id(current))
        frames = deque(maxlen=remaining or 1)
        total = 0
        # Walking tb_next does not load source lines or collect frame locals.
        tb = current.__traceback__
        while tb is not None:
            total += 1
            if remaining:
                code = tb.tb_frame.f_code
                frames.append({"file": _diagnostic_identifier(code.co_filename, filename=True),
                               "line": tb.tb_lineno,
                               "function": _diagnostic_identifier(code.co_name)})
            tb = tb.tb_next
        truncated = truncated or total > remaining
        row: dict[str, Any] = {"type": _diagnostic_identifier(type(current).__name__), "stack": list(frames)}
        if relation:
            row["relation"] = relation
        chain.append(row)
        remaining -= len(frames)
        if current.__cause__ is not None:
            current, relation = current.__cause__, "cause"
        elif not current.__suppress_context__:
            current, relation = current.__context__, "context"
        else:
            current = None
    truncated = truncated or current is not None
    result = chain[0]
    if len(chain) > 1:
        result["chain"] = chain[1:]
    result["truncated"] = truncated
    return result


def _safe_exception_context(value: Any, *, remaining: list[int] | None = None,
                            depth: int = 0) -> dict[str, Any]:
    if not isinstance(value, Mapping) or depth >= _LOG_MAX_CHAINS:
        return {}
    if remaining is None:
        remaining = [_LOG_MAX_FRAMES]
    result: dict[str, Any] = {"type": _diagnostic_identifier(value.get("type")), "stack": []}
    if isinstance(value.get("relation"), str) and value["relation"] in {"cause", "context"}:
        result["relation"] = value["relation"]
    stack = value.get("stack")
    if isinstance(stack, list):
        for frame in stack[-remaining[0]:] if remaining[0] else []:
            if isinstance(frame, Mapping) and type(frame.get("line")) is int and 0 <= frame["line"] < 2**31:
                result["stack"].append({"file": _diagnostic_identifier(frame.get("file"), filename=True),
                                        "line": frame["line"],
                                        "function": _diagnostic_identifier(frame.get("function"))})
        result["truncated"] = len(stack) > remaining[0]
        remaining[0] -= len(result["stack"])
    chain = value.get("chain")
    if isinstance(chain, list) and depth == 0:
        result["chain"] = [_safe_exception_context(row, remaining=remaining, depth=index + 1)
                           for index, row in enumerate(chain[:_LOG_MAX_CHAINS - 1])
                           if isinstance(row, Mapping)]
        result["truncated"] = bool(result.get("truncated") or len(chain) >= _LOG_MAX_CHAINS)
    result["truncated"] = bool(result.get("truncated") or value.get("truncated") is True)
    return result


_RECONCILE_COUNT_KEYS = ("already_running", "started", "ready", "recreating", "deferred_active",
                         "preserved_unreachable", "draining")
_POOL_ACTIONS = {"reconcile", "restart", "start", "stop", "scale_down"}
_POOL_STATUSES = {"ALREADY_RUNNING", "READY", "STOPPED", "ABSENT", "DEFERRED_ACTIVE", "PRESERVED_UNREACHABLE"}
_POOL_REASONS = {"stopped_container_restarted", "durable_fence_unavailable", "single_process_unproven",
                 "process_identity_unknown", "activity_unknown", "active_jobs", "maintenance_credentials_unavailable",
                 "maintenance_owner_invalid", "drain_ack_unknown", "accepted_jobs_during_preflight",
                 "container_identity_changed", "container_restarted_before_delete", "desired_config_matches",
                 "idle_worker_updated", "worker_created", "container_absent", "idle_worker_retired", "manager_revoked"}


def _safe_counts(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    return {key: value[key] for key in _RECONCILE_COUNT_KEYS
            if type(value.get(key)) is int and 0 <= value[key] < 2**31}


def _safe_exit_evidence(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    container_id = value.get("containerId")
    if isinstance(container_id, str) and re.fullmatch(r"[0-9a-f]{64}", container_id):
        result["containerId"] = container_id
    if type(value.get("exitCode")) is int and -(2**31) <= value["exitCode"] < 2**31:
        result["exitCode"] = value["exitCode"]
    for key in ("oomKilled", "durableEvidence"):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    if value.get("event") == "worker_exit_evidence_persistence_unavailable":
        result["event"] = value["event"]
    return result


def _safe_pool_result(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = _safe_counts(value)
    if value.get("schemaVersion") == "studio-worker-pool-action.v1":
        result["schemaVersion"] = value["schemaVersion"]
    if isinstance(value.get("action"), str) and value["action"] in _POOL_ACTIONS:
        result["action"] = value["action"]
    if isinstance(value.get("reason"), str) and value["reason"] in _POOL_REASONS:
        result["reason"] = value["reason"]
    for key in ("succeeded", "applied"):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    workers = value.get("workers")
    if isinstance(workers, list):
        result["workers"] = []
        for worker in workers[:_LOG_MAX_WORKERS]:
            if not isinstance(worker, Mapping):
                continue
            row = _safe_exit_evidence(worker)
            if type(worker.get("workerIndex")) is int and 0 <= worker["workerIndex"] < 2**31:
                row["workerIndex"] = worker["workerIndex"]
            if isinstance(worker.get("worker"), str):
                row["worker"] = _diagnostic_identifier(worker["worker"])
            for key, choices in (("status", _POOL_STATUSES), ("action", _POOL_ACTIONS), ("reason", _POOL_REASONS)):
                if isinstance(worker.get(key), str) and worker[key] in choices:
                    row[key] = worker[key]
            if type(worker.get("draining")) is bool:
                row["draining"] = worker["draining"]
            result["workers"].append(row)
        result["workersTruncated"] = len(workers) > _LOG_MAX_WORKERS or value.get("workersTruncated") is True
    return result


def _bounded_output(value: Any) -> tuple[str, bool]:
    if not isinstance(value, (str, bytes)):
        return "", False
    # Work from a bounded tail, and drop a partial first line rather than
    # accidentally exposing the tail of an omitted credential or payload.
    truncated = len(value) > _LOG_OUTPUT_SCAN_BYTES
    value = value[-_LOG_OUTPUT_SCAN_BYTES:]
    if isinstance(value, str):
        value = value.encode("utf-8", errors="replace")
    truncated = truncated or len(value) > _LOG_OUTPUT_SCAN_BYTES
    value = value[-_LOG_OUTPUT_SCAN_BYTES:]
    if truncated:
        value = value.partition(b"\n")[2]
    return value.decode("utf-8", errors="replace"), truncated


_SAFE_ERROR_PHRASES = ("connection refused", "connection reset by peer", "permission denied",
                       "no space left on device", "no such file or directory", "no such container",
                       "cannot connect to the docker daemon", "read timed out", "timed out",
                       "temporary failure in name resolution", "name or service not known",
                       "connection aborted", "broken pipe", "service unavailable")


def _safe_stderr(value: Any) -> tuple[str, bool, bool, list[dict[str, Any]]]:
    text, truncated = _bounded_output(value)
    lines: deque[str] = deque(maxlen=128)
    evidence: list[dict[str, Any]] = []
    redacted = False
    count = 0
    for raw_line in text.splitlines():
        line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw_line).strip()
        if not line:
            continue
        safe_line = ""
        # Never serialize arbitrary stderr JSON, environment, shell commands,
        # exception values or traceback source lines, even after regex redaction.
        if line.startswith("{") and len(line) <= 8192:
            try:
                parsed = json.loads(line)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, Mapping) and parsed.get("event") == "worker_exit_evidence_persistence_unavailable":
                if len(evidence) < _LOG_MAX_WORKERS:
                    evidence.append(_safe_exit_evidence(parsed))
                else:
                    truncated = True
                safe_line = "worker exit evidence persistence unavailable"
        if line in {"Traceback (most recent call last):", "The above exception was the direct cause of the following exception:",
                    "During handling of the above exception, another exception occurred:"}:
            safe_line = line
        frame = re.fullmatch(r'File "([^"\n]+)", line ([0-9]{1,9}), in ([\w.<>]+)', line, flags=re.ASCII)
        if frame:
            safe_line = f'  File "{_diagnostic_identifier(frame[1], filename=True)}", line {frame[2]}, in {_diagnostic_identifier(frame[3])}'
        exception = re.match(r"^((?:[A-Za-z_][A-Za-z0-9_.]{0,119})?(?:Error|Exception|Exit|Interrupt))(?::|$)", line)
        if exception:
            safe_line = _diagnostic_identifier(exception[1]) + ": [exception value omitted]"
        # Only fixed phrases and numeric errno survive an unstructured message.
        # This still distinguishes permission/network/storage failures safely.
        if not raw_line.startswith((" ", "\t")) or exception:
            phrases = [phrase for phrase in _SAFE_ERROR_PHRASES if phrase in line.lower()]
            if phrases:
                safe_line = (safe_line + " ") if safe_line else ""
                safe_line += "; ".join(phrases)
                errno = re.search(r"\[Errno ([0-9]{1,5})\]", line)
                if errno:
                    safe_line += f" [Errno {errno[1]}]"
            http_failure = re.search(r"\bfailed: HTTP ([1-5][0-9]{2})\b", line)
            if http_failure:
                safe_line += (" " if safe_line else "") + f"HTTP request failed (status={http_failure[1]})"
            readiness = re.search(r"\b([A-Za-z0-9_.-]{1,128}) did not become ready within ([0-9]{1,5}(?:\.[0-9]{1,3})?)s\b", line)
            if readiness:
                safe_line += (" " if safe_line else "") + (
                    f"worker {_diagnostic_identifier(readiness[1])} readiness timed out after {readiness[2]}s")
        if safe_line != raw_line:
            redacted = True
        if not safe_line:
            safe_line = "[stderr text omitted]"
        if lines and lines[-1] == safe_line == "[stderr text omitted]":
            continue
        count += 1
        lines.append(safe_line)
    truncated = truncated or count > 128
    while lines and len("\n".join(lines).encode("utf-8")) > _LOG_STDERR_MAX_BYTES:
        lines.popleft()
        truncated = True
    return "\n".join(lines), truncated, redacted, evidence


def _safe_log_context(value: Mapping[str, Any]) -> dict[str, Any]:
    """A schema projection, not a recursive dump of caller-controlled values."""
    result: dict[str, Any] = {}
    for key in ("succeeded", "blocked", "stderrTruncated", "stderrRedacted", "outputTruncated", "timedOut"):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    for key in ("managerReturnCode", "desiredRevision", "desiredCount"):
        if key in value and value[key] is None and key == "managerReturnCode":
            result[key] = None
        elif type(value.get(key)) is int and -(2**31) <= value[key] < 2**31:
            result[key] = value[key]
    if isinstance(value.get("phase"), str) and value["phase"] in {"APPLIED", "PENDING", "FAILED", "UNKNOWN"}:
        result["phase"] = value["phase"]
    if isinstance(value.get("reconcileCounts"), Mapping):
        result["reconcileCounts"] = _safe_counts(value["reconcileCounts"])
    if isinstance(value.get("poolResult"), Mapping):
        result["poolResult"] = _safe_pool_result(value["poolResult"])
    if isinstance(value.get("exception"), Mapping):
        result["exception"] = _safe_exception_context(value["exception"])
    if isinstance(value.get("stderr"), (str, bytes)):
        stderr, truncated, redacted, evidence = _safe_stderr(value["stderr"])
        result.update(stderr=stderr, stderrTruncated=truncated or result.get("stderrTruncated", False),
                      stderrRedacted=redacted or result.get("stderrRedacted", False))
        if evidence:
            result["workerExitEvidence"] = evidence
    # Worst-case exception + workers + stderr must still fit a single record.
    def oversized() -> bool:
        return len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > _LOG_DETAIL_MAX_BYTES

    if oversized():
        result["detailsTruncated"] = True
        workers = result.get("poolResult", {}).get("workers", [])
        while workers and oversized():
            workers.pop()
            result["poolResult"]["workersTruncated"] = True
        evidence = result.get("workerExitEvidence", [])
        while evidence and oversized():
            evidence.pop()
            result["workerExitEvidenceTruncated"] = True
        exception = result.get("exception", {})
        for item in reversed([exception, *exception.get("chain", [])]):
            while item.get("stack") and oversized():
                item["stack"].pop(0)
                item["truncated"] = True
    return result


def _log_exception(message: str, exc: BaseException, *, key: str) -> None:
    details = _exception_details(exc)
    _log(message + ": " + details["type"], level="ERROR", key=key, interval=60,
         context={"exception": details})


class _RegistryDiagnosticHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        # SDK registry messages interpolate arbitrary Redis errors; keep the
        # static event template only. Our observed registrar logs safe stacks.
        if record.exc_info and isinstance(record.exc_info[1], BaseException):
            _log_exception("registry dependency exception", record.exc_info[1],
                           key="registry-exception:" + str(record.msg))
        else:
            _log("registry: " + str(record.msg), level=record.levelname,
                 key="registry-template:" + str(record.msg), interval=60)


def _log_worker_reconcile_result(result: Mapping[str, Any]) -> None:
    stdout, stdout_truncated = _bounded_output(result.get("stdout"))
    stderr, stderr_truncated = _bounded_output(result.get("stderr"))
    output = stdout + "\n" + stderr
    counts = dict.fromkeys(_RECONCILE_COUNT_KEYS, 0)
    for line in output.splitlines():
        for key, suffix in (("already_running", " already running"), ("started", " started"),
                            ("ready", " ready"), ("recreating", "; recreating"),
                            ("deferred_active", "configuration drift deferred while jobs are active"),
                            ("preserved_unreachable", "health probe unavailable; preserving running worker"),
                            ("preserved_unreachable", "activity unknown; preserving running worker")):
            if line.endswith(suffix):
                counts[key] += 1
    pool_result = _safe_pool_result(result.get("pool_result"))
    counts.update(_safe_counts(pool_result))
    succeeded = bool(result.get("succeeded"))
    changes = counts["started"] or counts["recreating"]
    deferred = counts["deferred_active"] or counts["preserved_unreachable"] or counts["draining"]
    status = "failed" if not succeeded else "deferred" if deferred else "changed" if changes else "completed"
    context = {"succeeded": succeeded, "blocked": bool(result.get("blocked")),
               "managerReturnCode": result.get("return_code") if type(result.get("return_code")) is int else None,
               "reconcileCounts": counts, "desiredRevision": result.get("desired_revision"),
               "desiredCount": result.get("desired_count"), "phase": result.get("phase"),
               "stderr": stderr, "stderrTruncated": stderr_truncated,
               "outputTruncated": stdout_truncated or stderr_truncated,
               "poolResult": pool_result, "exception": result.get("exception"),
               "timedOut": result.get("timed_out")}
    _log("worker pool reconcile " + status, context=context,
         level="WARNING" if not succeeded or deferred else "INFO",
         key="worker-reconcile:" + status, interval=60 if status != "completed" else 300)


def _configure_registry_diagnostics() -> None:
    for name in ("ati_shared_sdk.redis_client.service_registry", "ati_shared_sdk.redis_client.manager"):
        logger = logging.getLogger(name)
        if not any(isinstance(handler, _RegistryDiagnosticHandler) for handler in logger.handlers):
            logger.handlers = [_RegistryDiagnosticHandler()]
        logger.setLevel(logging.INFO)
        logger.propagate = False



def _forward_failure_metadata(exc: Exception, *, url: str, timeout: float) -> dict[str, Any]:
    error_type = exc.__class__.__name__
    error_message = str(exc).strip() or error_type
    status_code: int | None = None

    if isinstance(exc, urllib_error.HTTPError):
        status_code = int(getattr(exc, "code", 0) or 0) or None
        reason = getattr(exc, "reason", None)
        reason_text = str(reason).strip() if reason is not None else ""
        error_message = reason_text or error_message
    elif isinstance(exc, urllib_error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            error_type = reason.__class__.__name__
            error_message = str(reason).strip() or error_type
        elif reason is not None:
            error_message = str(reason).strip() or error_message

    message_lower = error_message.lower()
    is_timeout = (
        isinstance(exc, TimeoutError)
        or isinstance(exc, socket.timeout)
        or "timed out" in message_lower
        or message_lower == "timeout"
    )

    if status_code is not None:
        reason = f"POST {url} failed with HTTP {status_code}"
        if error_message and error_message != str(status_code):
            reason = f"{reason}: {error_message}"
    elif is_timeout:
        reason = f"POST {url} timed out after {timeout:.1f}s"
    else:
        reason = f"POST {url} failed: {error_message}"

    return {
        "reason": reason,
        "method": "POST",
        "operation": "forward_audit_events",
        "target_url": url,
        "timeout_seconds": round(max(0.0, float(timeout)), 3),
        "status_code": status_code,
        "error_type": error_type,
        "error_message": error_message,
    }


def _notification_endpoint_from_env(env: Mapping[str, str] | None = None) -> str:
    values = env or os.environ
    explicit = (values.get("SERVICE_WATCHDOG_NOTIFICATION_URL") or "").strip()
    if explicit:
        return explicit
    base = (values.get("API_SERVICE_URL") or "").strip()
    if not base:
        return ""
    return base.rstrip("/") + "/notifications"


def _publish_watchdog_notification(
    *,
    title: str,
    message: str,
    level: str,
    metadata: Mapping[str, Any],
    timeout: float = 3.0,
) -> None:
    url = _notification_endpoint_from_env()
    if not url:
        return
    payload = {
        "title": title,
        "message": message,
        "level": level,
        "category": "system",
        "metadata": dict(metadata),
    }
    request = urllib_request.Request(
        url,
        method="POST",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib_request.urlopen(request, timeout=max(0.2, float(timeout))) as response:
            response.read()
            status_code = int(getattr(response, "status", response.getcode()))
        if status_code >= 400:
            _log(f"notification publish failed status={status_code} url={url}")
    except Exception as exc:
        _log_exception("notification publish failed", exc, key="notification-publish-failed")


async def _publish_watchdog_notification_async(
    *,
    title: str,
    message: str,
    level: str,
    metadata: Mapping[str, Any],
    timeout: float = 3.0,
) -> None:
    await asyncio.to_thread(
        _publish_watchdog_notification,
        title=title,
        message=message,
        level=level,
        metadata=metadata,
        timeout=timeout,
    )


def _normalize_license_service_name(name: str) -> str:
    token = (name or "").strip().lower()
    return _LICENSE_SERVICE_NAME_MAP.get(token, token.replace("-", "_"))


@dataclass(frozen=True)
class ServiceTarget:
    name: str
    health_url: str
    restart_command: str | None = None
    restart_mode: str = "command"
    docker_container: str | None = None
    docker_host: str | None = None
    restart_before_first_healthy: bool = False
    max_failures: int | None = None


@dataclass
class ServiceState:
    failures: int = 0
    first_failure_at: datetime | None = None
    last_checked_at: datetime | None = None
    last_error: str | None = None
    last_status_code: int | None = None
    last_restart_at: datetime | None = None
    restart_count: int = 0
    last_restart_ok: bool | None = None
    last_restart_error: str | None = None
    seen_healthy: bool = False
    first_healthy_at: datetime | None = None
    prehealthy_failures: int = 0
    prehealthy_next_check_at: datetime | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ServiceState":
        return cls(
            failures=max(0, int(payload.get("failures") or 0)),
            first_failure_at=_parse_timestamp(payload.get("first_failure_at")),
            last_checked_at=_parse_timestamp(payload.get("last_checked_at")),
            last_error=(str(payload.get("last_error")) if payload.get("last_error") else None),
            last_status_code=(
                int(payload["last_status_code"])
                if isinstance(payload.get("last_status_code"), (int, float))
                else None
            ),
            last_restart_at=_parse_timestamp(payload.get("last_restart_at")),
            restart_count=max(0, int(payload.get("restart_count") or 0)),
            last_restart_ok=(
                bool(payload.get("last_restart_ok"))
                if payload.get("last_restart_ok") is not None
                else None
            ),
            last_restart_error=(
                str(payload.get("last_restart_error"))
                if payload.get("last_restart_error")
                else None
            ),
            seen_healthy=bool(payload.get("seen_healthy") is True),
            first_healthy_at=_parse_timestamp(payload.get("first_healthy_at")),
            prehealthy_failures=max(0, int(payload.get("prehealthy_failures") or 0)),
            prehealthy_next_check_at=_parse_timestamp(payload.get("prehealthy_next_check_at")),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "failures": self.failures,
            "first_failure_at": self.first_failure_at.isoformat() if self.first_failure_at else None,
            "last_checked_at": self.last_checked_at.isoformat() if self.last_checked_at else None,
            "last_error": self.last_error,
            "last_status_code": self.last_status_code,
            "last_restart_at": self.last_restart_at.isoformat() if self.last_restart_at else None,
            "restart_count": self.restart_count,
            "last_restart_ok": self.last_restart_ok,
            "last_restart_error": self.last_restart_error,
            "seen_healthy": self.seen_healthy,
            "first_healthy_at": self.first_healthy_at.isoformat() if self.first_healthy_at else None,
            "prehealthy_failures": self.prehealthy_failures,
            "prehealthy_next_check_at": (
                self.prehealthy_next_check_at.isoformat() if self.prehealthy_next_check_at else None
            ),
        }


@dataclass(frozen=True)
class HealthResult:
    healthy: bool
    status_code: int | None
    error: str | None
    latency_ms: float | None


@dataclass(frozen=True)
class CollectorConfig:
    enabled: bool
    host: str
    port: int
    max_buffer: int
    flush_batch_size: int
    forward_timeout: float
    audit_service_url: str
    queue_path: str
    auth_token: str | None = None


@dataclass(frozen=True)
class IBGatewayWatchdogConfig:
    enabled: bool
    container: str
    docker_host: str
    restart_timeout: float
    max_uptime_seconds: float
    restart_cooldown_seconds: float
    post_restart_grace_seconds: float
    skip_us_equity_market_hours: bool = True
    readiness_host: str = "ib-gateway"
    readiness_vnc_port: int = 5900
    readiness_api_port: int = 4004
    readiness_timeout_seconds: float = 120.0
    readiness_probe_interval_seconds: float = 5.0
    readiness_probe_timeout_seconds: float = 5.0
    readiness_stable_successes: int = 3
    restart_attempts: int = 2


@dataclass(frozen=True)
class StudioWorkerPoolConfig:
    enabled: bool
    script_path: str
    cwd: str
    timeout: float
    reconcile_interval_seconds: float = 30.0
    min_count: int = 0
    max_count: int = 64
    container_count: int = 4
    container_concurrency: int = 8


def _studio_worker_pool_retry_delay(result: Mapping[str, Any], failures: int) -> float | None:
    """Retry incomplete reconciliation, not a healthy pool or revoked authority."""
    if result.get("blocked") or (result.get("succeeded") is True and result.get("phase") == "APPLIED"):
        return None
    if result.get("succeeded"):
        if result.get("phase") not in {"FAILED", "UNKNOWN", "PENDING"}:
            return None
        # Deferred activity has no lifecycle notification when it reaches idle.
        # Keep only this unfinished reconcile pending; APPLIED cancels retries.
    return min(30.0, 2.0 ** min(max(0, failures), 5))


def _collector_registry_environment() -> dict[str, str]:
    """Select existing shared connection/registry settings for the collector."""
    from ati_shared_sdk.common.env_shared import load_env_file

    try:
        shared = load_env_file(Path(_PROJECT_ROOT) / ".env")
    except (OSError, UnicodeError) as exc:
        _log(f"collector shared connection file unavailable: {type(exc).__name__}")
        shared = {}
    keys = ("REDIS_URL", "SERVICE_DISCOVERY_REGISTRY_KEY", "AUDIT_SERVICE_REGISTRY_KEY")
    return {key: os.environ.get(key, shared.get(key, "")) for key in keys}


def _collector_docker_runtime() -> bool:
    return bool(os.getenv("DOCKER_CONTAINER")) or Path("/.dockerenv").exists()


def _watchdog_registration_identity(host: str, port: int) -> tuple[str, str, str]:
    """Separate watchdog roles without changing the legacy audit collector identity."""
    group = os.getenv("WATCHDOG_SERVICE_GROUP", "algo_trading").strip()
    names = {"cloud": "cloud-service-watchdog", "algo_trading": "algo-trader-service-watchdog"}
    if group not in names:
        raise ValueError("Invalid watchdog service group")
    if _collector_docker_runtime() and host in {"127.0.0.1", "localhost", "0.0.0.0", "::"}:
        host = "cloud-service-watchdog" if group == "cloud" else "service-watchdog"
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    url = (os.getenv("WATCHDOG_SERVICE_REGISTRY_URL") or f"http://{host}:{port}").strip().rstrip("/")
    parsed = urllib_parse.urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.hostname in {"0.0.0.0", "::"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path):
        raise ValueError("Invalid watchdog registration URL")
    _ = parsed.port  # Validate malformed/out-of-range ports without logging the URL.
    return names[group], group, url


class EventCollector:
    """HTTP collector embedded in service watchdog."""

    def __init__(
        self,
        config: CollectorConfig,
        *,
        service_targets: Sequence[ServiceTarget] | None = None,
        restart_timeout: float = 90.0,
        ib_gateway_watchdog: IBGatewayWatchdogConfig | None = None,
        studio_worker_pool: StudioWorkerPoolConfig | None = None,
    ) -> None:
        self._config = config
        self.on_change = None
        self._service_targets = {target.name: target for target in service_targets or []}
        self._restart_timeout = max(1.0, float(restart_timeout))
        self._ib_gateway_watchdog = ib_gateway_watchdog
        self._studio_worker_pool = studio_worker_pool
        self._lock = threading.Lock()
        self._studio_worker_pool_action_lock = threading.Lock()
        try:
            worker_redis_url = _collector_registry_environment().get("REDIS_URL", "")
        except Exception:  # noqa: BLE001 - optional discovery must not prevent watchdog startup
            worker_redis_url = ""
        self._worker_desired = WorkerDesiredConfig(
            worker_redis_url,
            # Desired capacity is subscribed independently of Docker events.
            # Wake the native loop on an accepted/recovered revision instead
            # of reintroducing periodic reconciliation or reading defaults.
            on_change=lambda _item: self.on_change("worker-pool") if self.on_change else None,
        )
        self._queue: deque[dict[str, Any]] = deque()
        self._queue_path = Path(config.queue_path).expanduser()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._discovery_manager: Any = None
        self._audit_discovery: Any = None
        self._audit_resolver: Any = None
        self._registrar: Any = None
        self._watchdog_registrar: Any = None
        self._registration_task: asyncio.Task[None] | None = None
        self._refresh_audit_endpoint = False
        self._registration_status = "not_started"
        self._registration_last_success_at: str | None = None
        self._registration_error_type: str | None = None
        self._forward_status = "idle"

        self._accepted = 0
        self._dropped = 0
        self._request_count = 0
        self._forwarded = 0
        self._forward_failures = 0
        self._forward_failure_events: deque[dict[str, Any]] = deque(maxlen=20)
        self._last_forward_at: str | None = None
        self._restored = 0
        self._last_persist_error: str | None = None

        self._restore_queue_from_disk()

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def audit_endpoint(self) -> str:
        if self._config.audit_service_url:
            return self._config.audit_service_url.rstrip("/") + "/audit/events/ingest"
        return (self._audit_resolver.current() or "") if self._audit_resolver else ""

    def start_discovery(self) -> None:
        """Schedule registration on the watchdog loop without delaying startup."""
        if not self.enabled or self._server is None or self._registration_task is not None:
            return
        self._registration_status = "initializing"
        _configure_registry_diagnostics()
        _log("collector discovery initialization started", key="collector-discovery-start", interval=0)
        try:
            connection = _collector_registry_environment()
            redis_url = connection["REDIS_URL"].strip()
            registry_key = connection["SERVICE_DISCOVERY_REGISTRY_KEY"].strip() or "services:registry"
            audit_registry_key = connection["AUDIT_SERVICE_REGISTRY_KEY"].strip() or registry_key
            if not redis_url:
                self._registration_status = "missing_redis"
                _log("collector discovery unavailable: REDIS_URL is absent", level="WARNING")
                return
            from ati_shared_sdk.common.discovery import (
                RedisServiceDiscovery,
                ServiceEndpointResolver,
            )
            from ati_shared_sdk.common.service_config import resolve_service_base_url
            from ati_shared_sdk.redis_client.manager import RedisClientManager
            from ati_shared_sdk.redis_client.service_registry import (
                ServiceRegistrar,
                ServiceRegistrationConfig,
            )
            from ati_shared_sdk.redis_client.settings import RedisSettings
            from redis import asyncio as redis_asyncio

            # Match the existing environment generator's Docker/native address
            # convention. Bind addresses must never be advertised as 0.0.0.0.
            host = self._config.host
            if _collector_docker_runtime() and host in {"127.0.0.1", "localhost", "0.0.0.0"}:
                host = "service-watchdog"
            if host in {"0.0.0.0", "::"}:
                host = "127.0.0.1"
            port = self._server.server_address[1]
            base_url = resolve_service_base_url(None, "http", host, port)
            timeout = self.forward_timeout
            manager = RedisClientManager(
                RedisSettings(retry_retries=1),
                client_factory=lambda _kwargs: redis_asyncio.from_url(
                    redis_url, socket_timeout=timeout, socket_connect_timeout=timeout,
                ),
            )
            self._discovery_manager = manager
            self._audit_discovery = RedisServiceDiscovery(manager, registry_key=audit_registry_key)
            self._audit_resolver = ServiceEndpointResolver(
                None, "audit", resolver=self._discover_audit_endpoint, refresh_interval=5.0,
                retain_last_known=False,
            )
            owner = self

            class ObservedRegistrar(ServiceRegistrar):
                async def _write_registration(self) -> None:
                    try:
                        await super()._write_registration()
                    except Exception as exc:
                        owner._registration_status = "failed"
                        owner._registration_error_type = type(exc).__name__
                        _log_exception("collector registry write failed", exc,
                                       key="collector-registry-write-failed")
                        raise
                    recovered = owner._registration_status != "registered"
                    owner._registration_status = "registered"
                    owner._registration_error_type = None
                    owner._registration_last_success_at = _utc_now().isoformat()
                    if recovered:
                        _log("collector registration confirmed; heartbeat active", key="collector-registered", interval=0)

            self._registrar = ObservedRegistrar(
                manager,
                ServiceRegistrationConfig(
                    name="audit-collector", url=base_url, registry_key=registry_key,
                    metadata={
                        "health_path": COLLECTOR_HEALTH_PATH,
                        "config": {"rest": {"base_url": base_url}},
                        "audit_collector": {
                            "version": 1,
                            "events_path": "/watchdog/collect/events",
                            "stats_path": "/watchdog/collect/stats",
                            "health_path": COLLECTOR_HEALTH_PATH,
                        },
                    },
                    heartbeat_interval=5.0,
                ),
                retry_attempts=1,
            )
            try:
                watchdog_name, watchdog_group, watchdog_url = _watchdog_registration_identity(self._config.host, port)
                self._watchdog_registrar = ServiceRegistrar(
                    manager,
                    ServiceRegistrationConfig(
                        name=watchdog_name, url=watchdog_url, registry_key=registry_key,
                        metadata={
                            "health_path": COLLECTOR_HEALTH_PATH,
                            "config": {"rest": {"base_url": watchdog_url}},
                            "watchdog": {"version": 1, "group": watchdog_group,
                                         "inventory_path": "/watchdog/containers"},
                        },
                        heartbeat_interval=5.0,
                    ), retry_attempts=1,
                )
            except ValueError as exc:
                # Bad role/endpoint must not stop audit forwarding or publish an unsafe URL.
                _log_exception("watchdog registration configuration invalid", exc,
                               key="watchdog-registration-invalid")
            self._registration_task = asyncio.create_task(self._register_collector())
        except Exception as exc:  # noqa: BLE001 - audit must not stop watchdog
            self._registration_status = "initialization_failed"
            self._registration_error_type = type(exc).__name__
            _log_exception("collector discovery initialization failed", exc, key="collector-discovery-failed")

    async def _register_collector(self) -> None:
        # ServiceRegistrar retries initial failure in its heartbeat loop. Each
        # attempt is bounded by the Redis connection/command timeouts above.
        try:
            await self._registrar.start()
            if self._watchdog_registrar is not None:
                await self._watchdog_registrar.start()
        except Exception as exc:  # noqa: BLE001 - audit must not stop watchdog
            self._registration_status = "failed"
            self._registration_error_type = type(exc).__name__
            _log_exception("collector registration task failed", exc, key="collector-registration-task-failed")

    async def _discover_audit_endpoint(self, name: str) -> Any:
        from ati_shared_sdk.common.audit_discovery import resolve_audit_endpoint

        instance = await self._audit_discovery.get_service(name)
        return resolve_audit_endpoint(instance, "audit_ingest", "events_path")

    async def resolve_audit_endpoint(self) -> str:
        if self._config.audit_service_url or self._audit_resolver is None:
            return self.audit_endpoint
        force = self._refresh_audit_endpoint
        self._refresh_audit_endpoint = False
        try:
            return await asyncio.wait_for(
                self._audit_resolver.refresh(force=force), timeout=self.forward_timeout,
            ) or ""
        except Exception:  # noqa: BLE001 - discovery outages must not stop watchdog
            return ""

    async def stop_discovery(self) -> None:
        task, self._registration_task = self._registration_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        registrar, self._registrar = self._registrar, None
        watchdog_registrar, self._watchdog_registrar = self._watchdog_registrar, None
        manager, self._discovery_manager = self._discovery_manager, None
        try:
            async def stop_registration(registered_service: Any) -> None:
                if registered_service is not None:
                    try:
                        await asyncio.wait_for(registered_service.stop(), timeout=self.forward_timeout + 1.0)
                    except Exception as exc:  # noqa: BLE001 - clean up both independent registrations
                        _log_exception("collector deregistration failed", exc, key="collector-deregister-failed")
            await asyncio.gather(stop_registration(watchdog_registrar), stop_registration(registrar))
        except Exception as exc:  # noqa: BLE001 - audit must not stop watchdog
            _log_exception("collector deregistration failed", exc, key="collector-deregister-failed")
        finally:
            if manager is not None:
                try:
                    await asyncio.wait_for(manager.close(), timeout=self.forward_timeout + 1.0)
                except Exception as exc:  # noqa: BLE001 - audit must not stop watchdog
                    _log_exception("collector discovery cleanup failed", exc, key="collector-cleanup-failed")
            self._audit_discovery = None
            self._audit_resolver = None
            self._registration_status = "stopped"
            _log("collector discovery stopped", key="collector-discovery-stopped", interval=0)

    @property
    def auth_token(self) -> str | None:
        return self._config.auth_token

    @property
    def flush_batch_size(self) -> int:
        return self._config.flush_batch_size

    @property
    def forward_timeout(self) -> float:
        return self._config.forward_timeout

    @property
    def maintenance_token(self) -> str:
        return (os.getenv("SERVICE_WATCHDOG_MAINTENANCE_TOKEN") or "").strip()

    def start(self) -> None:
        if not self._config.enabled or self._server is not None:
            return

        collector = self

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, status_code: int, payload: Mapping[str, Any]) -> None:
                _send_json_response(self, status_code, payload)

            def _read_json_body(self) -> Any:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    content_length = int(raw_len)
                except ValueError:
                    content_length = 0
                if content_length <= 0:
                    return None
                data = self.rfile.read(content_length)
                if not data:
                    return None
                try:
                    return json.loads(data.decode("utf-8"))
                except Exception:
                    return None

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/watchdog/actions/ib-gateway/account-mode":
                    expected = str(os.getenv("BROKER_RUNNER_ADMIN_TOKEN") or "")
                    supplied = str(self.headers.get("X-Broker-Admin-Token") or "")
                    if not expected or not hmac.compare_digest(expected, supplied):
                        self._send_json(401, {"detail": "IB account mode authentication required"})
                        return
                    config = collector._ib_gateway_watchdog
                    path = str(os.getenv("SERVICE_WATCHDOG_IB_MODE_COMPOSE_PATH") or "")
                    available = bool(config and config.enabled and path and Path(path).is_file())
                    self._send_json(200, {"available": available})
                    return
                if self.path == "/watchdog/containers":
                    self._send_json(200, _container_inventory())
                    return
                if self.path == COLLECTOR_HEALTH_PATH:
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "collector_enabled": collector.enabled,
                            "audit_ingest_url": collector.audit_endpoint,
                            "timestamp": _utc_now().isoformat(),
                        },
                    )
                    return
                if self.path == "/watchdog/collect/stats":
                    self._send_json(200, collector.stats())
                    return
                if self.path == "/watchdog/actions/maintenance/status":
                    if not collector._maintenance_authorized(self.headers):
                        self._send_json(401, {"detail": "invalid maintenance token"})
                        return
                    self._send_json(200, collector._maintenance_status())
                    return
                self._send_json(404, {"detail": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path in {
                    "/watchdog/actions/maintenance/acquire",
                    "/watchdog/actions/maintenance/release",
                }:
                    if not collector._maintenance_authorized(self.headers):
                        self._send_json(401, {"detail": "invalid maintenance token"})
                        return
                    payload = self._read_json_body()
                    if not isinstance(payload, Mapping):
                        self._send_json(400, {"detail": "JSON object required"})
                        return
                    if self.path.endswith("/acquire"):
                        result = collector._acquire_maintenance(payload)
                    else:
                        result = collector._release_maintenance(payload)
                    status_code = 200 if result.get("succeeded") else 409 if result.get("blocked") else 400
                    self._send_json(status_code, result)
                    return
                if self.path == "/watchdog/actions/ib-gateway/account-mode":
                    expected = str(os.getenv("BROKER_RUNNER_ADMIN_TOKEN") or "")
                    supplied = str(self.headers.get("X-Broker-Admin-Token") or "")
                    if not expected or not hmac.compare_digest(expected, supplied):
                        self._send_json(401, {"detail": "IB account mode authentication required"})
                        return
                    payload = self._read_json_body()
                    config = collector._ib_gateway_watchdog
                    if config is None or not config.enabled:
                        self._send_json(503, {"detail": "IB Gateway control unavailable"})
                        return
                    try:
                        from tools.ib_account_mode import apply_gateway_mode
                        if not isinstance(payload, Mapping) or set(payload) != {"mode", "operation_id"}:
                            raise ValueError("Only mode and operation_id are accepted")
                        result = asyncio.run(apply_gateway_mode(config, payload["mode"], payload["operation_id"]))
                        self._send_json(200, result)
                    except Exception:
                        # Docker errors can include configuration. Never expose them.
                        self._send_json(409, {"detail": {"code": "ib_gateway_mode_failed", "message": "Gateway mode change failed; verify operation recovery status"}})
                    return
                if self.path in {
                    "/watchdog/actions/ib-gateway/start",
                    "/watchdog/actions/ib-gateway/stop",
                    "/watchdog/actions/ib-gateway/restart",
                }:
                    watchdog_config = collector._ib_gateway_watchdog
                    if watchdog_config is None or not watchdog_config.enabled:
                        self._send_json(
                            503,
                            {"detail": "ib gateway watchdog disabled"},
                        )
                        return
                    action = self.path.rsplit("/", 1)[-1]
                    payload = self._read_json_body()
                    reason = "watchdog_api_request"
                    source = "watchdog_api"
                    if isinstance(payload, Mapping):
                        raw_reason = str(payload.get("reason") or "").strip()
                        raw_source = str(payload.get("source") or "").strip()
                        if raw_reason:
                            reason = raw_reason
                        if raw_source:
                            source = raw_source
                    if action == "restart":
                        completion = payload.get("completion", "readiness") if isinstance(payload, Mapping) else "readiness"
                        if completion not in ("readiness", "container"):
                            self._send_json(400, {"detail": "Unsupported IB restart completion mode"})
                            return
                        result = asyncio.run(
                            _restart_ib_gateway(
                                watchdog_config,
                                reason=reason,
                                source=source,
                                completion=completion,
                            )
                        )
                    else:
                        result = asyncio.run(
                            collector._ib_gateway_action(
                                watchdog_config,
                                action=action,
                                reason=reason,
                                source=source,
                            )
                        )
                    status_code = 200 if result.get("succeeded") else 409 if result.get("blocked") else 503
                    self._send_json(status_code, result)
                    return
                if self.path in {
                    "/watchdog/actions/studio-worker-pool/reconcile",
                    "/watchdog/actions/studio-worker-pool/restart",
                }:
                    watchdog_config = collector._studio_worker_pool
                    if watchdog_config is None or not watchdog_config.enabled:
                        self._send_json(
                            503,
                            {"detail": "studio worker pool watchdog disabled"},
                        )
                        return
                    payload = self._read_json_body()
                    action = self.path.rsplit("/", 1)[-1]
                    result = collector._run_studio_worker_pool_action(
                        watchdog_config,
                        payload,
                        action=action,
                    )
                    status_code = 200 if result.get("succeeded") else 400 if result.get("blocked") else 503
                    self._send_json(status_code, result)
                    return
                if self.path == "/watchdog/actions/services/restart-all":
                    payload = self._read_json_body()
                    reason, source = collector._extract_reason_source(
                        payload,
                        default_reason="watchdog_restart_all_request",
                        default_source="watchdog_api",
                    )
                    results = [
                        collector._restart_service_target(target, reason=reason, source=source)
                        for target in collector._service_targets.values()
                    ]
                    succeeded = all(bool(item.get("succeeded")) for item in results) if results else False
                    self._send_json(
                        200 if succeeded else 207,
                        {
                            "succeeded": succeeded,
                            "status": "completed" if succeeded else "failed",
                            "results": results,
                        },
                    )
                    return
                if self.path.startswith("/watchdog/actions/services/") and self.path.endswith("/restart"):
                    encoded_name = self.path[len("/watchdog/actions/services/") : -len("/restart")]
                    service_name = urllib_parse.unquote(encoded_name.strip("/"))
                    payload = self._read_json_body()
                    reason, source = collector._extract_reason_source(
                        payload,
                        default_reason="watchdog_api_request",
                        default_source="watchdog_api",
                    )
                    target = collector._service_targets.get(service_name)
                    if target is None:
                        self._send_json(404, {"detail": f"service '{service_name}' is not configured"})
                        return
                    result = collector._restart_service_target(
                        target,
                        reason=reason,
                        source=source,
                    )
                    status_code = 200 if result.get("succeeded") else 409 if result.get("blocked") else 503
                    self._send_json(status_code, result)
                    return
                if self.path != "/watchdog/collect/events":
                    self._send_json(404, {"detail": "not found"})
                    return
                payload = self._read_json_body()
                events = collector._extract_events(payload)
                accepted, dropped = collector.enqueue_many(events)
                self._send_json(
                    200,
                    {
                        "accepted": accepted,
                        "dropped": dropped,
                        "queued": collector.queue_size(),
                    },
                )

            def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover
                # Keep watchdog output concise.
                return

        self._server = ThreadingHTTPServer((self._config.host, self._config.port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="service-watchdog-collector",
            daemon=True,
        )
        self._thread.start()
        _log(
            f"collector started at http://{self._config.host}:{self._config.port} "
            f"(max_buffer={self._config.max_buffer}, batch={self._config.flush_batch_size})"
        )

    def stop(self) -> None:
        self._worker_desired.stop()
        server = self._server
        self._server = None
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=1.0)

    def _extract_events(self, payload: Any) -> list[dict[str, Any]]:
        if payload is None:
            return []
        if isinstance(payload, Mapping):
            if isinstance(payload.get("events"), Sequence) and not isinstance(
                payload.get("events"), (str, bytes, bytearray)
            ):
                events = payload.get("events") or []
                return [dict(item) for item in events if isinstance(item, Mapping)]
            # Allow single object body for convenience.
            return [dict(payload)]
        if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
            return [dict(item) for item in payload if isinstance(item, Mapping)]
        return []

    def _maintenance_authorized(self, headers: Mapping[str, Any]) -> bool:
        expected = self.maintenance_token
        if not expected:
            return False
        supplied = str(headers.get("X-Watchdog-Maintenance-Token") or "").strip()
        if not supplied:
            authorization = str(headers.get("Authorization") or "").strip()
            if authorization.lower().startswith("bearer "):
                supplied = authorization[7:].strip()
        return bool(supplied) and hmac.compare_digest(expected, supplied)

    def _maintenance_status(self) -> dict[str, Any]:
        payload = _maintenance_payload()
        if payload is None:
            return {"status": "inactive", "active": False}
        return {**payload, "active": payload.get("status") == "active"}

    def _record_maintenance_event(self, event: str, payload: Mapping[str, Any]) -> None:
        safe_payload = {
            key: value
            for key, value in payload.items()
            if key not in {"schema_verification_token"}
        }
        self.enqueue_many(
            [
                {
                    "event_type": "service_watchdog.maintenance",
                    "event_name": event,
                    "severity": "warning",
                    "payload": safe_payload,
                    "occurred_at": _utc_now().isoformat(),
                }
            ]
        )
        _publish_watchdog_notification(
            title="交易服务维护窗口",
            message=f"watchdog maintenance {event}: {safe_payload.get('reset_run_id', 'unknown')}",
            level="warning",
            metadata={"event": event, **safe_payload},
        )

    def _validated_maintenance_request(self, payload: Mapping[str, Any]) -> tuple[str, str, list[str], int]:
        allowed_keys = {"reason", "reset_run_id", "services", "ttl_seconds"}
        unexpected = sorted(set(payload) - allowed_keys)
        if unexpected:
            raise ValueError(f"unsupported fields: {', '.join(unexpected)}")
        reason = str(payload.get("reason") or "").strip()
        reset_run_id = str(payload.get("reset_run_id") or "").strip()
        raw_services = payload.get("services")
        if not reason or not reset_run_id:
            raise ValueError("reason and reset_run_id are required")
        if not isinstance(raw_services, list) or any(not isinstance(item, str) for item in raw_services):
            raise ValueError("services must be a string list")
        services = list(dict.fromkeys(item.strip() for item in raw_services if item.strip()))
        if tuple(services) != PHASE1_MAINTENANCE_SERVICES:
            raise ValueError("services must match the Phase 1 maintenance set and order")
        missing = [name for name in services if name not in self._service_targets]
        if missing:
            raise ValueError(f"services are not configured in watchdog: {', '.join(missing)}")
        try:
            ttl_seconds = int(payload.get("ttl_seconds") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("ttl_seconds must be an integer") from exc
        if ttl_seconds < 60 or ttl_seconds > 86400:
            raise ValueError("ttl_seconds must be between 60 and 86400")
        return reason, reset_run_id, services, ttl_seconds

    def _acquire_maintenance(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            reason, reset_run_id, services, ttl_seconds = self._validated_maintenance_request(payload)
        except ValueError as exc:
            return {"succeeded": False, "blocked": False, "detail": str(exc)}
        current = _maintenance_payload()
        if current and current.get("status") in {"active", "expired_requires_operator"}:
            return {"succeeded": False, "blocked": True, "detail": "maintenance lease already exists", **current}
        non_docker = [name for name in services if not self._service_targets[name].docker_container]
        if non_docker:
            return {
                "succeeded": False,
                "blocked": True,
                "detail": f"maintenance stop requires watchdog-managed containers: {', '.join(non_docker)}",
            }
        try:
            preflight = self._maintenance_preflight()
        except Exception as exc:
            return {
                "succeeded": False,
                "blocked": True,
                "detail": f"maintenance preflight failed closed: {exc}",
            }
        now = _utc_now()
        lease = {
            "status": "active",
            "reason": reason,
            "reset_run_id": reset_run_id,
            "services": services,
            "acquired_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
            "stopped_services": [],
            "preflight": preflight,
        }
        state = _load_state()
        state["maintenance"] = lease
        state["updated_at"] = now.isoformat()
        _save_state(state)
        stopped: list[str] = []
        for name in services:
            target = self._service_targets[name]
            controller = DockerRuntimeController(host=target.docker_host or "", timeout=self._restart_timeout)
            try:
                result = asyncio.run(controller.container_action(target.docker_container or "", "stop"))
            except Exception as exc:
                result = {"succeeded": False, "detail": str(exc)}
            if not result.get("succeeded"):
                lease["status"] = "acquire_failed_requires_operator"
                lease["failed_service"] = name
                lease["detail"] = str(result.get("detail") or "stop failed")
                lease["stopped_services"] = stopped
                state = _load_state()
                state["maintenance"] = lease
                state["updated_at"] = _utc_now().isoformat()
                _save_state(state)
                self._record_maintenance_event("acquire_failed", lease)
                return {"succeeded": False, "blocked": True, **lease}
            stopped.append(name)
            lease["stopped_services"] = list(stopped)
            state = _load_state()
            state["maintenance"] = lease
            state["updated_at"] = _utc_now().isoformat()
            _save_state(state)
        self._record_maintenance_event("acquired", lease)
        return {"succeeded": True, "blocked": False, **lease}

    def _maintenance_get_json(self, service_name: str, path: str) -> Any:
        target = self._service_targets[service_name]
        health_url = target.health_url.rstrip("/")
        base_url = health_url[: -len("/healthz")] if health_url.endswith("/healthz") else health_url
        request = urllib_request.Request(f"{base_url}{path}", method="GET")
        with urllib_request.urlopen(request, timeout=min(self._restart_timeout, 10.0)) as response:
            status_code = int(getattr(response, "status", response.getcode()))
            body = response.read()
        if status_code != 200:
            raise RuntimeError(f"{service_name}{path} returned HTTP {status_code}")
        try:
            return json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise RuntimeError(f"{service_name}{path} returned invalid JSON") from exc

    @staticmethod
    def _payload_items(payload: Any, *keys: str) -> list[Any]:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, Mapping):
            for key in keys:
                value = payload.get(key)
                if isinstance(value, list):
                    return value
        raise RuntimeError("preflight response does not contain an item list")

    def _maintenance_preflight(self) -> dict[str, Any]:
        open_orders = self._payload_items(
            self._maintenance_get_json("broker-runner", "/broker/orders/open"),
            "items",
            "orders",
        )
        broker_positions = self._payload_items(
            self._maintenance_get_json("broker-runner", "/broker/account/positions"),
            "items",
            "positions",
        )
        local_positions = self._payload_items(
            self._maintenance_get_json("account", "/positions"),
            "items",
            "positions",
        )
        orders_evidence: dict[str, Any] = {"source": "orders_api"}
        try:
            local_orders_payload = self._maintenance_get_json(
                "orders",
                "/orders?status=PendingSubmit&status=Submitted&status=PreSubmitted&page_size=1",
            )
            local_order_count = (
                int(local_orders_payload.get("total") or 0)
                if isinstance(local_orders_payload, Mapping)
                else -1
            )
        except Exception as exc:
            if not _env_truthy(
                os.getenv("SERVICE_WATCHDOG_PHASE1_OFFLINE_ORDERS_PREFLIGHT")
            ):
                raise
            orders_evidence = self._maintenance_offline_orders_preflight(exc)
            local_order_count = int(orders_evidence["active_orders"])
        deployments = self._payload_items(
            self._maintenance_get_json("strategy-spec", "/spec/deployments"),
            "items",
            "deployments",
        )
        running_deployments = [
            item
            for item in deployments
            if isinstance(item, Mapping) and str(item.get("status") or "").strip().lower() == "running"
        ]
        nonzero_positions = [
            item
            for item in [*broker_positions, *local_positions]
            if isinstance(item, Mapping)
            and abs(float(item.get("position") or item.get("quantity") or 0)) > 1e-12
        ]
        blockers = {
            "broker_open_orders": len(open_orders),
            "local_active_orders": local_order_count,
            "nonzero_positions": len(nonzero_positions),
            "running_spec_deployments": len(running_deployments),
        }
        if any(value != 0 for value in blockers.values()):
            raise RuntimeError("unsafe trading state: " + json.dumps(blockers, sort_keys=True))
        return {
            "verified_at": _utc_now().isoformat(),
            **blockers,
            "orders_evidence": orders_evidence,
        }

    def _maintenance_offline_orders_preflight(self, api_error: Exception) -> dict[str, Any]:
        """Recover Phase 1 preflight after Orders was stopped before lease acquisition.

        This path is deliberately narrower than a general fallback: an explicit
        deployment flag is required, watchdog must stop/confirm the configured
        Orders container, and the database must still be the complete Phase 0
        legacy schema with zero active orders.
        """

        target = self._service_targets["orders"]
        if not target.docker_container:
            raise RuntimeError("offline Orders preflight requires a watchdog-managed container")
        controller = DockerRuntimeController(
            host=target.docker_host or "",
            timeout=self._restart_timeout,
        )
        status_before = asyncio.run(controller.fetch_container_status(target.docker_container))
        if not status_before.get("exists"):
            raise RuntimeError("offline Orders preflight requires the configured container to exist")
        if status_before.get("running") is True:
            stop_result = asyncio.run(
                controller.container_action(target.docker_container, "stop")
            )
            if not stop_result.get("succeeded"):
                raise RuntimeError(
                    "watchdog could not stop Orders for offline preflight: "
                    + str(stop_result.get("detail") or "unknown error")
                )
        status_after = asyncio.run(controller.fetch_container_status(target.docker_container))
        if status_after.get("running") is not False:
            raise RuntimeError("Orders container is not confirmed stopped for offline preflight")

        dsn = (os.getenv("MARIADB_URL") or "").strip()
        if not dsn:
            raise RuntimeError("MARIADB_URL is required for offline Orders preflight")

        async def _query() -> tuple[int, set[str], set[str]]:
            from ati_shared_sdk.database import DatabaseSettings, create_async_engine

            engine = create_async_engine(DatabaseSettings(dsn=dsn))
            try:
                session_factory = engine.session_factory()
                async with session_factory() as session:
                    columns_result = await session.execute(
                        "SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ('orders', 'order_fills')"
                    )
                    order_columns: set[str] = set()
                    fill_columns: set[str] = set()
                    for table_name, column_name in columns_result.fetchall():
                        if str(table_name) == "orders":
                            order_columns.add(str(column_name))
                        elif str(table_name) == "order_fills":
                            fill_columns.add(str(column_name))
                    count_result = await session.execute(
                        "SELECT COUNT(*) FROM orders "
                        "WHERE status IN ('PendingSubmit', 'Submitted', 'PreSubmitted')"
                    )
                    row = count_result.fetchone()
                    if row is None:
                        raise RuntimeError("active Orders count query returned no row")
                    return int(row[0]), order_columns, fill_columns
            finally:
                await engine.dispose()

        active_orders, order_columns, fill_columns = asyncio.run(_query())
        required_old_orders = {"ib_order_id", "ib_perm_id", "ib_open_close"}
        required_old_fills = {"exec_id"}
        forbidden_new_orders = {
            "adapter_id",
            "adapter_order_id",
            "adapter_order_ref",
            "adapter_metadata",
        }
        forbidden_new_fills = {
            "adapter_id",
            "adapter_execution_id",
            "adapter_metadata",
        }
        if not required_old_orders.issubset(order_columns) or not required_old_fills.issubset(
            fill_columns
        ):
            raise RuntimeError("offline Orders preflight requires the complete Phase 0 schema")
        if forbidden_new_orders.intersection(order_columns) or forbidden_new_fills.intersection(
            fill_columns
        ):
            raise RuntimeError("offline Orders preflight rejects mixed or Phase 1 schema")
        if active_orders != 0:
            raise RuntimeError(f"unsafe trading state: local_active_orders={active_orders}")
        return {
            "source": "offline_mariadb_recovery",
            "approved_scope": "phase1_orders_only",
            "api_error_type": type(api_error).__name__,
            "container": target.docker_container,
            "container_status_before": status_before.get("status"),
            "container_status_after": status_after.get("status"),
            "schema_state": "phase0_legacy",
            "active_orders": active_orders,
            "verified_at": _utc_now().isoformat(),
        }

    def _release_maintenance(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        unexpected = sorted(set(payload) - {"reset_run_id", "schema_verification_token"})
        if unexpected:
            return {"succeeded": False, "blocked": False, "detail": f"unsupported fields: {', '.join(unexpected)}"}
        current = _maintenance_payload()
        if not current or current.get("status") not in {"active", "expired_requires_operator", "release_failed_requires_operator"}:
            return {"succeeded": False, "blocked": True, "detail": "no releasable maintenance lease"}
        reset_run_id = str(payload.get("reset_run_id") or "").strip()
        verification_token = str(payload.get("schema_verification_token") or "").strip()
        if reset_run_id != current.get("reset_run_id") or not verification_token:
            return {"succeeded": False, "blocked": True, "detail": "matching reset_run_id and schema_verification_token are required"}
        expected_token = hmac.new(
            self.maintenance_token.encode("utf-8"),
            f"phase1-schema-verified:{reset_run_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_token, verification_token):
            return {"succeeded": False, "blocked": True, "detail": "schema verification token mismatch"}
        current["status"] = "releasing"
        current["restored_services"] = []
        state = _load_state()
        state["maintenance"] = current
        _save_state(state)
        for name in PHASE1_MAINTENANCE_RELEASE_ORDER:
            target = self._service_targets[name]
            result = self._restart_service_target(
                target,
                reason=f"phase1_schema_verified:{reset_run_id}",
                source="maintenance_release",
                ignore_maintenance=True,
            )
            if not result.get("succeeded"):
                current["status"] = "release_failed_requires_operator"
                current["failed_service"] = name
                current["detail"] = result.get("detail")
                state = _load_state()
                state["maintenance"] = current
                _save_state(state)
                self._record_maintenance_event("release_failed", current)
                return {"succeeded": False, "blocked": True, **current}
            current["restored_services"].append(name)
        current["status"] = "released"
        current["released_at"] = _utc_now().isoformat()
        state = _load_state()
        state["maintenance"] = current
        state["updated_at"] = current["released_at"]
        _save_state(state)
        self._record_maintenance_event("released", current)
        return {"succeeded": True, "blocked": False, **current}

    @staticmethod
    def _extract_reason_source(
        payload: Any,
        *,
        default_reason: str,
        default_source: str,
    ) -> tuple[str, str]:
        reason = default_reason
        source = default_source
        if isinstance(payload, Mapping):
            raw_reason = str(payload.get("reason") or "").strip()
            raw_source = str(payload.get("source") or "").strip()
            if raw_reason:
                reason = raw_reason
            if raw_source:
                source = raw_source
        return reason, source

    async def _ib_gateway_action(
        self,
        config: IBGatewayWatchdogConfig,
        *,
        action: str,
        reason: str,
        source: str,
    ) -> dict[str, Any]:
        if action not in {"start", "stop"}:
            return {
                "container": config.container,
                "action": action,
                "succeeded": False,
                "detail": f"unsupported ib gateway action: {action}",
            }
        controller = DockerRuntimeController(
            host=config.docker_host,
            timeout=config.restart_timeout,
        )
        result = await controller.container_action(config.container, action)
        result["reason"] = reason
        result["source"] = source
        return result

    def _restart_service_target(
        self,
        target: ServiceTarget,
        *,
        reason: str,
        source: str,
        ignore_maintenance: bool = False,
    ) -> dict[str, Any]:
        started = time.monotonic()
        if not ignore_maintenance and _maintenance_blocks_service(target.name):
            ok, error = False, "restart blocked: maintenance lease is active"
            blocked = True
        elif not _license_allows_target_restart(target):
            ok, error = False, "restart blocked: license binding is inactive"
            blocked = True
        else:
            restart_fn = _restart_service_unchecked if ignore_maintenance else _restart_service
            ok, error = restart_fn(target, timeout=self._restart_timeout)
            blocked = False
        duration_ms = (time.monotonic() - started) * 1000
        mode = _normalize_restart_mode(target.restart_mode) or "auto"
        status_code = 200 if ok else 503
        detail = "重启执行成功" if ok else (error or "重启失败")
        command: list[str]
        if mode == "docker" or (mode == "auto" and target.docker_container):
            command = ["watchdog", "docker", "restart", target.docker_container or ""]
        else:
            command = ["watchdog", "command", target.restart_command or ""]
        return {
            "service": target.name,
            "status": "completed" if ok else "failed",
            "succeeded": ok,
            "blocked": blocked,
            "mode": mode,
            "detail": detail,
            "command": command,
            "return_code": 0 if ok else 1,
            "stdout": "",
            "stderr": "" if ok else detail,
            "duration_ms": duration_ms,
            "status_code": status_code,
            "reason": reason,
            "source": source,
        }

    def _reconcile_studio_worker_pool(
        self,
        config: StudioWorkerPoolConfig,
        payload: Any,
    ) -> dict[str, Any]:
        return self._run_studio_worker_pool_action(config, payload, action="reconcile")

    def reconcile_studio_worker_pool_from_config(self) -> dict[str, Any]:
        config = self._studio_worker_pool
        if config is None or not config.enabled:
            return {
                "succeeded": False,
                "blocked": True,
                "detail": "studio worker pool watchdog disabled",
            }
        return self._reconcile_studio_worker_pool(
            config, {"reason": "watchdog_source_changed", "source": "service-watchdog"})

    def start_worker_desired_config(self) -> None:
        if self._studio_worker_pool and self._studio_worker_pool.enabled:
            self._worker_desired.start()


    def _restart_studio_worker_pool(
        self,
        config: StudioWorkerPoolConfig,
        payload: Any,
    ) -> dict[str, Any]:
        return self._run_studio_worker_pool_action(config, payload, action="restart")

    def _run_studio_worker_pool_action(
        self,
        config: StudioWorkerPoolConfig,
        payload: Any,
        *,
        action: str,
    ) -> dict[str, Any]:
        with self._studio_worker_pool_action_lock:
            return self._run_studio_worker_pool_action_locked(
                config,
                payload,
                action=action,
            )

    def _run_studio_worker_pool_action_locked(
        self,
        config: StudioWorkerPoolConfig,
        payload: Any,
        *,
        action: str,
    ) -> dict[str, Any]:
        if action not in {"reconcile", "restart"}:
            raise ValueError(f"unsupported studio worker pool action: {action}")
        request_payload = payload if isinstance(payload, Mapping) else {}
        snapshot = self._worker_desired.snapshot()
        if snapshot is None:
            return {"succeeded": False, "blocked": True, "phase": "UNKNOWN",
                    "detail": "Persisted worker desired configuration is unavailable; pool was not changed"}
        desired = snapshot["config"]
        revision = snapshot["revision"]
        if request_payload.get("desiredRevision", revision) != revision or any(
                key in request_payload and request_payload[key] != desired[key] for key in desired):
            return {"succeeded": False, "blocked": True, "phase": "PENDING",
                    "desired_revision": revision, "detail": "Worker desired revision changed; refresh configuration"}
        desired_count = desired["containerCount"] if desired["enabled"] and desired["poolEnabled"] else 0
        container_concurrency = desired["containerConcurrency"]
        if not config.min_count <= desired_count <= config.max_count:
            return {"succeeded": False, "blocked": True, "phase": "PENDING", "desired_revision": revision,
                    "detail": "Persisted desired capacity exceeds watchdog safety limits; pool was not changed"}
        reason = str(request_payload.get("reason") or f"studio_worker_pool_{action}").strip()
        source = str(request_payload.get("source") or "watchdog_api").strip()

        script = Path(config.script_path).expanduser()
        if not script.exists():
            return {
                "succeeded": False,
                "blocked": True,
                "detail": f"studio worker pool script not found: {script}",
                "reason": reason,
                "source": source,
            }
        command = [str(script), action, str(desired_count)]
        env = os.environ.copy()
        env["STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT"] = str(desired_count)
        env["STRATEGY_STUDIO_WORKER_MAINTENANCE_OWNER_TOKEN"] = uuid.uuid4().hex
        env["STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY"] = str(container_concurrency)
        env["STRATEGY_STUDIO_WORKFLOW_CONTRACT_VERSION"] = str(
            request_payload.get("workflowContractVersion") or ""
        ).strip()
        started = time.monotonic()
        try:
            completed = run_pinned_action(
                self._worker_desired, revision, command,
                cwd=config.cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=config.timeout,
                close_fds=True,
            )
        except DesiredActionRevoked as exc:
            observed = {"desiredRevision": revision, "phase": "UNKNOWN", "config": dict(desired),
                        "initializationId": snapshot["initializationId"],
                        "initializationSeedHash": snapshot["initializationSeedHash"],
                        "verifiedAt": _utc_now().isoformat(),
                        "detail": str(exc), "source": "service-watchdog"}
            try:
                self._worker_desired.record_applied(observed)
            except Exception:
                pass
            return {"succeeded": False, "blocked": True, "phase": "UNKNOWN", "desired_revision": revision,
                    "detail": str(exc), "stdout": exc.stdout, "stderr": exc.stderr,
                    "exception": _exception_details(exc),
                    "desired_count": desired_count, "container_concurrency": container_concurrency}
        except subprocess.TimeoutExpired as exc:
            duration_ms = (time.monotonic() - started) * 1000
            result = {
                "succeeded": False,
                "blocked": False,
                "detail": f"studio worker pool {action} timeout>{config.timeout:.1f}s",
                "command": command,
                "return_code": None,
                "timed_out": True,
                "exception": _exception_details(exc),
                "stdout": exc.stdout or "",
                "stderr": exc.stderr or "",
                "duration_ms": duration_ms,
                "desired_count": desired_count,
                "container_concurrency": container_concurrency,
                "reason": reason,
                "source": source,
            }
            try:
                self._worker_desired.record_applied({"desiredRevision": revision, "phase": "UNKNOWN",
                    "config": dict(desired), "initializationId": snapshot["initializationId"],
                    "initializationSeedHash": snapshot["initializationSeedHash"],
                    "verifiedAt": _utc_now().isoformat(), "source": "service-watchdog"})
            except Exception:
                pass
            result.update(phase="UNKNOWN", desired_revision=revision)
            return result
        duration_ms = (time.monotonic() - started) * 1000
        ok = completed.returncode == 0
        detail = f"studio worker pool {action} completed" if ok else f"studio worker pool {action} failed"
        result = {
            "succeeded": ok,
            "blocked": False,
            "detail": detail,
            "command": command,
            "return_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "duration_ms": duration_ms,
            "desired_count": desired_count,
            "desired_revision": revision,
            "container_concurrency": container_concurrency,
            "reason": reason,
            "source": source,
        }

        report = None
        for line in completed.stdout.splitlines():
            if line.startswith("worker_pool_result="):
                try:
                    report = json.loads(line.partition("=")[2])
                except ValueError:
                    pass
        applied = bool(ok and isinstance(report, dict)
                       and report.get("schemaVersion") == "studio-worker-pool-action.v1"
                       and report.get("action") == action and report.get("succeeded") is True
                       and report.get("applied") is True
                       and all(type(report.get(key)) is int and report[key] == 0
                               for key in ("deferred_active", "preserved_unreachable", "draining")))
        result["phase"] = "APPLIED" if applied else "PENDING" if ok else "FAILED"
        result["pool_result"] = report
        observed = {"desiredRevision": revision, "phase": result["phase"],
                    "config": dict(desired), "poolResult": report,
                    "succeeded": ok, "source": "service-watchdog",
                    "initializationId": snapshot["initializationId"],
                    "initializationSeedHash": snapshot["initializationSeedHash"],
                    "verifiedAt": _utc_now().isoformat()}
        try:
            self._worker_desired.record_applied(observed)
        except Exception:
            result["phase"] = "UNKNOWN"
            result["detail"] = "Pool action finished; application acknowledgement could not be persisted"
        return result

    def enqueue_many(self, events: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
        accepted = 0
        dropped = 0
        with self._lock:
            self._request_count += 1
            for event in events:
                normalised = self._normalise_event(event)
                if normalised is None:
                    dropped += 1
                    self._dropped += 1
                    continue
                if len(self._queue) >= self._config.max_buffer:
                    dropped += 1
                    self._dropped += 1
                    continue
                self._queue.append(normalised)
                accepted += 1
                self._accepted += 1
            self._persist_queue_locked()
        if accepted and self.on_change is not None:
            self.on_change("audit")
        return accepted, dropped

    def requeue_front(self, events: Sequence[Mapping[str, Any]]) -> None:
        if not events:
            return
        with self._lock:
            for event in reversed(list(events)):
                if len(self._queue) >= self._config.max_buffer:
                    self._dropped += 1
                    continue
                self._queue.appendleft(dict(event))
            self._persist_queue_locked()

    def queue_size(self) -> int:
        with self._lock:
            return len(self._queue)

    def dequeue_batch(self, batch_size: int) -> list[dict[str, Any]]:
        size = max(1, int(batch_size))
        with self._lock:
            drained: list[dict[str, Any]] = []
            while self._queue and len(drained) < size:
                drained.append(self._queue.popleft())
            if drained:
                self._persist_queue_locked()
            return drained

    def mark_forward_success(self, count: int) -> None:
        with self._lock:
            self._forwarded += max(0, int(count))
            self._last_forward_at = _utc_now().isoformat()

    def mark_forward_failure(
        self,
        *,
        reason: str | None = None,
        batch_size: int = 0,
        sample_events: Sequence[Mapping[str, Any]] | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        sample_payload: list[dict[str, Any]] = []
        for item in sample_events or []:
            event_name = str(item.get("event_name") or "").strip() or "watchdog.event"
            service = str(item.get("service") or "").strip() or "unknown"
            stage = str(item.get("stage") or "").strip() or "infra"
            route = None
            params = item.get("params")
            if isinstance(params, Mapping):
                route_value = params.get("route")
                if isinstance(route_value, str) and route_value.strip():
                    route = route_value.strip()
            sample_payload.append(
                {
                    "event_id": str(item.get("event_id") or "").strip() or None,
                    "event_name": event_name,
                    "service": service,
                    "stage": stage,
                    "route": route,
                }
            )
            if len(sample_payload) >= 5:
                break
        failure_payload: dict[str, Any] = {
            "at": _utc_now().isoformat(),
            "reason": reason,
            "batch_size": max(0, int(batch_size)),
            "sample_events": sample_payload,
        }
        for key, value in (details or {}).items():
            if value is not None:
                failure_payload[str(key)] = value
        with self._lock:
            self._forward_failures += 1
            self._forward_failure_events.append(failure_payload)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "registration_status": self._registration_status,
                "registration_last_success_at": self._registration_last_success_at,
                "registration_error_type": self._registration_error_type,
                "forward_status": self._forward_status,
                "queue_size": len(self._queue),
                "request_count": self._request_count,
                "accepted": self._accepted,
                "dropped": self._dropped,
                "forwarded": self._forwarded,
                "forward_failures": self._forward_failures,
                "last_forward_at": self._last_forward_at,
                "restored": self._restored,
                "queue_path": str(self._queue_path),
                "last_persist_error": self._last_persist_error,
                "audit_ingest_url": self.audit_endpoint,
                "recent_forward_failures": list(self._forward_failure_events),
            }

    def _restore_queue_from_disk(self) -> None:
        path = self._queue_path
        if not path.exists():
            return
        restored = 0
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except Exception:
                    continue
                if not isinstance(payload, Mapping):
                    continue
                event = self._normalise_event(payload)
                if event is None:
                    continue
                if len(self._queue) >= self._config.max_buffer:
                    self._dropped += 1
                    break
                self._queue.append(event)
                restored += 1
        except Exception as exc:
            self._last_persist_error = str(exc)
            return
        self._restored = restored

    def _persist_queue_locked(self) -> None:
        try:
            self._queue_path.parent.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(item, ensure_ascii=False) for item in self._queue]
            content = "\n".join(lines)
            if content:
                content += "\n"
            self._queue_path.write_text(content, encoding="utf-8")
            self._last_persist_error = None
        except Exception as exc:
            self._last_persist_error = str(exc)

    @staticmethod
    def _normalise_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
        event_name = str(event.get("event_name") or "").strip()
        if not event_name:
            event_name = "watchdog.event"
        service = str(event.get("service") or "").strip() or "unknown"
        stage = str(event.get("stage") or "").strip() or "infra"

        event_id = str(event.get("event_id") or "").strip() or str(uuid.uuid4())
        event_time = str(event.get("event_time") or "").strip() or _utc_now().isoformat()
        level = str(event.get("level") or "").strip().lower() or "info"

        params_value = event.get("params")
        if isinstance(params_value, Mapping):
            params = dict(params_value)
        else:
            params = {}

        symbols_value = event.get("symbols")
        if isinstance(symbols_value, Sequence) and not isinstance(
            symbols_value, (str, bytes, bytearray)
        ):
            symbols = [str(item) for item in symbols_value if str(item).strip()]
        else:
            symbols = []

        return {
            "event_id": event_id,
            "event_name": event_name,
            "event_time": event_time,
            "service": service,
            "stage": stage,
            "level": level,
            "correlation_id": event.get("correlation_id"),
            "upstream_event_id": event.get("upstream_event_id"),
            "strategy_id": event.get("strategy_id"),
            "symbols": symbols,
            "client_id": event.get("client_id"),
            "session_id": event.get("session_id"),
            "params": params,
        }


def _normalise_collector_url(url: str | None) -> str:
    text = (url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    return text.rstrip("/")


def _build_collector_config_from_env(env: Mapping[str, str]) -> CollectorConfig:
    enabled = _env_truthy(env.get("SERVICE_WATCHDOG_COLLECTOR_ENABLED"))
    host = (env.get("SERVICE_WATCHDOG_COLLECTOR_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    port_raw = env.get("SERVICE_WATCHDOG_COLLECTOR_PORT") or "8110"
    max_buffer_raw = env.get("SERVICE_WATCHDOG_COLLECTOR_MAX_BUFFER") or "20000"
    batch_raw = env.get("SERVICE_WATCHDOG_COLLECTOR_FLUSH_BATCH_SIZE") or "500"
    timeout_raw = env.get("SERVICE_WATCHDOG_COLLECTOR_FORWARD_TIMEOUT") or "3.0"

    try:
        port = max(1, int(port_raw))
    except ValueError:
        port = 8110
    try:
        max_buffer = max(100, int(max_buffer_raw))
    except ValueError:
        max_buffer = 20000
    try:
        flush_batch_size = max(1, int(batch_raw))
    except ValueError:
        flush_batch_size = 500
    try:
        forward_timeout = max(0.2, float(timeout_raw))
    except ValueError:
        forward_timeout = 3.0

    audit_service_url = _normalise_collector_url(
        env.get("AUDIT_SERVICE_URL") or env.get("SERVICE_WATCHDOG_AUDIT_URL")
    )
    queue_path = (env.get("SERVICE_WATCHDOG_COLLECTOR_QUEUE_PATH") or "").strip()
    if not queue_path:
        queue_path = str(_collector_queue_path())
    auth_token = (env.get("AUDIT_COLLECTOR_TOKEN") or "").strip() or None
    return CollectorConfig(
        enabled=enabled,
        host=host,
        port=port,
        max_buffer=max_buffer,
        flush_batch_size=flush_batch_size,
        forward_timeout=forward_timeout,
        audit_service_url=audit_service_url,
        queue_path=queue_path,
        auth_token=auth_token,
    )


def _build_ib_gateway_watchdog_config_from_env(
    env: Mapping[str, str],
    *,
    default_restart_timeout: float,
) -> IBGatewayWatchdogConfig:
    enabled = _env_truthy(env.get("SERVICE_WATCHDOG_IB_GATEWAY_ENABLED"))
    container = (env.get("SERVICE_WATCHDOG_IB_GATEWAY_CONTAINER") or "ib-gateway").strip()
    docker_host = (
        env.get("SERVICE_WATCHDOG_IB_GATEWAY_DOCKER_HOST") or "unix:///var/run/docker.sock"
    ).strip() or "unix:///var/run/docker.sock"

    def _parse_float(name: str, default: float) -> float:
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            return max(0.0, float(raw))
        except ValueError:
            return default

    def _parse_int(name: str, default: int) -> int:
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    return IBGatewayWatchdogConfig(
        enabled=enabled and bool(container),
        container=container,
        docker_host=docker_host,
        restart_timeout=max(1.0, _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_RESTART_TIMEOUT", default_restart_timeout)),
        max_uptime_seconds=max(0.0, _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_MAX_UPTIME_SECONDS", 0.0)),
        restart_cooldown_seconds=max(
            0.0, _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_RESTART_COOLDOWN_SECONDS", 0.0)
        ),
        post_restart_grace_seconds=max(
            0.0, _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_POST_RESTART_GRACE_SECONDS", 120.0)
        ),
        skip_us_equity_market_hours=_env_truthy(
            env.get("SERVICE_WATCHDOG_IB_GATEWAY_SKIP_US_EQUITY_MARKET_HOURS") or "1"
        ),
        readiness_host=(
            env.get("SERVICE_WATCHDOG_IB_GATEWAY_READINESS_HOST") or container
        ).strip(),
        readiness_vnc_port=max(
            1, _parse_int("SERVICE_WATCHDOG_IB_GATEWAY_VNC_PORT", 5900)
        ),
        readiness_api_port=max(
            1, _parse_int("SERVICE_WATCHDOG_IB_GATEWAY_API_PORT", 4004)
        ),
        readiness_timeout_seconds=max(
            10.0,
            _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_READINESS_TIMEOUT_SECONDS", 120.0),
        ),
        readiness_probe_interval_seconds=max(
            0.2,
            _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_READINESS_INTERVAL_SECONDS", 5.0),
        ),
        readiness_probe_timeout_seconds=max(
            0.2,
            _parse_float("SERVICE_WATCHDOG_IB_GATEWAY_READINESS_PROBE_TIMEOUT_SECONDS", 5.0),
        ),
        readiness_stable_successes=max(
            1, _parse_int("SERVICE_WATCHDOG_IB_GATEWAY_READINESS_STABLE_SUCCESSES", 3)
        ),
        restart_attempts=max(
            1, _parse_int("SERVICE_WATCHDOG_IB_GATEWAY_RESTART_ATTEMPTS", 2)
        ),
    )


def _build_studio_worker_pool_config_from_env(env: Mapping[str, str]) -> StudioWorkerPoolConfig:
    root = Path(__file__).resolve().parents[1]
    script_path = (
        env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_SCRIPT")
        or str(root / "cloud/scripts/run_studio_worker_pool.sh")
    )
    cwd = env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_CWD") or str(root)
    return StudioWorkerPoolConfig(
        enabled=_env_truthy(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_ENABLED")),
        script_path=script_path,
        cwd=cwd,
        timeout=max(
            1.0,
            float(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_TIMEOUT_SECONDS", "120")),
        ),
        reconcile_interval_seconds=max(
            1.0,
            float(
                env.get(
                    "SERVICE_WATCHDOG_STUDIO_WORKER_POOL_RECONCILE_INTERVAL_SECONDS",
                    "30",
                )
            ),
        ),
        min_count=max(0, int(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_MIN_COUNT", "0"))),
        max_count=max(1, int(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_MAX_COUNT", "64"))),
        container_count=max(0, int(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_CONTAINER_COUNT", "4"))),
        container_concurrency=max(
            1,
            int(env.get("SERVICE_WATCHDOG_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY", "8")),
        ),
    )


def _us_equity_market_open(now: datetime | None = None) -> bool:
    moment = now or _utc_now()
    return is_market_open(
        moment,
        symbol="SPY",
        exchange="SMART",
        sec_type="STK",
    )


def _format_duration(seconds: float) -> str:
    remaining = max(0, int(round(seconds)))
    hours, remainder = divmod(remaining, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _next_us_equity_market_closed_at(now: datetime | None = None) -> datetime | None:
    moment = now or _utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    if not _us_equity_market_open(moment):
        return moment

    cursor = moment
    # The regular session is at most 6.5h. Scan by minute to keep the logic
    # aligned with ati_shared_sdk.common.market_hours, including holidays and early closes.
    for _ in range(24 * 60):
        cursor += timedelta(minutes=1)
        if not _us_equity_market_open(cursor):
            return cursor
    return None


def _ib_gateway_restart_allowed(
    config: IBGatewayWatchdogConfig,
    *,
    reason: str | None = None,
    source: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str | None, datetime | None]:
    if not config.enabled:
        return False, "ib gateway watchdog disabled", None
    restart_reason = (reason or "").strip()
    restart_source = (source or "").strip()
    maintenance_restart = (
        restart_reason.startswith("uptime_exceeded:")
        and (not restart_source or restart_source == "service-watchdog")
    )
    if (
        config.skip_us_equity_market_hours
        and maintenance_restart
        and _us_equity_market_open(now)
    ):
        return False, "us_equity_market_open", _next_us_equity_market_closed_at(now)
    return True, None, None


async def _wait_for_ib_gateway_ready(
    config: IBGatewayWatchdogConfig,
    controller: DockerRuntimeController,
) -> dict[str, Any]:
    from src.server.dependency_events import wait_for_dependency
    from ati_shared_sdk.common.change_signals import ChangeSignals
    import httpx
    client = None
    signals = None
    redis_url = str(os.getenv("REDIS_URL") or "").strip()
    if redis_url:
        from redis import asyncio as redis_asyncio
        client = redis_asyncio.from_url(redis_url, decode_responses=True, socket_timeout=None)
        async def get_client(): return client
        from types import SimpleNamespace
        signals = ChangeSignals(SimpleNamespace(get_client=get_client))
    attempts = 0
    async def read():
        nonlocal attempts
        attempts += 1
        base = os.getenv("BROKER_RUNNER_URL", "http://broker-runner:8110").rstrip("/")
        async with httpx.AsyncClient(timeout=config.readiness_probe_timeout_seconds) as http:
            response = await http.get(base+"/readyz")
            response.raise_for_status()
            return response.json()
    try:
        await wait_for_dependency(read, lambda value: isinstance(value, dict) and
            value.get("status") == "ready" and bool((value.get("connection") or {}).get("connected")),
            signals=signals, services={"broker-runner"}, timeout=config.readiness_timeout_seconds)
        return {"ready": True, "attempts": attempts, "detail": "Own Runner reported ready"}
    except TimeoutError:
        return {"ready": False, "attempts": attempts, "detail": "Runner readiness awaits a real source change"}
    finally:
        if client is not None:
            await client.aclose()


async def _restart_ib_gateway_container(
    config: IBGatewayWatchdogConfig,
    controller: DockerRuntimeController,
) -> dict[str, Any]:
    """A single Docker restart, verified independently of broker login/readiness.

    Never repeat a mutation after a timeout or a missing acknowledgement. Docker
    may already have restarted the container even when the response was lost.
    """
    result: dict[str, Any] = {
        "container": config.container, "action": "restart", "succeeded": False,
        "restart_attempts": 0, "completion": "container",
    }
    async def run() -> dict[str, Any]:
        before = await controller.fetch_container_status(config.container)
        before_started = _parse_timestamp(before.get("started_at"))
        if not before.get("exists") or before_started is None:
            return {**result, "detail": "Container start time unavailable; restart was not sent"}
        result["restart_attempts"] = 1
        receipt = dict(await controller.container_action(config.container, "restart"))
        result.update(receipt)
        # A 304 means no action, not a completed restart.
        if receipt.get("succeeded") is not True or receipt.get("status_code") not in {200, 204}:
            return {**result, "succeeded": False,
                    "detail": "Docker did not confirm the restart; inspect status before retrying"}
        after = await controller.fetch_container_status(config.container)
        after_started = _parse_timestamp(after.get("started_at"))
        verified = (after.get("exists") is True and after.get("running") is True
                    and after_started is not None and after_started > before_started)
        return {**result, "succeeded": verified,
                "verification": {"kind": "container_restart", "verified": verified,
                                 "beforeStartedAt": before.get("started_at"),
                                 "afterStartedAt": after.get("started_at")},
                "detail": ("IB Gateway container restart verified; broker login and API readiness are not yet confirmed"
                           if verified else "Container restart was not verified; inspect status before retrying")}
    try:
        # Keep the complete operation below the Platform/Gateway request budget.
        return await asyncio.wait_for(run(), timeout=90.0)
    except Exception:
        return {**result, "succeeded": False,
                "detail": ("IB Gateway restart outcome is unknown; inspect status before retrying"
                           if result["restart_attempts"] else "Container inspection failed; restart was not sent")}


async def _restart_ib_gateway(
    config: IBGatewayWatchdogConfig,
    *,
    reason: str,
    source: str = "service-watchdog",
    completion: str = "readiness",
) -> dict[str, Any]:
    now = _utc_now()
    allowed, blocked_reason, retry_at = _ib_gateway_restart_allowed(
        config,
        reason=reason,
        source=source,
        now=now,
    )
    if not allowed:
        retry_after_seconds = None
        retry_after_text = None
        if retry_at is not None:
            retry_after_seconds = max(0.0, (retry_at - now).total_seconds()) + 60.0
            retry_at = now + timedelta(seconds=retry_after_seconds)
            retry_after_text = _format_duration(retry_after_seconds)
        detail = "美股开市期间禁止自动重启 IB Gateway"
        if retry_after_text:
            detail = f"{detail}，预计 {retry_after_text} 后重试"
        result = {
            "container": config.container,
            "action": "restart",
            "succeeded": False,
            "blocked": True,
            "reason": blocked_reason,
            "detail": detail,
        }
        if retry_after_seconds is not None and retry_at is not None:
            result["retry_after_seconds"] = round(retry_after_seconds, 3)
            result["retry_at"] = retry_at.isoformat()
        await _publish_watchdog_notification_async(
            title="IB Gateway 重启被阻止",
            message=(
                f"IB Gateway 自动重启被阻止。原因：{blocked_reason}"
                + (f"，预计 {retry_after_text} 后重试" if retry_after_text else "")
            ),
            level="warning",
            metadata={
                "service": "ib_gateway",
                "action": "restart",
                "status": "blocked",
                "reason": blocked_reason,
                "requested_reason": reason,
                "source": source,
                "container": config.container,
                "timestamp": now.isoformat(),
                "retry_after_seconds": round(retry_after_seconds, 3)
                if retry_after_seconds is not None
                else None,
                "retry_at": retry_at.isoformat() if retry_at is not None else None,
                "localized_content": {
                    "zh": {
                        "title": "IB Gateway 重启被阻止",
                        "message": (
                            f"IB Gateway 自动重启被阻止。原因：{blocked_reason}"
                            + (f"，预计 {retry_after_text} 后重试" if retry_after_text else "")
                        ),
                    },
                    "en": {
                        "title": "IB Gateway Restart Blocked",
                        "message": (
                            f"The automatic IB Gateway restart was blocked. Reason: {blocked_reason}"
                            + (f". Retry expected in {retry_after_text}" if retry_after_text else "")
                        ),
                    },
                },
            },
        )
        return result

    controller = DockerRuntimeController(host=config.docker_host, timeout=config.restart_timeout)
    if completion == "container":
        result = await _restart_ib_gateway_container(config, controller)
    else:
        # Preserve the automatic watchdog's existing readiness semantics.
        result = dict(await controller.container_action(config.container, "restart"))
        if result.get("succeeded"):
            readiness = await _wait_for_ib_gateway_ready(config, controller)
            result["succeeded"] = bool(readiness.get("ready"))
            result["detail"] = str(readiness.get("detail") or "Runner readiness is pending")
            result["readiness"] = readiness
        result["restart_attempts"] = 1
    result["reason"] = reason
    succeeded = bool(result.get("succeeded"))
    detail = str(result.get("detail") or "")
    status_text = "已完成" if succeeded else "未完成"
    status_text_en = "completed" if succeeded else "failed"
    message_en = f"The IB Gateway restart {status_text_en}. Reason: {reason}"
    if detail and not succeeded:
        message_en = f"{message_en}. Details: {detail}"
    await _publish_watchdog_notification_async(
        title="IB Gateway 重启通知",
        message=(
            f"IB Gateway 重启{status_text}。"
            f"原因：{reason}"
            + (f"。详情：{detail}" if detail and not succeeded else "")
        ),
        level="info" if succeeded else "warning",
        metadata={
            "service": "ib_gateway",
            "action": "restart",
            "status": "succeeded" if succeeded else "failed",
            "reason": reason,
            "source": source,
            "container": config.container,
            "detail": detail if detail and not succeeded else None,
            "timestamp": _utc_now().isoformat(),
            "localized_content": {
                "zh": {
                    "title": "IB Gateway 重启通知",
                    "message": (
                        f"IB Gateway 重启{status_text}。原因：{reason}"
                        + (f"。详情：{detail}" if detail and not succeeded else "")
                    ),
                },
                "en": {"title": "IB Gateway Restart Notification", "message": message_en},
            },
        },
    )
    return result


async def _run_ib_gateway_watchdog_once(
    config: IBGatewayWatchdogConfig,
    *,
    last_restart_at: datetime | None,
    next_attempt_at: datetime | None = None,
) -> dict[str, Any] | None:
    if not config.enabled or config.max_uptime_seconds <= 0:
        return None
    now = _utc_now()
    if next_attempt_at is not None and now < next_attempt_at:
        return None

    controller = DockerRuntimeController(
        host=config.docker_host,
        timeout=config.restart_timeout,
    )
    status = await controller.fetch_container_status(config.container)
    if not status.get("exists"):
        return {
            "action": "inspect",
            "succeeded": False,
            "reason": "container_not_found",
            "detail": f"IB Gateway container '{config.container}' not found",
        }
    if status.get("running") is False:
        return None

    started_at = await controller.fetch_container_started_at(config.container)
    if started_at is None:
        return None
    uptime_seconds = max(0.0, (now - started_at).total_seconds())
    if uptime_seconds < config.max_uptime_seconds:
        return None
    if last_restart_at is not None and config.restart_cooldown_seconds > 0:
        elapsed = max(0.0, (now - last_restart_at).total_seconds())
        if elapsed < config.restart_cooldown_seconds:
            return {
                "action": "restart",
                "succeeded": False,
                "blocked": True,
                "reason": "cooldown",
                "detail": f"IB Gateway restart cooldown active ({config.restart_cooldown_seconds - elapsed:.1f}s remaining)",
            }
    result = await _restart_ib_gateway(
        config,
        reason=f"uptime_exceeded:{int(uptime_seconds)}",
    )
    result["uptime_seconds"] = round(uptime_seconds, 3)
    return result


async def _flush_collector_events(collector: EventCollector) -> bool:
    events = collector.dequeue_batch(collector.flush_batch_size)
    if not events:
        return True

    url = await collector.resolve_audit_endpoint()
    if not url:
        collector._forward_status = "ingest_unavailable"
        _log("collector ingest discovery unavailable; queued events retained", level="WARNING", key="collector-ingest-unavailable", interval=60)
        collector.mark_forward_failure(
            reason="audit ingest endpoint is unavailable through service discovery",
            batch_size=len(events),
            sample_events=events,
            details={"operation": "forward_audit_events"},
        )
        collector.requeue_front(events)
        return False
    token = collector.auth_token
    timeout = collector.forward_timeout
    payload = {"events": events}

    def _forward() -> None:
        request = urllib_request.Request(
            url,
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
        )
        with urllib_request.urlopen(request, timeout=timeout) as response:
            status_code = getattr(response, "status", response.getcode())
            response.read()
        if int(status_code) >= 400:
            raise RuntimeError(f"audit ingest status={status_code}")

    try:
        await asyncio.to_thread(_forward)
        collector.mark_forward_success(len(events))
        if collector._forward_status != "forwarding":
            _log("collector forwarding recovered; events delivered", key="collector-forwarding", interval=0)
        collector._forward_status = "forwarding"
        return True
    except Exception as exc:
        collector._refresh_audit_endpoint = True
        failure_details = _forward_failure_metadata(exc, url=url, timeout=timeout)
        collector.mark_forward_failure(
            reason=str(failure_details.get("reason") or str(exc)),
            batch_size=len(events),
            sample_events=events,
            details=failure_details,
        )
        collector.requeue_front(events)
        collector._forward_status = "forward_failed"
        _log_exception("collector forward failed; queued events retained", exc, key="collector-forward-failed")
    return False


def _restore_states(
    states_payload: Any,
    *,
    reset_failures: bool = True,
) -> tuple[dict[str, ServiceState], int]:
    states: dict[str, ServiceState] = {}
    reset_count = 0
    if not isinstance(states_payload, Mapping):
        return states, reset_count

    for name, payload in states_payload.items():
        if not isinstance(name, str) or not isinstance(payload, Mapping):
            continue
        state = ServiceState.from_payload(payload)
        if reset_failures:
            # Do not inherit cooldown windows across watchdog process restarts.
            state.last_restart_at = None
            state.first_failure_at = None
            # Healthy history should be from current watchdog lifecycle.
            state.seen_healthy = False
            state.first_healthy_at = None
            state.prehealthy_failures = 0
            state.prehealthy_next_check_at = None
        if reset_failures and state.failures > 0:
            # Failures are only meaningful for one watchdog process lifetime.
            state.failures = 0
            state.first_failure_at = None
            state.last_checked_at = None
            state.last_error = None
            state.last_status_code = None
            reset_count += 1
        states[name] = state
    return states, reset_count


def _normalize_restart_mode(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip().lower()
    if not text:
        return None
    if text in {"docker", "container", "docker_api", "docker-remote", "docker-compose"}:
        return "docker"
    if text in {"command", "shell", "local", "script", "process"}:
        return "command"
    if text in {"auto", "default", "detect"}:
        return "auto"
    if text in {"disabled", "off", "none"}:
        return "disabled"
    return text


def _parse_metadata(text: str | None) -> dict[str, str]:
    metadata: dict[str, str] = {}
    raw = (text or "").strip()
    if not raw:
        return metadata
    for token in raw.split(","):
        key, sep, value = token.partition("=")
        if not sep:
            continue
        normalized_key = key.strip().lower().replace("-", "_")
        normalized_value = value.strip()
        if normalized_key and normalized_value:
            metadata[normalized_key] = normalized_value
    return metadata


def _parse_services(raw: str | None) -> list[ServiceTarget]:
    text = (raw or "").strip()
    if not text:
        text = DEFAULT_SERVICES
    restart_before_first_healthy_names = {
        item.strip()
        for item in str(os.getenv("SERVICE_WATCHDOG_RESTART_BEFORE_FIRST_HEALTHY") or "").split(",")
        if item.strip()
    }
    targets: list[ServiceTarget] = []
    for raw_entry in text.split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) < 2:
            _log("skip invalid entry (configuration value omitted)", level="WARNING")
            continue
        name = parts[0]
        # Old generated env files may outlive the removed trading services.
        # These exact service names are retired; strategy-spec and the Studio
        # research/backtest workers are unrelated and remain monitored.
        if (os.getenv("WATCHDOG_SERVICE_GROUP", "algo_trading").strip() == "algo_trading"
                and name in _RETIRED_TRADING_SERVICES):
            continue
        health_url = parts[1] if len(parts) > 1 else ""
        restart_command = parts[2] if len(parts) > 2 and parts[2] else None
        metadata_raw = "|".join(parts[3:]) if len(parts) > 3 else ""
        metadata = _parse_metadata(metadata_raw)
        restart_mode = _normalize_restart_mode(metadata.get("restart_mode"))
        docker_container = (
            metadata.get("docker_container")
            or metadata.get("container")
            or metadata.get("container_id")
            or metadata.get("docker_id")
        )
        docker_host = (
            metadata.get("docker_host")
            or metadata.get("docker_api")
            or metadata.get("docker_url")
            or metadata.get("docker_endpoint")
            or metadata.get("docker_base_url")
        )
        target_max_failures: int | None = None
        if metadata.get("max_failures"):
            try:
                target_max_failures = max(1, int(metadata["max_failures"]))
            except (TypeError, ValueError):
                _log(f"skip invalid max_failures for {name}: {metadata['max_failures']}")
        elif _normalize_license_service_name(name) == "market_data":
            target_max_failures = max(
                1,
                int(os.getenv("SERVICE_WATCHDOG_MARKET_DATA_MAX_FAILURES", "3")),
            )

        if restart_mode is None:
            if docker_container:
                restart_mode = "docker"
            elif restart_command:
                restart_mode = "command"
            else:
                restart_mode = "auto"

        if not name or not health_url:
            _log("skip incomplete entry (configuration value omitted)", level="WARNING")
            continue
        if restart_mode == "docker" and not docker_container:
            _log("skip entry without docker container (configuration value omitted)", level="WARNING")
            continue
        if restart_mode in {"command", "auto"} and not restart_command and not docker_container:
            _log("skip entry without restart strategy (configuration value omitted)", level="WARNING")
            continue
        targets.append(
            ServiceTarget(
                name=name,
                health_url=health_url,
                restart_command=restart_command,
                restart_mode=restart_mode,
                docker_container=docker_container,
                docker_host=docker_host,
                restart_before_first_healthy=(
                    str(metadata.get("restart_before_first_healthy") or "").strip().lower()
                    in {"1", "true", "yes", "on"}
                    or name in restart_before_first_healthy_names
                ),
                max_failures=target_max_failures,
            )
        )
    deduped: dict[str, ServiceTarget] = {}
    for target in targets:
        deduped[target.name] = target
    return list(deduped.values())


async def _check_health(target: ServiceTarget, timeout: float) -> HealthResult:
    def _request() -> HealthResult:
        start = time.monotonic()
        try:
            req = urllib_request.Request(target.health_url, method="GET")
            with urllib_request.urlopen(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", None)
                if status_code is None:
                    status_code = resp.getcode()
                resp.read()
            latency_ms = (time.monotonic() - start) * 1000
            code = int(status_code)
            if 200 <= code < 400:
                return HealthResult(
                    healthy=True,
                    status_code=code,
                    error=None,
                    latency_ms=latency_ms,
                )
            return HealthResult(
                healthy=False,
                status_code=code,
                error=f"status={code}",
                latency_ms=latency_ms,
            )
        except urllib_error.HTTPError as exc:
            latency_ms = (time.monotonic() - start) * 1000
            return HealthResult(
                healthy=False,
                status_code=int(exc.code),
                error=f"http_error={exc.code}",
                latency_ms=latency_ms,
            )
        except Exception as exc:
            return HealthResult(
                healthy=False,
                status_code=None,
                error=str(exc),
                latency_ms=None,
            )

    try:
        return await asyncio.wait_for(asyncio.to_thread(_request), timeout=timeout + 0.5)
    except asyncio.TimeoutError:
        return HealthResult(
            healthy=False,
            status_code=None,
            error=f"timeout>{timeout:.1f}s",
            latency_ms=None,
        )


def _restart_service(
    target: ServiceTarget,
    *,
    timeout: float,
) -> tuple[bool, str | None]:
    if _maintenance_blocks_service(target.name):
        return False, "restart blocked: maintenance lease is active"
    return _restart_service_unchecked(target, timeout=timeout)


def _restart_service_unchecked(
    target: ServiceTarget,
    *,
    timeout: float,
) -> tuple[bool, str | None]:
    mode = _normalize_restart_mode(target.restart_mode) or "command"
    command = (target.restart_command or "").strip()

    if mode == "disabled":
        return False, "restart mode disabled"
    if mode == "docker":
        return _restart_service_via_docker(target, timeout=timeout)
    if mode == "auto":
        if target.docker_container:
            return _restart_service_via_docker(target, timeout=timeout)
        if not command:
            return False, "missing restart command"
        return _restart_service_via_command(command, timeout=timeout)

    if not command:
        return False, "missing restart command"
    return _restart_service_via_command(command, timeout=timeout)


def _restart_service_via_command(command: str, *, timeout: float) -> tuple[bool, str | None]:
    try:
        # Restart commands may daemonize/background child processes (e.g. uvicorn
        # launched by backend.sh). Using PIPE here can block until all descendants
        # close inherited fds, causing false watchdog timeouts.
        result = subprocess.run(
            command,
            shell=True,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"restart timeout>{timeout:.1f}s"
    except Exception as exc:
        return False, str(exc)

    if result.returncode == 0:
        return True, None

    return False, f"exit={result.returncode}"


class _UnixSocketHTTPConnection(http_client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


def _inventory_identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", value) else None


def _inventory_labels(value: Any) -> dict[str, str]:
    if isinstance(value, list):
        value = dict(item.split("=", 1) for item in value if isinstance(item, str) and "=" in item)
    return dict(value) if isinstance(value, Mapping) else {}


def _inventory_compose(path: Path, seen: frozenset[tuple[str, str]] = frozenset(), only_service: str | None = None) -> dict[str, Any]:
    # Parse metadata only. Never invoke compose config (which resolves env files),
    # or return environment, commands, mounts or raw labels.
    import yaml
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, Mapping) or not isinstance(document.get("services"), Mapping):
        raise ValueError("invalid compose services")
    services: dict[str, Any] = {}
    for name, raw in document["services"].items():
        if only_service is not None and name != only_service:
            continue
        if not _inventory_identifier(name) or not isinstance(raw, Mapping):
            raise ValueError("invalid compose service")
        key = (str(path.resolve()), name)
        if key in seen:
            raise ValueError("cyclic compose extends")
        metadata = dict(raw)
        extends = raw.get("extends")
        if isinstance(extends, Mapping):
            parent_path = path.parent / str(extends.get("file") or path.name)
            parent = _inventory_compose(parent_path, seen | {key}, extends.get("service"))["services"].get(extends.get("service"))
            if parent is None:
                raise ValueError("missing extended service")
            metadata = {**parent, **metadata, "labels": {**_inventory_labels(parent.get("labels")), **_inventory_labels(raw.get("labels"))}}
        services[name] = {key: metadata.get(key) for key in ("container_name", "labels", "profiles")}
    return {"name": document.get("name"), "services": services}


def _inventory_docker_containers() -> list[dict[str, Any]]:
    # Reuse the existing local socket. No remote endpoint supplied by a caller.
    connection = _UnixSocketHTTPConnection("/var/run/docker.sock", timeout=5.0)
    try:
        connection.request("GET", "/containers/json?all=1")
        response = connection.getresponse()
        body = response.read(8 * 1024 * 1024 + 1)
        if response.status != 200 or len(body) > 8 * 1024 * 1024:
            raise ValueError("docker inventory unavailable")
        rows = json.loads(body)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("invalid docker inventory")
        return rows
    finally:
        connection.close()


_INVENTORY_INSPECT_MAX_BYTES = 512 * 1024
_INVENTORY_INSPECT_TIMEOUT = 1.0
_INVENTORY_INSPECT_BUDGET = 2.0
_INVENTORY_INSPECT_LIMIT = 128
_DOCKER_HEALTH_STATES = frozenset({"healthy", "unhealthy", "starting"})


def _inventory_docker_health(container_id: str, *, timeout: float) -> dict[str, Any]:
    """Return only health enums, never the inspect configuration or health log."""
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise ValueError("invalid container identity")
    connection = _UnixSocketHTTPConnection("/var/run/docker.sock", timeout=timeout)
    try:
        # The existing socket already permits container reads. Never request
        # stats, logs, env resolution, exec, or a mutating Docker endpoint.
        connection.request("GET", f"/containers/{container_id}/json")
        response = connection.getresponse()
        body = response.read(_INVENTORY_INSPECT_MAX_BYTES + 1)
        if response.status != 200 or len(body) > _INVENTORY_INSPECT_MAX_BYTES:
            raise ValueError("docker health unavailable")
        payload = json.loads(body)
        if not isinstance(payload, Mapping):
            raise ValueError("invalid docker health")
        config = payload.get("Config")
        healthcheck = "unknown"
        if isinstance(config, Mapping):
            check = config.get("Healthcheck")
            if check is None:
                healthcheck = "missing"
            elif isinstance(check, Mapping):
                test = check.get("Test")
                if test is None or test == []:
                    healthcheck = "missing"
                elif test == ["NONE"]:
                    healthcheck = "disabled"
                elif (isinstance(test, list) and len(test) > 1
                      and isinstance(test[0], str) and test[0] in {"CMD", "CMD-SHELL"}
                      and all(isinstance(value, str) for value in test)):
                    healthcheck = "configured"
        state = payload.get("State")
        health_state = state.get("Health") if isinstance(state, Mapping) else None
        health = health_state.get("Status") if isinstance(health_state, Mapping) else None
        if not isinstance(health, str) or health not in _DOCKER_HEALTH_STATES:
            health = None
        # Absent/disabled checks do not provide a live health signal. If Config
        # is unavailable, an actual Docker health observation still proves that
        # a healthcheck exists; a running lifecycle state alone never does.
        if healthcheck in {"missing", "disabled"}:
            health = None
        elif health is not None:
            healthcheck = "configured"
        return {"health": health, "healthcheck": healthcheck, "healthSource": "docker_inspect"}
    finally:
        connection.close()


def _inventory_list_health(container: Mapping[str, Any]) -> dict[str, Any]:
    status = container.get("Status")
    match = re.search(r"\((healthy|unhealthy|health: starting)\)", status) if isinstance(status, str) else None
    health = match.group(1).removeprefix("health: ") if match else None
    return {"health": health, "healthcheck": "configured" if health else "unknown",
            "healthSource": "docker_list" if health else None}


def _container_inventory() -> dict[str, Any]:
    result: dict[str, Any] = {"items": [], "checkedAt": _utc_now().isoformat(), "available": True, "errors": [], "sources": []}
    try:
        sources = json.loads(os.getenv("SERVICE_WATCHDOG_COMPOSE_INVENTORY", "[]"))
        if not isinstance(sources, list) or not sources:
            raise ValueError("sources not configured")
    except Exception:
        return {**result, "available": False, "errors": ["compose_sources_unavailable"]}
    try:
        containers = _inventory_docker_containers()
        docker_available = True
    except Exception:
        containers, docker_available = [], False
        result["errors"].append("docker_inventory_unavailable")
    seen_ids: set[str] = set()
    seen_expected: set[tuple[str | None, str]] = set()
    inspect_deadline = time.monotonic() + _INVENTORY_INSPECT_BUDGET
    inspect_count = 0
    for index, source in enumerate(sources):
        source_status = {"group": source.get("group") if isinstance(source, Mapping) and source.get("group") in {"cloud", "algo_trading", "infrastructure"} else None, "available": False}
        result["sources"].append(source_status)
        try:
            if not isinstance(source, Mapping) or not isinstance(source.get("path"), str):
                raise ValueError("invalid source")
            path = Path(source["path"])
            document = _inventory_compose(path)
            services = document["services"]
            group = source.get("group")
            if group not in {"cloud", "algo_trading", "infrastructure"}:
                raise ValueError("invalid group")
            project = _inventory_identifier(source.get("project") or document.get("name"))
            if not project and docker_available:
                declared_names = {row.get("container_name") for row in services.values() if _inventory_identifier(row.get("container_name"))}
                projects = {_inventory_labels(row.get("Labels")).get("com.docker.compose.project") for row in containers
                            if any(name.lstrip("/") in declared_names for name in row.get("Names", []) if isinstance(name, str))}
                projects.discard(None)
                if len(projects) == 1:
                    project = _inventory_identifier(next(iter(projects)))
            if project and docker_available:
                # A fixed deployment name must not silently turn a renamed project
                # into an apparently complete set of missing containers.
                declared_names = {row.get("container_name") for row in services.values()
                                  if _inventory_identifier(row.get("container_name"))}
                observed_projects = {
                    _inventory_labels(row.get("Labels")).get("com.docker.compose.project")
                    for row in containers
                    if any(name.lstrip("/") in declared_names for name in row.get("Names", [])
                           if isinstance(name, str))
                }
                observed_projects.discard(None)
                if observed_projects and project not in observed_projects:
                    result["errors"].append(f"source_{index}_project_mismatch")
                    project = None
            if not project:
                result["errors"].append(f"source_{index}_project_unknown")
            source_status["available"] = bool(project and docker_available)
            if not source_status["available"]:
                source_status["error"] = "docker_inventory_unavailable" if not docker_available else "compose_project_unknown"
            matched_services: set[str] = set()
            for container in containers:
                labels = _inventory_labels(container.get("Labels"))
                service = _inventory_identifier(labels.get("com.docker.compose.service"))
                if not project or labels.get("com.docker.compose.project") != project or not service:
                    continue
                config_paths = str(labels.get("com.docker.compose.project.config_files") or "").split(",")
                source_matches = any(Path(value).parts[-2:] == path.parts[-2:] for value in config_paths if value)
                if service not in services and not source_matches:
                    continue
                container_id = container.get("Id")
                if not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
                    continue
                matched_services.add(service)
                if container_id in seen_ids:
                    continue
                seen_ids.add(container_id)
                metadata = services.get(service, {})
                safe_labels = {**_inventory_labels(metadata.get("labels")), **labels}
                item_group = safe_labels.get("ati.service.group", group)
                if item_group not in {"cloud", "algo_trading", "infrastructure"}:
                    item_group = group
                service_name = _inventory_identifier(safe_labels.get("ati.service.name")) or service
                if item_group == "algo_trading" and (
                    service in _RETIRED_TRADING_SERVICES or service_name in _RETIRED_TRADING_SERVICES
                ):
                    continue
                names = container.get("Names") or []
                name = next((_inventory_identifier(value.lstrip("/")) for value in names if isinstance(value, str) and _inventory_identifier(value.lstrip("/"))), container_id[:12])
                state = container.get("State")
                if state not in {"created", "running", "paused", "restarting", "removing", "exited", "dead"}:
                    state = "unknown"
                health = _inventory_list_health(container)
                remaining = inspect_deadline - time.monotonic()
                if remaining > 0 and inspect_count < _INVENTORY_INSPECT_LIMIT:
                    inspect_count += 1
                    try:
                        health = _inventory_docker_health(
                            container_id, timeout=min(_INVENTORY_INSPECT_TIMEOUT, remaining)
                        )
                    except Exception:
                        # Keep each failure local. A denied/missing/timed-out
                        # inspect is not proof that no healthcheck exists.
                        # Do not log exception text, URLs, or raw Docker data.
                        pass
                result["items"].append({"id": container_id, "name": name, "composeProject": project,
                    "composeService": service, "state": state, **health, "group": item_group,
                    "serviceName": service_name,
                    "defined": service in services})
            for service, metadata in services.items():
                identity = (project, service)
                if service in matched_services or identity in seen_expected:
                    continue
                seen_expected.add(identity)
                labels = _inventory_labels(metadata.get("labels"))
                item_group = labels.get("ati.service.group", group)
                if item_group not in {"cloud", "algo_trading", "infrastructure"}:
                    item_group = group
                service_name = _inventory_identifier(labels.get("ati.service.name")) or service
                if item_group == "algo_trading" and (
                    service in _RETIRED_TRADING_SERVICES or service_name in _RETIRED_TRADING_SERVICES
                ):
                    continue
                profiles = metadata.get("profiles") or []
                active_profiles = source.get("profiles") or []
                profile_disabled = bool(profiles) and "*" not in active_profiles and not set(profiles).intersection(active_profiles)
                result["items"].append({"id": None,
                    "name": _inventory_identifier(metadata.get("container_name")) or service,
                    "composeProject": project, "composeService": service,
                    "state": ("profile_disabled" if profile_disabled else "not_created") if docker_available and project else "unknown",
                    "health": None, "healthcheck": "unknown", "healthSource": None,
                    "group": item_group if item_group in {"cloud", "algo_trading", "infrastructure"} else group,
                    "serviceName": service_name, "defined": True})
        except Exception:
            result["errors"].append(f"source_{index}_unavailable")
            source_status["available"] = False
            source_status["error"] = "compose_source_unavailable"
    result["available"] = not result["errors"]
    result["items"].sort(key=lambda row: (row["group"], row["composeProject"] or "", row["composeService"], row["name"]))
    return result


def _restart_service_via_docker(target: ServiceTarget, *, timeout: float) -> tuple[bool, str | None]:
    container_id = (target.docker_container or "").strip()
    if not container_id:
        return False, "missing docker container"

    host = (target.docker_host or "").strip() or "unix:///var/run/docker.sock"
    path = f"/containers/{urllib_parse.quote(container_id, safe='')}/restart"

    if host.startswith("unix://"):
        socket_path = host[len("unix://") :] or "/var/run/docker.sock"
        connection = _UnixSocketHTTPConnection(socket_path, timeout=timeout)
        try:
            connection.request("POST", path)
            response = connection.getresponse()
            response.read()
            if 200 <= int(response.status) < 300:
                return True, None
            return False, f"docker status={response.status}"
        except Exception as exc:
            return False, f"docker request failed: {exc}"
        finally:
            try:
                connection.close()
            except Exception:
                pass

    base = host if "://" in host else f"http://{host}"
    endpoint = f"{base.rstrip('/')}{path}"
    request = urllib_request.Request(endpoint, method="POST", data=b"")
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            status_code = int(getattr(response, "status", 200))
            response.read()
        if 200 <= status_code < 300:
            return True, None
        return False, f"docker status={status_code}"
    except urllib_error.HTTPError as exc:
        return False, f"docker status={int(exc.code)}"
    except Exception as exc:
        return False, f"docker request failed: {exc}"


async def _run_once(
    *,
    targets: Sequence[ServiceTarget],
    states: dict[str, ServiceState],
    timeout: float,
    check_interval: float,
    max_failures: int,
    restart_timeout: float,
    restart_cooldown: float,
    post_restart_grace: float,
    min_uptime_before_restart: float,
    min_unhealthy_duration: float = 0.0,
) -> None:
    checks = [asyncio.create_task(_check_health(target, timeout)) for target in targets]
    results = await asyncio.gather(*checks, return_exceptions=True)
    now = _utc_now()
    restart_attempted = False

    for target, raw_result in zip(targets, results):
        state = states.setdefault(target.name, ServiceState())
        target_max_failures = max(1, int(target.max_failures or max_failures))
        state.last_checked_at = now

        if isinstance(raw_result, Exception):
            result = HealthResult(
                healthy=False,
                status_code=None,
                error=str(raw_result),
                latency_ms=None,
            )
        else:
            result = raw_result

        state.last_status_code = result.status_code

        if result.healthy:
            if not state.seen_healthy:
                _log(
                    f"{target.name} reported healthy for the first time in this watchdog session; "
                    "enabling restart checks"
                )
                state.first_healthy_at = now
            state.seen_healthy = True
            state.prehealthy_failures = 0
            state.prehealthy_next_check_at = None
            if state.failures > 0:
                _log(
                    f"{target.name} recovered after {state.failures} failures"
                    f" (latency={result.latency_ms:.1f}ms)"
                    if result.latency_ms is not None
                    else f"{target.name} recovered after {state.failures} failures"
                )
            state.failures = 0
            state.first_failure_at = None
            state.last_error = None
            continue

        if not state.seen_healthy and not target.restart_before_first_healthy:
            state.last_error = result.error
            should_probe = (
                state.prehealthy_next_check_at is None or now >= state.prehealthy_next_check_at
            )
            if should_probe:
                state.prehealthy_failures += 1
                base = max(1.0, float(check_interval))
                cap = max(base, float(restart_cooldown))
                exponent = min(16, max(0, state.prehealthy_failures - 1))
                delay = min(cap, base * (2**exponent))
                state.prehealthy_next_check_at = now + timedelta(seconds=delay)
                _log(
                    f"{target.name} not ready yet (status={result.status_code} error_present={bool(result.error)}); "
                    f"retry gate in {delay:.1f}s with exponential backoff, restart disabled "
                    "until first healthy signal"
                )
            state.failures = 0
            state.first_failure_at = None
            continue

        if state.first_failure_at is None:
            state.first_failure_at = now
        state.failures += 1
        state.last_error = result.error
        _log(
            f"{target.name} unhealthy #{state.failures}/{target_max_failures} "
            f"status={result.status_code} error_present={bool(result.error)}"
        )

        if state.failures < target_max_failures:
            continue

        if min_unhealthy_duration > 0 and state.first_failure_at is not None:
            unhealthy_elapsed = (now - state.first_failure_at).total_seconds()
            if unhealthy_elapsed < min_unhealthy_duration:
                remaining = min_unhealthy_duration - unhealthy_elapsed
                _log(
                    f"{target.name} restart gated by unhealthy-duration window "
                    f"({remaining:.1f}s remaining)"
                )
                continue

        if restart_attempted:
            _log(
                f"{target.name} restart deferred because another service restart was already "
                "triggered in this cycle"
            )
            continue

        if state.first_healthy_at is not None and min_uptime_before_restart > 0:
            uptime = (now - state.first_healthy_at).total_seconds()
            if uptime < min_uptime_before_restart:
                remaining = min_uptime_before_restart - uptime
                _log(
                    f"{target.name} restart gated by minimum uptime "
                    f"({remaining:.1f}s remaining before restart is allowed)"
                )
                continue

        if state.last_restart_at is not None:
            elapsed = (now - state.last_restart_at).total_seconds()
            if elapsed < restart_cooldown:
                remaining = restart_cooldown - elapsed
                _log(
                    f"{target.name} restart skipped due to cooldown "
                    f"({remaining:.1f}s remaining)"
                )
                continue

        # The license can be revoked between loop-level checks.  Do the gate again
        # immediately before the irreversible restart action so a deliberate stop
        # is never followed by a spurious Docker restart/notification.
        if not _license_allows_target_restart(target):
            _log(f"{target.name} restart skipped because license binding is inactive")
            state.failures = 0
            state.first_failure_at = None
            state.last_error = None
            continue

        restart_desc = (
            f"docker://{target.docker_container}"
            if target.restart_mode == "docker" or (
                target.restart_mode == "auto" and target.docker_container
            )
            else shlex.quote(target.restart_command or "")
        )
        _log(
            f"{target.name} triggering restart (mode={target.restart_mode}) "
            f"(timeout={restart_timeout:.1f}s)"
        )
        ok, reason = await asyncio.to_thread(
            _restart_service, target, timeout=restart_timeout
        )
        restart_attempted = True
        state.last_restart_at = _utc_now()
        state.restart_count += 1

        if ok:
            _log(f"{target.name} restart request succeeded, validating health...")
            if post_restart_grace > 0:
                await asyncio.sleep(post_restart_grace)
            check_after_restart = await _check_health(target, timeout)
            if check_after_restart.healthy:
                if target.restart_mode == "docker" or (
                    target.restart_mode == "auto" and target.docker_container
                ):
                    restart_detail = f"docker://{target.docker_container}"
                else:
                    restart_detail = shlex.quote(target.restart_command or "")
                _log(
                    f"{target.name} restart completed (mode={target.restart_mode})"
                )
                state.failures = 0
                state.first_failure_at = None
                state.last_error = None
                state.last_restart_ok = True
                state.last_restart_error = None
                state.seen_healthy = True
                state.first_healthy_at = _utc_now()
                state.prehealthy_failures = 0
                state.prehealthy_next_check_at = None
                await _publish_watchdog_notification_async(
                    title="服务重启通知",
                    message=(
                        f"{target.name} 服务由 watchdog 重启已完成。"
                        f"原因：health_check_failed。"
                    ),
                    level="info",
                    metadata={
                        "service": target.name,
                        "action": "restart",
                        "status": "succeeded",
                        "reason": "health_check_failed",
                        "source": "service-watchdog",
                        "restart_detail": restart_detail,
                        "failure_count": state.restart_count,
                        "timestamp": _utc_now().isoformat(),
                        "localized_content": {
                            "zh": {
                                "title": "服务重启通知",
                                "message": f"{target.name} 服务由 watchdog 重启已完成。原因：health_check_failed。",
                            },
                            "en": {
                                "title": "Service Restart Notification",
                                "message": f"The {target.name} service restart by watchdog completed. Reason: health_check_failed.",
                            },
                        },
                    },
                )
            else:
                detail = (
                    f"post-restart health failed status={check_after_restart.status_code} "
                    f"error={check_after_restart.error}"
                )
                _log(f"{target.name} restart validation failed status={check_after_restart.status_code}")
                state.last_restart_ok = False
                state.last_restart_error = detail
                state.last_error = detail
                await _publish_watchdog_notification_async(
                    title="服务重启通知",
                    message=(
                        f"{target.name} 服务由 watchdog 重启未完成。"
                        f"原因：health_check_failed。错误：{detail}"
                    ),
                    level="warning",
                    metadata={
                        "service": target.name,
                        "action": "restart",
                        "status": "failed",
                        "reason": "health_check_failed",
                        "source": "service-watchdog",
                        "error": detail,
                        "timestamp": _utc_now().isoformat(),
                        "localized_content": {
                            "zh": {
                                "title": "服务重启通知",
                                "message": f"{target.name} 服务由 watchdog 重启未完成。原因：health_check_failed。错误：{detail}",
                            },
                            "en": {
                                "title": "Service Restart Notification",
                                "message": f"The {target.name} service restart by watchdog failed. Reason: health_check_failed. Error: {detail}",
                            },
                        },
                    },
                )
        else:
            _log(
                f"{target.name} restart failed (mode={target.restart_mode})"
            )
            state.last_restart_ok = False
            state.last_restart_error = reason or "unknown error"
            await _publish_watchdog_notification_async(
                title="服务重启通知",
                message=(
                    f"{target.name} 服务由 watchdog 重启未完成。"
                    f"原因：health_check_failed。错误：{reason or 'unknown error'}"
                ),
                level="warning",
                metadata={
                    "service": target.name,
                    "action": "restart",
                    "status": "failed",
                    "reason": "health_check_failed",
                    "source": "service-watchdog",
                    "error": reason or "unknown error",
                    "timestamp": _utc_now().isoformat(),
                    "localized_content": {
                        "zh": {
                            "title": "服务重启通知",
                            "message": (
                                f"{target.name} 服务由 watchdog 重启未完成。"
                                f"原因：health_check_failed。错误：{reason or 'unknown error'}"
                            ),
                        },
                        "en": {
                            "title": "Service Restart Notification",
                            "message": (
                                f"The {target.name} service restart by watchdog failed. "
                                f"Reason: health_check_failed. Error: {reason or 'unknown error'}"
                            ),
                        },
                    },
                },
            )


async def _enforce_license_targets(targets: Sequence[ServiceTarget]) -> None:
    if targets and all(target.name.strip().lower().startswith("cloud-") for target in targets):
        return
    try:
        manager = LocalLicenseManager.default()
        snapshot = manager.snapshot()
    except Exception as exc:
        # A missing response is not evidence that a grant was revoked. In
        # particular a transient Redis timeout must never issue Docker stop.
        _log(f"license evidence unavailable; preserving running services ({type(exc).__name__})")
        return
    for target in targets:
        normalized = _normalize_license_service_name(target.name)
        try:
            allowed = manager.is_service_allowed(normalized, purpose="runtime")
        except Exception as exc:
            _log(f"license decision unavailable for service={target.name}; preserving container ({type(exc).__name__})")
            continue
        if allowed:
            continue
        if not target.docker_container:
            continue
        controller = DockerRuntimeController(
            host=target.docker_host or "",
            timeout=5.0,
        )
        try:
            status_payload = await controller.fetch_container_status(target.docker_container)
        except Exception:
            continue
        if not status_payload.get("exists") or not status_payload.get("running"):
            continue
        try:
            result = await controller.container_action(target.docker_container, "stop")
        except Exception as exc:
            _log_exception(f"failed to stop unlicensed container for service={target.name}", exc, key="unlicensed-stop-failed")
            continue
        if result.get("succeeded"):
            _log(
                f"stopped unlicensed container for service={target.name} "
                f"container={target.docker_container}"
            )
            if normalized == "broker_runner":
                await _publish_watchdog_notification_async(
                    title="需要绑定云端用户",
                    message=(
                        "broker runner 服务已停止：本地运行环境超过绑定宽限期或当前授权未包含该服务。"
                        "请在主程序右上角绑定云端用户后再恢复交易服务。"
                    ),
                    level="warning",
                    metadata={
                        "service": target.name,
                        "normalized_service": normalized,
                        "container": target.docker_container,
                        "action": "stop",
                        "reason": "license_binding_required",
                        "source": "service-watchdog",
                        "license_state": snapshot.get("license_state"),
                        "activation_required": bool(snapshot.get("activation_required")),
                        "timestamp": _utc_now().isoformat(),
                    },
                )
        else:
            _log(
                f"failed to stop unlicensed container for service={target.name} "
                f"container={target.docker_container} (runtime returned failure)"
            )


def _license_suspends_service_watchdog() -> tuple[bool, dict[str, Any]]:
    try:
        manager = LocalLicenseManager.default()
        snapshot = manager.snapshot()
    except Exception as exc:
        return True, {
            "license_state": "unavailable",
            "activation_required": True,
            "error": type(exc).__name__,
        }
    license_state = str(snapshot.get("license_state") or "").strip().lower()
    suspended = bool(snapshot.get("activation_required")) or license_state in {
        "expired_hard",
        "revoked",
    }
    return suspended, snapshot


async def _load_dynamic_scheduled_jobs_from_redis() -> list[ScheduledHttpJob] | None:
    redis_url = str(os.getenv("REDIS_URL") or "").strip()
    key = str(
        os.getenv("SERVICE_WATCHDOG_DYNAMIC_SCHEDULE_KEY")
        or "cloud:studio-md:watchdog:schedules"
    ).strip()
    status_key = str(
        os.getenv("SERVICE_WATCHDOG_DYNAMIC_SCHEDULE_STATUS_KEY")
        or "cloud:studio-md:watchdog:schedules:status"
    ).strip()
    if not redis_url or not key:
        return None
    try:
        from redis import asyncio as redis_asyncio
    except Exception:
        return None
    client = redis_asyncio.from_url(redis_url, decode_responses=True)
    try:
        raw = await client.get(key)
        if raw is None:
            return []
        jobs = parse_scheduled_jobs(raw)
        service_secret = str(os.getenv("CLOUD_SERVICE_SHARED_SECRET") or "").strip()
        if service_secret:
            jobs = [
                replace(
                    job,
                    headers={
                        **job.headers,
                        "x-cloud-service-secret": service_secret,
                    },
                )
                if job.name.startswith("studio-market-data:")
                else job
                for job in jobs
            ]
        if status_key:
            await client.set(
                status_key,
                json.dumps(
                    {
                        "loadedAt": _utc_now().isoformat(),
                        "jobs": [job.name for job in jobs],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                ex=300,
            )
        return jobs
    except Exception as exc:
        _log_exception("dynamic scheduled job discovery failed", exc, key="scheduled-discovery-failed")
        return None
    finally:
        await client.aclose()


async def _renew_schedule_status_cache(snapshot):
    """Renew only the local applied-config lease; never reread the plans."""
    redis_url = str(os.getenv("REDIS_URL") or "").strip()
    key = str(os.getenv("SERVICE_WATCHDOG_DYNAMIC_SCHEDULE_STATUS_KEY")
              or "cloud:studio-md:watchdog:schedules:status").strip()
    if not redis_url or not key:
        return False
    from redis import asyncio as redis_asyncio
    client = redis_asyncio.from_url(redis_url, decode_responses=True)
    try:
        await client.set(key, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), ex=300)
        return True
    except Exception:
        _log("Applied schedule cache lease not renewed; awaiting source recovery")
        return False
    finally:
        await client.aclose()


def _merge_scheduled_jobs(
    static_jobs: list[ScheduledHttpJob],
    dynamic_jobs: list[ScheduledHttpJob],
) -> list[ScheduledHttpJob]:
    merged = {job.name: job for job in static_jobs}
    merged.update({job.name: job for job in dynamic_jobs})
    return [
        job
        for job in merged.values()
        if job.name not in DISABLED_SCHEDULED_JOB_NAMES
    ]


def _license_allows_target_restart(target: ServiceTarget) -> bool:
    """Return whether watchdog may start/restart this local service.

    Cloud Platform targets do not use the local-runtime license state.  For the
    local stack, retain only the small bootstrap set while a binding is absent or
    expired so the user can log in, subscribe, and bind again.
    """

    if target.name.strip().lower().startswith("cloud-"):
        return True
    normalized = _normalize_license_service_name(target.name)
    try:
        return LocalLicenseManager.default().is_service_allowed(
            normalized,
            purpose="runtime",
        )
    except Exception:
        return normalized in _LICENSE_BOOTSTRAP_SERVICES


def _reset_service_failure_state_for_license_suspend(states: dict[str, ServiceState]) -> None:
    for state in states.values():
        state.failures = 0
        state.first_failure_at = None
        state.last_error = None
        state.last_status_code = None
        state.prehealthy_failures = 0
        state.prehealthy_next_check_at = None


async def _await_startup_readiness(
    *,
    targets: Sequence[ServiceTarget],
    timeout: float,
    interval: float,
    max_wait: float,
) -> set[str]:
    if max_wait <= 0 or not targets:
        return set()
    from tools.watchdog_events import WatchdogEvents
    events = WatchdogEvents()
    events.start(targets, redis_url=str(os.getenv("REDIS_URL") or "").strip())
    pending, seen = {target.name for target in targets}, set()
    try:
        async with asyncio.timeout(max_wait):
            while pending:
                await events.next()
                selected = [target for target in targets if target.name in pending]
                results = await asyncio.gather(*(_check_health(target, timeout) for target in selected), return_exceptions=True)
                for target, result in zip(selected, results):
                    if not isinstance(result, Exception) and result.healthy:
                        seen.add(target.name)
                        pending.remove(target.name)
    except TimeoutError:
        _log("Startup readiness deadline reached; awaiting service source notifications")
    finally:
        await events.close()
    return seen


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="React to service lifecycle/config events and exact maintenance deadlines."
    )
    parser.add_argument(
        "--services",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_SERVICES", ""),
        help=(
            "Semicolon separated entries: "
            "name|health_url|restart_command[|restart_mode=...,docker_container=...,docker_host=...]"
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_INTERVAL", "20")),
        help="Legacy compatibility argument; <=0 runs once, otherwise wait for events.",
    )
    parser.add_argument(
        "--startup-delay",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_STARTUP_DELAY", "15")),
        help="Delay before first check in seconds.",
    )
    parser.add_argument(
        "--startup-max-wait",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_STARTUP_MAX_WAIT", "300")),
        help=(
            "Additional startup readiness window in seconds. During this phase, "
            "watchdog waits for each service to be healthy at least once before "
            "counting failures."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_TIMEOUT", "3")),
        help="Health check timeout in seconds.",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=int(os.getenv("SERVICE_WATCHDOG_MAX_FAILURES", "3")),
        help="Consecutive failures before restart.",
    )
    parser.add_argument(
        "--restart-timeout",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_RESTART_TIMEOUT", "90")),
        help="Restart command timeout in seconds.",
    )
    parser.add_argument(
        "--restart-cooldown",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_RESTART_COOLDOWN", "180")),
        help="Minimum seconds between restarts for the same service.",
    )
    parser.add_argument(
        "--post-restart-grace",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_POST_RESTART_GRACE", "8")),
        help="Seconds to wait before health validation after restart.",
    )
    parser.add_argument(
        "--min-uptime-before-restart",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_MIN_UPTIME_BEFORE_RESTART", "300")),
        help=(
            "Require this many seconds of continuous uptime after first healthy signal "
            "before allowing restart actions."
        ),
    )
    parser.add_argument(
        "--min-unhealthy-duration",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_MIN_UNHEALTHY_DURATION", "0")),
        help=(
            "Require continuous unhealthy duration before restart is allowed "
            "(default: 0, disabled)."
        ),
    )
    parser.add_argument(
        "--collector-enabled",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_COLLECTOR_ENABLED", "0"),
        help="Enable embedded collector HTTP API (default: 0).",
    )
    parser.add_argument(
        "--collector-host",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_COLLECTOR_HOST", "0.0.0.0"),
        help="Collector bind host.",
    )
    parser.add_argument(
        "--collector-port",
        type=int,
        default=int(os.getenv("SERVICE_WATCHDOG_COLLECTOR_PORT", "8110")),
        help="Collector bind port.",
    )
    parser.add_argument(
        "--collector-max-buffer",
        type=int,
        default=int(os.getenv("SERVICE_WATCHDOG_COLLECTOR_MAX_BUFFER", "20000")),
        help="Collector in-memory queue limit.",
    )
    parser.add_argument(
        "--collector-flush-batch-size",
        type=int,
        default=int(os.getenv("SERVICE_WATCHDOG_COLLECTOR_FLUSH_BATCH_SIZE", "500")),
        help="Max events forwarded to audit-service per flush.",
    )
    parser.add_argument(
        "--collector-forward-timeout",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_COLLECTOR_FORWARD_TIMEOUT", "3.0")),
        help="HTTP timeout for forwarding events to audit-service.",
    )
    parser.add_argument(
        "--collector-queue-path",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_COLLECTOR_QUEUE_PATH", str(_collector_queue_path())),
        help="Persistent queue file path for collector buffered events.",
    )
    parser.add_argument(
        "--audit-service-url",
        type=str,
        default=(
            os.getenv("AUDIT_SERVICE_URL")
            or os.getenv("SERVICE_WATCHDOG_AUDIT_URL")
            or ""
        ),
        help="Base URL of audit-service (e.g. http://127.0.0.1:8109).",
    )
    parser.add_argument(
        "--collector-auth-token",
        type=str,
        default=os.getenv("AUDIT_COLLECTOR_TOKEN", ""),
        help="Optional bearer token for audit ingest.",
    )
    parser.add_argument(
        "--scheduled-jobs",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_SCHEDULED_JOBS", ""),
        help="JSON array of scheduled HTTP jobs executed by the watchdog scheduler.",
    )
    args = parser.parse_args(argv)

    targets = _parse_services(args.services)
    if not targets:
        _log("no valid service targets configured")
        return 1

    max_failures = max(1, int(args.max_failures))
    timeout = max(0.2, float(args.timeout))
    restart_timeout = max(1.0, float(args.restart_timeout))
    restart_cooldown = max(0.0, float(args.restart_cooldown))
    post_restart_grace = max(0.0, float(args.post_restart_grace))
    min_uptime_before_restart = max(0.0, float(args.min_uptime_before_restart))
    min_unhealthy_duration = max(0.0, float(args.min_unhealthy_duration))
    interval = float(args.interval)
    startup_delay = max(0.0, float(args.startup_delay))
    startup_max_wait = max(0.0, float(args.startup_max_wait))
    collector_enabled = _env_truthy(str(args.collector_enabled))
    collector_audit_url = _normalise_collector_url(str(args.audit_service_url))
    collector_auth_token = str(args.collector_auth_token).strip() or None
    collector_config = CollectorConfig(
        enabled=collector_enabled,
        host=str(args.collector_host).strip() or "0.0.0.0",
        port=max(1, int(args.collector_port)),
        max_buffer=max(100, int(args.collector_max_buffer)),
        flush_batch_size=max(1, int(args.collector_flush_batch_size)),
        forward_timeout=max(0.2, float(args.collector_forward_timeout)),
        audit_service_url=collector_audit_url,
        queue_path=str(args.collector_queue_path).strip() or str(_collector_queue_path()),
        auth_token=collector_auth_token,
    )
    ib_gateway_watchdog = _build_ib_gateway_watchdog_config_from_env(
        os.environ,
        default_restart_timeout=restart_timeout,
    )
    studio_worker_pool_config = _build_studio_worker_pool_config_from_env(os.environ)
    collector: EventCollector | None = (
        EventCollector(
            collector_config,
            service_targets=targets,
            restart_timeout=restart_timeout,
            ib_gateway_watchdog=ib_gateway_watchdog,
            studio_worker_pool=studio_worker_pool_config,
        )
        if collector_config.enabled or studio_worker_pool_config.enabled
        else None
    )

    loaded = _load_state()
    states, reset_count = _restore_states(loaded.get("services"), reset_failures=True)
    try:
        scheduled_jobs = parse_scheduled_jobs(str(args.scheduled_jobs or ""))
    except Exception as exc:
        _log_exception("invalid scheduled job config", exc, key="scheduled-config-failed")
        return 1
    disabled_scheduled_jobs = [
        job.name for job in scheduled_jobs if job.name in DISABLED_SCHEDULED_JOB_NAMES
    ]
    scheduled_jobs = [
        job for job in scheduled_jobs if job.name not in DISABLED_SCHEDULED_JOB_NAMES
    ]
    if disabled_scheduled_jobs:
        _log("disabled scheduled jobs: " + ", ".join(disabled_scheduled_jobs))
    scheduled_job_states: dict[str, ScheduledJobState] = restore_job_states(
        loaded.get("scheduled_jobs")
    )
    if reset_count > 0:
        _log(f"reset persisted failure counters for {reset_count} service(s) on startup")

    _log(f"watchdog startup pid={os.getpid()} collector_enabled={collector_enabled} "
         f"worker_pool_enabled={studio_worker_pool_config.enabled}", key="watchdog-startup", interval=0)
    _log(
        "watching targets: "
        + ", ".join(f"{target.name}={target.health_url}" for target in targets)
    )
    if ib_gateway_watchdog.enabled:
        _log(
            "ib gateway watchdog enabled "
            f"(container={ib_gateway_watchdog.container}, "
            f"max_uptime={ib_gateway_watchdog.max_uptime_seconds:.1f}s, "
            f"cooldown={ib_gateway_watchdog.restart_cooldown_seconds:.1f}s, "
            f"readiness_timeout={ib_gateway_watchdog.readiness_timeout_seconds:.1f}s, "
            
            
            f"skip_us_equity_hours={ib_gateway_watchdog.skip_us_equity_market_hours})"
        )
    if studio_worker_pool_config.enabled:
        _log(
            "studio worker pool watchdog action enabled "
            f"(script={studio_worker_pool_config.script_path}, "
            f"cwd={studio_worker_pool_config.cwd}, "
            f"timeout={studio_worker_pool_config.timeout:.1f}s, "
            f"trigger=source_events, "
            f"max_count={studio_worker_pool_config.max_count})"
        )
    if collector is not None:
        collector.start()
        collector.start_worker_desired_config()
    if scheduled_jobs:
        _log(
            "scheduled jobs enabled: "
            + ", ".join(f"{job.name}({job.job_type}, {job.cron} {job.timezone})" for job in scheduled_jobs)
        )

    async def _loop() -> None:
        from tools.watchdog_events import WatchdogEvents
        from tools.service_scheduler import next_due_time
        events = WatchdogEvents()
        once = interval <= 0
        active_scheduled_jobs = list(scheduled_jobs)
        applied_schedule_status = None
        license_suspended, license_snapshot = True, {}
        last_ib_gateway_restart_at = None
        next_ib_gateway_restart_attempt_at = None
        worker_pool_last_result = None
        worker_pool_retry_failures = 0
        startup_until = _utc_now()+timedelta(seconds=startup_max_wait)
        if startup_max_wait > 0:
            events.at("startup-ready", startup_until)
        if collector is not None:
            collector.on_change = events.notify_threadsafe
        if startup_delay > 0:
            await asyncio.sleep(startup_delay)
        if once:
            events.notify("startup")
        else:
            events.start(targets, gateway=ib_gateway_watchdog,
                worker_pool=studio_worker_pool_config.enabled,
                redis_url=str(os.getenv("REDIS_URL") or "").strip())
        try:
            while True:
                batch = await events.next()
                startup = "startup" in batch
                deadlines = batch.get("deadline", set())
                license_change = startup or "license" in batch or "license" in deadlines
                schedules_change = startup or "schedules" in batch
                full_services = startup or "startup-ready" in deadlines or license_change or "maintenance" in batch or "*" in batch.get("services", set())
                if license_change:
                    await _enforce_license_targets(targets)
                    license_suspended, license_snapshot = _license_suspends_service_watchdog()
                    lease = license_snapshot.get("runtime_lease") or {}
                    candidates = [_parse_timestamp(lease.get(key)) for key in ("expires_at", "offline_hard_deadline_at")]
                    candidates += [_parse_timestamp(license_snapshot.get("binding_grace_expires_at"))]
                    future = [at for at in candidates if at is not None and at > _utc_now()]
                    events.at("license", min(future) if future else None)
                    if license_suspended:
                        _reset_service_failure_state_for_license_suspend(states)
                if schedules_change:
                    dynamic = await _load_dynamic_scheduled_jobs_from_redis()
                    if dynamic is not None:
                        active_scheduled_jobs = _merge_scheduled_jobs(scheduled_jobs, dynamic)
                        if str(os.getenv("REDIS_URL") or "").strip():
                            applied_schedule_status = {"loadedAt": _utc_now().isoformat(), "jobs": [job.name for job in dynamic]}
                            events.at("schedule-cache", _utc_now()+timedelta(seconds=270))
                    for name in list(events.deadlines):
                        if name.startswith("cron:"):
                            events.at(name, None)
                if "schedule-cache" in deadlines and applied_schedule_status is not None:
                    if await _renew_schedule_status_cache(applied_schedule_status):
                        events.at("schedule-cache", _utc_now()+timedelta(seconds=270))
                selected_names = set(batch.get("services", set()))
                selected_names.update(name[7:] for name in deadlines if name.startswith("health:"))
                selected = [target for target in targets if full_services or target.name in selected_names]
                if selected and not license_suspended:
                    for target in selected:
                        state = states.setdefault(target.name, ServiceState())
                        # Native process failure or the end of a real failure grace
                        # window replaces repeated HTTP samples as the retry gate.
                        if target.name in batch.get("failure", set()) or "health:"+target.name in deadlines:
                            state.failures = max(state.failures, int(target.max_failures or max_failures)-1)
                    effective = [replace(target, restart_before_first_healthy=False)
                        if not states[target.name].seen_healthy and _utc_now() < startup_until else target
                        for target in selected]
                    await _run_once(targets=effective, states=states, timeout=timeout,
                        check_interval=0, max_failures=max_failures, restart_timeout=restart_timeout,
                        restart_cooldown=restart_cooldown, post_restart_grace=post_restart_grace,
                        min_uptime_before_restart=min_uptime_before_restart,
                        min_unhealthy_duration=min_unhealthy_duration)
                    for target in selected:
                        state = states[target.name]
                        if (state.first_failure_at is not None and state.seen_healthy
                                and (state.last_restart_at is None or state.last_restart_at < state.first_failure_at)):
                            at = state.first_failure_at + timedelta(seconds=min_unhealthy_duration)
                            if state.first_healthy_at is not None:
                                at = max(at, state.first_healthy_at+timedelta(seconds=min_uptime_before_restart))
                            events.at("health:"+target.name, at)
                        else:
                            events.at("health:"+target.name, None)
                gateway_change = startup or "gateway" in batch or bool({"gateway-max", "gateway-retry"} & deadlines)
                if gateway_change and ib_gateway_watchdog.enabled:
                    result = await _run_ib_gateway_watchdog_once(ib_gateway_watchdog,
                        last_restart_at=last_ib_gateway_restart_at,
                        next_attempt_at=next_ib_gateway_restart_attempt_at)
                    if result is not None:
                        if result.get("succeeded"):
                            last_ib_gateway_restart_at = _utc_now()
                            next_ib_gateway_restart_attempt_at = None
                        elif result.get("blocked"):
                            next_ib_gateway_restart_attempt_at = _parse_timestamp(result.get("retry_at"))
                            events.at("gateway-retry", next_ib_gateway_restart_attempt_at)
                    try:
                        status = await DockerRuntimeController(host=ib_gateway_watchdog.docker_host).fetch_container_status(ib_gateway_watchdog.container)
                        started = _parse_timestamp(status.get("started_at"))
                        if status.get("running") and started is not None:
                            events.at("gateway-max", started+timedelta(seconds=ib_gateway_watchdog.max_uptime_seconds))
                    except Exception:
                        _log("Gateway lifecycle evidence unavailable; awaiting native event")
                if collector is not None and studio_worker_pool_config.enabled and (
                        startup or "worker-pool" in batch or "worker-pool-retry" in deadlines):
                    events.at("worker-pool-retry", None)
                    try:
                        worker_pool_last_result = await asyncio.to_thread(collector.reconcile_studio_worker_pool_from_config)
                    except Exception as exc:
                        # A failed manager launch must not terminate monitoring.
                        # Reconciliation always re-inspects state and preserves
                        # unknown activity/drain fences before any mutation.
                        worker_pool_last_result = {"succeeded": False, "blocked": False,
                            "phase": "UNKNOWN", "detail": "Worker pool manager invocation failed",
                            "exception": _exception_details(exc)}
                    _log_worker_reconcile_result(worker_pool_last_result)
                    retry_delay = _studio_worker_pool_retry_delay(worker_pool_last_result, worker_pool_retry_failures)
                    if retry_delay is not None:
                        worker_pool_retry_failures += 1
                        events.at("worker-pool-retry", _utc_now()+timedelta(seconds=retry_delay))
                    else:
                        worker_pool_retry_failures = 0
                if collector is not None and (startup or "audit" in batch):
                    forwarded = await _flush_collector_events(collector)
                    # Drain a successful bounded batch without waiting for a clock.
                    if collector.queue_size() and forwarded:
                        events.notify("audit")
                if startup or schedules_change or any(name.startswith("cron:") for name in deadlines):
                    await run_due_jobs(active_scheduled_jobs, scheduled_job_states, logger=_log)
                    for job in active_scheduled_jobs:
                        events.at("cron:"+job.name, next_due_time(job))
                _save_state({"updated_at": _utc_now().isoformat(),
                    "services": {target.name: states.setdefault(target.name, ServiceState()).to_payload() for target in targets},
                    "config": {
                        "interval": 0, "event_driven": True,
                        "timeout": timeout,
                        "max_failures": max_failures,
                        "restart_timeout": restart_timeout,
                        "restart_cooldown": restart_cooldown,
                        "post_restart_grace": post_restart_grace,
                        "min_uptime_before_restart": min_uptime_before_restart,
                        "min_unhealthy_duration": min_unhealthy_duration,
                        "collector_enabled": collector is not None and collector.enabled,
                        "collector_host": collector_config.host,
                        "collector_port": collector_config.port,
                        "collector_audit_url": collector_config.audit_service_url,
                        "collector_queue_path": collector_config.queue_path,
                        "ib_gateway_watchdog_enabled": ib_gateway_watchdog.enabled,
                        "ib_gateway_watchdog_container": ib_gateway_watchdog.container,
                        "ib_gateway_watchdog_max_uptime_seconds": ib_gateway_watchdog.max_uptime_seconds,
                        "ib_gateway_watchdog_restart_cooldown_seconds": ib_gateway_watchdog.restart_cooldown_seconds,
                        "ib_gateway_readiness_timeout_seconds": ib_gateway_watchdog.readiness_timeout_seconds,
                        "ib_gateway_readiness_stable_successes": ib_gateway_watchdog.readiness_stable_successes,
                        "ib_gateway_restart_attempts": ib_gateway_watchdog.restart_attempts,
                        "studio_worker_pool_watchdog_enabled": studio_worker_pool_config.enabled,
                        "studio_worker_pool_reconcile_interval_seconds": studio_worker_pool_config.reconcile_interval_seconds,
                        "scheduled_jobs_enabled": bool(scheduled_jobs),
                        "scheduled_jobs": [job.name for job in scheduled_jobs],
                    },
                    "license_suspended": {"active": license_suspended,
                        "license_state": license_snapshot.get("license_state")},
                    "collector": collector.stats() if collector is not None else None,
                    "scheduled_jobs": {name: state.to_payload() for name, state in scheduled_job_states.items()},
                    "ib_gateway_watchdog": {"enabled": ib_gateway_watchdog.enabled,
                        "container": ib_gateway_watchdog.container,
                        "last_restart_at": last_ib_gateway_restart_at.isoformat() if last_ib_gateway_restart_at else None},
                    "studio_worker_pool_watchdog": {"enabled": studio_worker_pool_config.enabled,
                                                   "event_driven": True, "reconcile_interval_seconds": 0,
                                                   "retry_failures": worker_pool_retry_failures,
                                                   "next_retry_at": (events.deadlines["worker-pool-retry"].isoformat()
                                                                     if "worker-pool-retry" in events.deadlines else None),
                                                   "last_result": worker_pool_last_result}})
                if once:
                    return
        finally:
            if collector is not None:
                collector.on_change = None
            await events.close()

    async def _run() -> None:
        if collector is not None:
            collector.start_discovery()
        try:
            await _loop()
        finally:
            if collector is not None:
                await collector.stop_discovery()

    try:
        asyncio.run(_run())
        return 0
    except KeyboardInterrupt:
        return 1
    finally:
        if collector is not None:
            collector.stop()


if __name__ == "__main__":
    raise SystemExit(main())


