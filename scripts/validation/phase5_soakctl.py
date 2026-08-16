#!/usr/bin/env python3
"""Start and inspect the Phase 5 soak recorder as a detached container process."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Sequence


RUN_ID_PATTERN = re.compile(r"^phase5-gate-f-flat-soak-[A-Za-z0-9][A-Za-z0-9._-]*$")
RECORDER_PATH = "scripts/validation/phase5_soak.py"
PROCESS_PROBE = r"""
import json
from pathlib import Path

matches = []
for entry in Path('/proc').iterdir():
    if not entry.name.isdigit():
        continue
    try:
        argv = (entry / 'cmdline').read_bytes().split(b'\0')
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
    decoded = [part.decode('utf-8', 'replace') for part in argv if part]
    if 'scripts/validation/phase5_soak.py' not in decoded:
        continue
    matches.append({'pid': int(entry.name), 'argv': decoded})
print(json.dumps(matches, separators=(',', ':')))
""".strip()


class SoakControlError(RuntimeError):
    """Raised when a soak lifecycle precondition is not satisfied."""


def _run(command: list[str], *, timeout: float = 15) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SoakControlError(f"command failed: {command[0]}: {exc}") from exc


def _json_url(url: str, *, timeout: float = 5) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise SoakControlError(f"preflight request failed: {url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SoakControlError(f"preflight response must be an object: {url}")
    return payload


def _container_state(container: str) -> dict[str, Any]:
    result = _run(["docker", "inspect", container, "--format", "{{json .State}}"])
    if result.returncode != 0:
        raise SoakControlError(result.stderr.strip() or f"container not found: {container}")
    try:
        state = json.loads(result.stdout)
    except ValueError as exc:
        raise SoakControlError("docker inspect returned invalid JSON") from exc
    return state


def _recorder_processes(container: str) -> list[dict[str, Any]]:
    state = _container_state(container)
    if not state.get("Running"):
        return []
    result = _run(["docker", "exec", container, "python", "-c", PROCESS_PROBE])
    if result.returncode != 0:
        raise SoakControlError(result.stderr.strip() or "unable to inspect recorder process")
    try:
        processes = json.loads(result.stdout)
    except ValueError as exc:
        raise SoakControlError("recorder process probe returned invalid JSON") from exc
    return list(processes) if isinstance(processes, list) else []


def _run_id_from_process(process: dict[str, Any]) -> str | None:
    argv = list(process.get("argv") or [])
    try:
        return str(argv[argv.index("--run-id") + 1])
    except (ValueError, IndexError):
        return None


def _require_start_preflight(args: argparse.Namespace) -> None:
    license_snapshot = _json_url(args.license_url)
    if license_snapshot.get("license_state") != "active":
        raise SoakControlError(
            "Cloud membership must be active before Gate F soak; "
            f"observed {license_snapshot.get('license_state') or 'unknown'}"
        )

    state = _container_state(args.container)
    health = dict(state.get("Health") or {})
    if not state.get("Running") or health.get("Status") != "healthy":
        raise SoakControlError(
            f"Broker Runner container must be running and healthy; observed "
            f"running={bool(state.get('Running'))} health={health.get('Status') or 'none'}"
        )

    connection = _json_url(f"{args.base_url.rstrip('/')}/broker/connection")
    contexts = dict((connection.get("diagnostics") or {}).get("contexts") or {})
    observed = {
        name: (contexts.get(name) or {}).get("state")
        for name in ("CRYPTO_SPOT", "CRYPTO_PERPETUAL")
    }
    if connection.get("state") != "trading_ready" or any(
        state != "trading_ready" for state in observed.values()
    ):
        raise SoakControlError(
            "unified adapter and both internal contexts must be trading_ready; "
            f"adapter={connection.get('state')} contexts={observed}"
        )

    processes = _recorder_processes(args.container)
    if processes:
        active = [_run_id_from_process(item) or "unknown" for item in processes]
        raise SoakControlError(f"another Phase 5 soak recorder is already running: {active}")


def _evidence_path(args: argparse.Namespace) -> Path:
    return Path(args.evidence_root) / args.run_id / "evidence.jsonl"


def _read_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events


def _status(args: argparse.Namespace) -> dict[str, Any]:
    state = _container_state(args.container)
    processes = _recorder_processes(args.container) if state.get("Running") else []
    matching = [
        item for item in processes if _run_id_from_process(item) == args.run_id
    ]
    events = _read_events(_evidence_path(args))
    return {
        "runId": args.run_id,
        "container": args.container,
        "containerRunning": bool(state.get("Running")),
        "containerHealth": (state.get("Health") or {}).get("Status"),
        "recorderRunning": bool(matching),
        "recorderPids": [item.get("pid") for item in matching],
        "eventCount": len(events),
        "lastEvent": events[-1] if events else None,
        "evidence": str(_evidence_path(args)),
    }


def _start(args: argparse.Namespace) -> dict[str, Any]:
    _require_start_preflight(args)
    evidence = _evidence_path(args)
    if evidence.exists():
        raise SoakControlError(f"evidence already exists for run id: {args.run_id}")

    command = [
        "docker",
        "exec",
        "--detach",
        "--workdir",
        "/app",
        args.container,
        "python",
        RECORDER_PATH,
        "--run-id",
        args.run_id,
        "--duration-seconds",
        str(args.duration_seconds),
        "--interval-seconds",
        str(args.interval_seconds),
        "--request-timeout-seconds",
        str(args.request_timeout_seconds),
        "--max-outage-seconds",
        str(args.max_outage_seconds),
        "--minimum-funding-boundaries",
        str(args.minimum_funding_boundaries),
    ]
    result = _run(command)
    if result.returncode != 0:
        raise SoakControlError(result.stderr.strip() or "failed to start detached recorder")

    deadline = time.monotonic() + args.startup_timeout_seconds
    while time.monotonic() < deadline:
        status = _status(args)
        if status["recorderRunning"] and status["eventCount"] > 0:
            return status
        if not status["recorderRunning"]:
            break
        time.sleep(0.25)
    raise SoakControlError("detached recorder did not remain running and emit startup evidence")


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("start", "status"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--container", default="algo-trader-broker-runner")
    parser.add_argument("--base-url", default="http://127.0.0.1:8115")
    parser.add_argument(
        "--license-url",
        default="http://127.0.0.1:8000/api/license/environment/current",
    )
    parser.add_argument("--evidence-root", default="logs/phase5")
    parser.add_argument("--duration-seconds", type=int, default=72 * 60 * 60)
    parser.add_argument("--interval-seconds", type=int, default=60)
    parser.add_argument("--request-timeout-seconds", type=float, default=30)
    parser.add_argument("--max-outage-seconds", type=int, default=120)
    parser.add_argument("--minimum-funding-boundaries", type=int, default=6)
    parser.add_argument("--startup-timeout-seconds", type=float, default=15)
    args = parser.parse_args(argv)
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        parser.error("run id must use the phase5-gate-f-flat-soak-* namespace")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        payload = _start(args) if args.command == "start" else _status(args)
    except SoakControlError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps({"ok": True, **payload}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
