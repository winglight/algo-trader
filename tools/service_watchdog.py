from __future__ import annotations

import argparse
import asyncio
import http.client as http_client
import importlib
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request


DEFAULT_STATE_PATH = "logs/service_watchdog.state.json"
DEFAULT_SERVICES = (
    "api|http://127.0.0.1:8000/healthz|./scripts/run/backend.sh restart api;"
    "account|http://127.0.0.1:8100/healthz|./scripts/run/backend.sh restart account;"
    "orders|http://127.0.0.1:8101/healthz|./scripts/run/backend.sh restart orders;"
    "market_data|http://127.0.0.1:8102/healthz|./scripts/run/backend.sh restart market_data;"
    "risk|http://127.0.0.1:8103/healthz|./scripts/run/backend.sh restart risk;"
    "strategy|http://127.0.0.1:8104/healthz|./scripts/run/backend.sh restart strategy"
)

_strategy_stream_watchdog_module: Any | None = None
_strategy_stream_watchdog_import_error: str | None = None
_strategy_stream_watchdog_import_reported = False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _env_truthy(value: str | None) -> bool:
    text = (value or "").strip().lower()
    return text in {"1", "true", "yes", "on"}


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


def _load_state() -> dict[str, Any]:
    path = _state_path()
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
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _log(message: str) -> None:
    now = _utc_now().isoformat()
    print(f"[service-watchdog] {now} {message}", flush=True)


@dataclass(frozen=True)
class ServiceTarget:
    name: str
    health_url: str
    restart_command: str | None = None
    restart_mode: str = "command"
    docker_container: str | None = None
    docker_host: str | None = None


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


async def _run_strategy_stream_probe(
    *,
    enabled: bool,
    dom_threshold: float,
    bar_threshold: float,
    max_failures: int,
    restart_mode: str,
    restart_command: str | None,
    restart_cooldown: float,
    post_restart_grace: float,
) -> None:
    global _strategy_stream_watchdog_import_reported
    if not enabled:
        return
    strategy_stream_watchdog = _load_strategy_stream_watchdog()
    if strategy_stream_watchdog is None:
        if (
            not _strategy_stream_watchdog_import_reported
            and _strategy_stream_watchdog_import_error is not None
        ):
            _log(
                "strategy stream probe disabled: failed to import strategy_watchdog "
                f"({_strategy_stream_watchdog_import_error})"
            )
            _strategy_stream_watchdog_import_reported = True
        return

    try:
        await strategy_stream_watchdog.run_once(
            dom_threshold=max(1.0, float(dom_threshold)),
            bar_threshold=max(1.0, float(bar_threshold)),
            restart_mode=restart_mode,
            restart_command=restart_command,
            max_failures=max(1, int(max_failures)),
            restart_cooldown=max(0.0, float(restart_cooldown)),
            post_restart_grace=max(0.0, float(post_restart_grace)),
        )
    except Exception as exc:
        _log(f"strategy stream probe failed: {exc}")


def _load_strategy_stream_watchdog() -> Any | None:
    global _strategy_stream_watchdog_module
    global _strategy_stream_watchdog_import_error

    if _strategy_stream_watchdog_module is not None:
        return _strategy_stream_watchdog_module
    if _strategy_stream_watchdog_import_error is not None:
        return None

    module_path = Path(__file__).with_name("strategy_watchdog.py")
    project_root = str(module_path.parent.parent.resolve())
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    try:
        _strategy_stream_watchdog_module = importlib.import_module("tools.strategy_watchdog")
        return _strategy_stream_watchdog_module
    except Exception as exc:
        import_error = exc

    try:
        spec = importlib.util.spec_from_file_location("tools.strategy_watchdog", module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"unable to load spec from {module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault(spec.name, module)
        spec.loader.exec_module(module)
        _strategy_stream_watchdog_module = module
        return module
    except Exception as fallback_exc:
        _strategy_stream_watchdog_import_error = (
            f"{import_error}; fallback={fallback_exc}"
        )
        return None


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
    targets: list[ServiceTarget] = []
    for raw_entry in text.split(";"):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) < 2:
            _log(f"skip invalid entry: {entry}")
            continue
        name = parts[0]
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

        if restart_mode is None:
            if docker_container:
                restart_mode = "docker"
            elif restart_command:
                restart_mode = "command"
            else:
                restart_mode = "auto"

        if not name or not health_url:
            _log(f"skip incomplete entry: {entry}")
            continue
        if restart_mode == "docker" and not docker_container:
            _log(f"skip entry without docker container: {entry}")
            continue
        if restart_mode in {"command", "auto"} and not restart_command and not docker_container:
            _log(f"skip entry without restart strategy: {entry}")
            continue
        targets.append(
            ServiceTarget(
                name=name,
                health_url=health_url,
                restart_command=restart_command,
                restart_mode=restart_mode,
                docker_container=docker_container,
                docker_host=docker_host,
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

        if not state.seen_healthy:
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
                    f"{target.name} not ready yet (status={result.status_code} error={result.error}); "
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
            f"{target.name} unhealthy #{state.failures}/{max_failures} "
            f"status={result.status_code} error={result.error}"
        )

        if state.failures < max_failures:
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

        restart_desc = (
            f"docker://{target.docker_container}"
            if target.restart_mode == "docker" or (
                target.restart_mode == "auto" and target.docker_container
            )
            else shlex.quote(target.restart_command or "")
        )
        _log(
            f"{target.name} triggering restart via {restart_desc} "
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
                    f"{target.name} restarted by {restart_detail}"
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
            else:
                detail = (
                    f"post-restart health failed status={check_after_restart.status_code} "
                    f"error={check_after_restart.error}"
                )
                _log(f"{target.name} restart validation failed: {detail}")
                state.last_restart_ok = False
                state.last_restart_error = detail
                state.last_error = detail
        else:
            _log(
                f"{target.name} restart failed: {reason or 'unknown error'}"
            )
            state.last_restart_ok = False
            state.last_restart_error = reason or "unknown error"


async def _await_startup_readiness(
    *,
    targets: Sequence[ServiceTarget],
    timeout: float,
    interval: float,
    max_wait: float,
) -> set[str]:
    if max_wait <= 0 or not targets:
        return set()

    started_at = time.monotonic()
    pending = {target.name for target in targets}
    seen_healthy: set[str] = set()
    total = len(pending)

    while pending:
        checks = [asyncio.create_task(_check_health(target, timeout)) for target in targets]
        results = await asyncio.gather(*checks, return_exceptions=True)
        for target, raw_result in zip(targets, results):
            if target.name not in pending:
                continue
            if isinstance(raw_result, Exception):
                continue
            if raw_result.healthy:
                seen_healthy.add(target.name)
                pending.discard(target.name)

        if not pending:
            _log("startup readiness reached; all services reported healthy at least once")
            return seen_healthy

        elapsed = time.monotonic() - started_at
        remaining = max_wait - elapsed
        sample = ", ".join(sorted(pending)[:3])
        suffix = "..." if len(pending) > 3 else ""
        _log(
            "startup readiness pending "
            f"{len(pending)}/{total} service(s): {sample}{suffix}; "
            f"remaining_wait={max(0.0, remaining):.1f}s"
        )
        if remaining <= 0:
            _log(
                "startup readiness wait timed out; entering active monitoring with "
                "failure counters enabled"
            )
            return seen_healthy
        sleep_for = min(max(0.5, interval), remaining)
        await asyncio.sleep(sleep_for)
    return seen_healthy


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch service /healthz endpoints and restart on repeated failures."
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
        help="Watch interval seconds (<=0 means run once).",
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
        "--strategy-stream-enabled",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_STRATEGY_STREAM_ENABLED", "1"),
        help="Run strategy stream resync probe in-process (default: 1).",
    )
    parser.add_argument(
        "--strategy-stream-dom-threshold",
        type=float,
        default=float(os.getenv("WATCHDOG_DOM_THRESHOLD", "120")),
        help="DOM inactivity threshold for strategy stream probe.",
    )
    parser.add_argument(
        "--strategy-stream-bar-threshold",
        type=float,
        default=float(os.getenv("WATCHDOG_BAR_THRESHOLD", "120")),
        help="Bar inactivity threshold for strategy stream probe.",
    )
    parser.add_argument(
        "--strategy-stream-max-failures",
        type=int,
        default=int(os.getenv("WATCHDOG_MAX_FAILURES", "3")),
        help="Resync probe failure window for strategy stream probe.",
    )
    parser.add_argument(
        "--strategy-stream-interval",
        type=float,
        default=float(os.getenv("SERVICE_WATCHDOG_STRATEGY_STREAM_INTERVAL", "300")),
        help="Run strategy stream probe at this interval in seconds (default: 300).",
    )
    parser.add_argument(
        "--strategy-stream-restart-mode",
        type=str,
        default=os.getenv("SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_MODE", "auto"),
        help="Restart mode for strategy stream probe: auto/api/local/docker/disabled.",
    )
    parser.add_argument(
        "--strategy-stream-restart-command",
        type=str,
        default=os.getenv(
            "SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COMMAND",
            "./scripts/run/backend.sh restart strategy",
        ),
        help="Restart command used when strategy stream restart mode resolves to local/command.",
    )
    parser.add_argument(
        "--strategy-stream-restart-cooldown",
        type=float,
        default=float(
            os.getenv(
                "SERVICE_WATCHDOG_STRATEGY_STREAM_RESTART_COOLDOWN",
                os.getenv("WATCHDOG_RESTART_COOLDOWN", "600"),
            )
        ),
        help="Minimum seconds between strategy stream probe restarts.",
    )
    parser.add_argument(
        "--strategy-stream-post-restart-grace",
        type=float,
        default=float(
            os.getenv(
                "SERVICE_WATCHDOG_STRATEGY_STREAM_POST_RESTART_GRACE",
                os.getenv("WATCHDOG_POST_RESTART_GRACE", "180"),
            )
        ),
        help="Grace period after strategy stream probe restart where stale checks are skipped.",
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
    strategy_stream_enabled = _env_truthy(str(args.strategy_stream_enabled))
    strategy_stream_dom_threshold = max(1.0, float(args.strategy_stream_dom_threshold))
    strategy_stream_bar_threshold = max(1.0, float(args.strategy_stream_bar_threshold))
    strategy_stream_max_failures = max(1, int(args.strategy_stream_max_failures))
    strategy_stream_interval = max(1.0, float(args.strategy_stream_interval))
    strategy_stream_restart_mode = str(args.strategy_stream_restart_mode or "auto").strip()
    strategy_stream_restart_command = (
        str(args.strategy_stream_restart_command).strip()
        if args.strategy_stream_restart_command is not None
        else None
    )
    strategy_stream_restart_cooldown = max(0.0, float(args.strategy_stream_restart_cooldown))
    strategy_stream_post_restart_grace = max(
        0.0, float(args.strategy_stream_post_restart_grace)
    )
    interval = float(args.interval)
    startup_delay = max(0.0, float(args.startup_delay))
    startup_max_wait = max(0.0, float(args.startup_max_wait))

    loaded = _load_state()
    states, reset_count = _restore_states(loaded.get("services"), reset_failures=True)
    if reset_count > 0:
        _log(f"reset persisted failure counters for {reset_count} service(s) on startup")

    _log(
        "watching targets: "
        + ", ".join(f"{target.name}={target.health_url}" for target in targets)
    )
    if strategy_stream_enabled:
        _log(
            "strategy stream probe enabled "
            f"(dom_threshold={strategy_stream_dom_threshold:.1f}s, "
            f"bar_threshold={strategy_stream_bar_threshold:.1f}s, "
            f"max_failures={strategy_stream_max_failures}, "
            f"interval={strategy_stream_interval:.1f}s, "
            f"restart_mode={strategy_stream_restart_mode}, "
            f"restart_cooldown={strategy_stream_restart_cooldown:.1f}s)"
        )

    async def _loop() -> None:
        next_strategy_stream_probe_at: float = 0.0
        if startup_delay > 0:
            _log(f"startup delay {startup_delay:.1f}s")
            await asyncio.sleep(startup_delay)
        if startup_max_wait > 0:
            _log(
                "startup readiness wait enabled "
                f"(max_wait={startup_max_wait:.1f}s)"
            )
            ready_targets = await _await_startup_readiness(
                targets=targets,
                timeout=timeout,
                interval=max(1.0, interval),
                max_wait=startup_max_wait,
            )
            for target_name in ready_targets:
                states.setdefault(target_name, ServiceState()).seen_healthy = True

        while True:
            await _run_once(
                targets=targets,
                states=states,
                timeout=timeout,
                check_interval=max(1.0, interval),
                max_failures=max_failures,
                restart_timeout=restart_timeout,
                restart_cooldown=restart_cooldown,
                post_restart_grace=post_restart_grace,
                min_uptime_before_restart=min_uptime_before_restart,
                min_unhealthy_duration=min_unhealthy_duration,
            )
            if strategy_stream_enabled:
                now_monotonic = time.monotonic()
                should_run_probe = (
                    interval <= 0
                    or next_strategy_stream_probe_at <= 0.0
                    or now_monotonic >= next_strategy_stream_probe_at
                )
                if should_run_probe:
                    await _run_strategy_stream_probe(
                        enabled=strategy_stream_enabled,
                        dom_threshold=strategy_stream_dom_threshold,
                        bar_threshold=strategy_stream_bar_threshold,
                        max_failures=strategy_stream_max_failures,
                        restart_mode=strategy_stream_restart_mode,
                        restart_command=strategy_stream_restart_command,
                        restart_cooldown=strategy_stream_restart_cooldown,
                        post_restart_grace=strategy_stream_post_restart_grace,
                    )
                    next_strategy_stream_probe_at = now_monotonic + strategy_stream_interval
            _save_state(
                {
                    "updated_at": _utc_now().isoformat(),
                    "services": {
                        target.name: states.setdefault(target.name, ServiceState()).to_payload()
                        for target in targets
                    },
                    "config": {
                        "interval": interval,
                        "timeout": timeout,
                        "max_failures": max_failures,
                        "restart_timeout": restart_timeout,
                        "restart_cooldown": restart_cooldown,
                        "post_restart_grace": post_restart_grace,
                        "min_uptime_before_restart": min_uptime_before_restart,
                        "min_unhealthy_duration": min_unhealthy_duration,
                        "strategy_stream_enabled": strategy_stream_enabled,
                        "strategy_stream_dom_threshold": strategy_stream_dom_threshold,
                        "strategy_stream_bar_threshold": strategy_stream_bar_threshold,
                        "strategy_stream_max_failures": strategy_stream_max_failures,
                        "strategy_stream_interval": strategy_stream_interval,
                        "strategy_stream_restart_mode": strategy_stream_restart_mode,
                        "strategy_stream_restart_command": strategy_stream_restart_command,
                        "strategy_stream_restart_cooldown": strategy_stream_restart_cooldown,
                        "strategy_stream_post_restart_grace": strategy_stream_post_restart_grace,
                    },
                }
            )
            if interval <= 0:
                break
            await asyncio.sleep(interval)

    try:
        asyncio.run(_loop())
        return 0
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
