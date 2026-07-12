from __future__ import annotations

import argparse
import asyncio
import http.client as http_client
import json
import os
import random
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import urllib.parse
import urllib.request
import urllib.error


DEFAULT_API_URL = "http://localhost:8000"
DEFAULT_STATE_PATH = "logs/strategy_watchdog.state.json"
RESTART_REQUEST_REASON = "strategy_watchdog_stalled_streams"
RESTART_REQUEST_SOURCE = "strategy-watchdog:auto-recovery"
_NEXT_RUNTIME_PROBE_AT: dict[str, float] = {}


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _state_path() -> Path:
    override = os.getenv("WATCHDOG_STATE_PATH")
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
        if isinstance(payload, dict):
            return payload
    except Exception:
        return {}
    return {}


def _save_state(state: Mapping[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _env_truthy(value: str | None) -> bool:
    text = (value or "").strip().lower()
    return text in {"1", "true", "yes", "on"}


def _reset_persisted_failures_on_start() -> None:
    if _env_truthy(os.getenv("WATCHDOG_CARRY_FAILURES")):
        return
    state = _load_state()
    raw_failures = state.get("failures")
    try:
        failures = int(raw_failures or 0)
    except (TypeError, ValueError):
        failures = 0
    if failures <= 0:
        return
    state["failures"] = 0
    state["last_failure_at"] = None
    state["next_resync_at"] = None
    _save_state(state)
    print(
        f"[watchdog] reset persisted failures on startup: {failures} -> 0"
    )


@dataclass
class StrategyStreamState:
    identifier: str
    name: str
    last_dom_at: datetime | None = None
    last_bar_at: datetime | None = None
    bar_interval_seconds: float | None = None

    def inactivity_seconds(self, kind: str) -> float | None:
        now = _utc_now()
        if kind == "dom":
            ts = self.last_dom_at
        elif kind == "bar":
            ts = self.last_bar_at
        else:
            return None
        if ts is None:
            return None
        return max(0.0, (now - ts).total_seconds())


_INTERVAL_PATTERN = re.compile(r"^\s*(\d+)\s*([smhdwMySMHDWY])\s*$")


def _interval_to_seconds(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.startswith("bar_"):
        text = text[4:]
    match = _INTERVAL_PATTERN.match(text)
    if match is None:
        return None
    amount = int(match.group(1))
    if amount <= 0:
        return None
    unit = match.group(2)
    seconds_map = {
        "s": 1.0,
        "S": 1.0,
        "m": 60.0,
        "h": 3600.0,
        "H": 3600.0,
        "d": 86400.0,
        "D": 86400.0,
        "w": 604800.0,
        "W": 604800.0,
        "M": 2592000.0,
        "y": 31536000.0,
        "Y": 31536000.0,
    }
    scale = seconds_map.get(unit)
    if scale is None:
        return None
    return amount * scale


def _extract_strategy_interval_seconds(entry: Mapping[str, Any]) -> float | None:
    direct_candidates = (
        entry.get("interval"),
        entry.get("timeframe"),
        entry.get("bar_interval"),
        entry.get("candle_interval"),
    )
    for candidate in direct_candidates:
        seconds = _interval_to_seconds(candidate)
        if seconds is not None:
            return seconds
    intervals = entry.get("intervals") or entry.get("timeframes")
    if isinstance(intervals, Sequence) and not isinstance(intervals, (str, bytes)):
        for candidate in intervals:
            seconds = _interval_to_seconds(candidate)
            if seconds is not None:
                return seconds

    params = entry.get("parameters")
    if isinstance(params, Sequence) and not isinstance(params, (str, bytes)):
        for param in params:
            if not isinstance(param, Mapping):
                continue
            name = param.get("name")
            if not isinstance(name, str):
                continue
            key = name.strip().lower()
            if key in {
                "interval",
                "timeframe",
                "bar_interval",
                "bar_timeframe",
                "candle_interval",
                "candle_timeframe",
            }:
                candidate = param.get("value") or param.get("default")
                seconds = _interval_to_seconds(candidate)
                if seconds is not None:
                    return seconds
            if key in {"intervals", "timeframes", "intervals2", "timeframes2"}:
                candidate = param.get("value") or param.get("default")
                if isinstance(candidate, Sequence) and not isinstance(
                    candidate, (str, bytes)
                ):
                    for value in candidate:
                        seconds = _interval_to_seconds(value)
                        if seconds is not None:
                            return seconds

    config = entry.get("config")
    if isinstance(config, Mapping):
        config_candidates = (
            config.get("interval"),
            config.get("timeframe"),
            config.get("bar_interval"),
            config.get("candle_interval"),
        )
        for candidate in config_candidates:
            seconds = _interval_to_seconds(candidate)
            if seconds is not None:
                return seconds
    return None


def _effective_bar_threshold_seconds(
    *,
    baseline: float,
    interval_seconds: float | None,
) -> float:
    if interval_seconds is None:
        return baseline
    interval = max(1.0, float(interval_seconds))
    buffer = min(300.0, max(30.0, interval * 0.5))
    derived = interval * 2.0 + buffer
    return max(baseline, derived)


async def _fetch_json(url: str, *, timeout: float = 5.0) -> Any:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read().decode("utf-8")
    except Exception as exc:
        print(f"[watchdog] GET {url} failed: {exc}", file=sys.stderr)
        return None
    try:
        return json.loads(data)
    except Exception:
        return None


async def _post_json(
    url: str,
    payload: Mapping[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> bool:
    data = json.dumps(payload or {}).encode("utf-8")
    try:
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            if int(code) // 100 != 2:
                return False
            return True
    except Exception as exc:
        print(f"[watchdog] POST {url} failed: {exc}", file=sys.stderr)
        return False


def _strategy_api_base() -> str:
    api_url = (
        os.getenv("STRATEGY_WATCHDOG_API_URL")
        or os.getenv("STRATEGY_SERVICE_URL")
        or os.getenv("API_SERVICE_URL")
        or DEFAULT_API_URL
    )
    return api_url.rstrip("/")


def _extract_telemetry(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    runtime = payload.get("runtime")
    if isinstance(runtime, Mapping):
        telemetry = runtime.get("telemetry")
        if isinstance(telemetry, Mapping):
            return telemetry
    snapshot = payload.get("snapshot")
    if isinstance(snapshot, Mapping):
        return snapshot
    runtime_snapshot = payload.get("runtime_snapshot")
    if isinstance(runtime_snapshot, Mapping):
        snapshot_candidate = runtime_snapshot.get("snapshot")
        if isinstance(snapshot_candidate, Mapping):
            return snapshot_candidate
    return None


def _extract_stream_timestamps(
    telemetry: Mapping[str, Any] | None
) -> tuple[datetime | None, datetime | None]:
    if not isinstance(telemetry, Mapping):
        return None, None
    summary = telemetry.get("summary")
    data_label = None
    if isinstance(summary, Mapping):
        data_label = summary.get("data_label") or summary.get("data_label_display")
    data_push = telemetry.get("data_push")
    last_data_ts = None
    if isinstance(data_push, Mapping):
        last_data_ts = _parse_timestamp(data_push.get("last_data_timestamp"))
    last_bar_at = None
    phases = telemetry.get("phases") or telemetry.get("phase_states")
    if isinstance(phases, Sequence):
        for phase in phases:
            if not isinstance(phase, Mapping):
                continue
            if phase.get("name") != "subscription":
                continue
            metrics = phase.get("metrics")
            if not isinstance(metrics, Mapping):
                continue
            candidate = metrics.get("last_bar_at") or metrics.get("last_bar_timestamp")
            last_bar_at = _parse_timestamp(candidate) or last_bar_at
    last_dom_at = None
    label_text = str(data_label or "").lower()
    if "candle" in label_text or "bar" in label_text or "kline" in label_text:
        last_bar_at = last_bar_at or last_data_ts
    elif "dom" in label_text or "depth" in label_text:
        last_dom_at = last_data_ts
    if last_dom_at is None and last_bar_at is None:
        last_bar_at = last_data_ts
    return last_dom_at, last_bar_at


async def _fetch_runtime_state(
    strategy_id: str,
    name: str,
    base: str,
    *,
    bar_interval_seconds: float | None = None,
) -> StrategyStreamState | None:
    url = f"{base}/strategies/{strategy_id}/runtime"
    payload = await _fetch_json(url)
    if not isinstance(payload, Mapping):
        return None
    telemetry = _extract_telemetry(payload)
    last_dom_at, last_bar_at = _extract_stream_timestamps(telemetry)
    return StrategyStreamState(
        identifier=str(strategy_id),
        name=name,
        last_dom_at=last_dom_at,
        last_bar_at=last_bar_at,
        bar_interval_seconds=bar_interval_seconds,
    )


async def _collect_strategy_states() -> list[StrategyStreamState]:
    base = _strategy_api_base()
    url = f"{base}/strategies"
    payload = await _fetch_json(url)
    if not isinstance(payload, Mapping):
        return []
    items = payload.get("strategies")
    if not isinstance(items, Sequence):
        return []
    tasks: list[tuple[str, float, asyncio.Future[StrategyStreamState | None]]] = []
    active_strategy_ids: set[str] = set()
    now_monotonic = time.monotonic()
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        # The list endpoint contains persisted strategies as well as active
        # runtimes. A runtime snapshot is only defined for an active strategy,
        # so probing inactive entries would produce an expected 404 each cycle.
        if entry.get("active") is not True:
            continue
        strategy_id = entry.get("id") or entry.get("strategy_id")
        name = str(entry.get("name") or entry.get("title") or "").strip()
        if strategy_id is None or not name:
            continue
        interval_seconds = _extract_strategy_interval_seconds(entry)
        # A runtime snapshot can only establish bar-stream health when the
        # strategy declares its real candle interval. Probe once per interval,
        # not at the service watchdog's generic health-check cadence.
        if interval_seconds is None:
            continue
        identifier = str(strategy_id)
        active_strategy_ids.add(identifier)
        if now_monotonic < _NEXT_RUNTIME_PROBE_AT.get(identifier, 0.0):
            continue
        tasks.append(
            (
                identifier,
                interval_seconds,
                asyncio.ensure_future(
                    _fetch_runtime_state(
                        identifier,
                        name,
                        base,
                        bar_interval_seconds=interval_seconds,
                    )
                ),
            )
        )
    for identifier in tuple(_NEXT_RUNTIME_PROBE_AT):
        if identifier not in active_strategy_ids:
            _NEXT_RUNTIME_PROBE_AT.pop(identifier, None)
    if not tasks:
        return []
    results = await asyncio.gather(*(task for _, _, task in tasks), return_exceptions=True)
    states: list[StrategyStreamState] = []
    for (identifier, interval_seconds, _), result in zip(tasks, results):
        if isinstance(result, StrategyStreamState):
            states.append(result)
            _NEXT_RUNTIME_PROBE_AT[identifier] = now_monotonic + interval_seconds
    return states


async def _refresh_strategy_streams(
    *,
    strategies: Iterable[StrategyStreamState],
    kinds: Sequence[str],
) -> dict[str, bool]:
    base = _strategy_api_base()
    outcomes: dict[str, bool] = {}
    for state in strategies:
        url = f"{base}/strategies/{state.identifier}/subscription/resync"
        ok = await _post_json(url, payload={})
        outcomes[state.name] = ok
        status = "ok" if ok else "failed"
        suffix = ",".join(kinds) if kinds else "all"
        print(f"[watchdog] resync subscription ({suffix}) for strategy={state.name}: {status}")
    return outcomes


def _resolve_restart_mode(requested: str | None) -> str:
    if requested:
        return requested.lower().strip()
    return "auto"


def _docker_config() -> tuple[str | None, str | None]:
    container = os.getenv("STRATEGY_SERVICE_REGISTRY_DOCKER_CONTAINER")
    host = os.getenv("STRATEGY_SERVICE_REGISTRY_DOCKER_HOST")
    return container, host


def _restart_via_command(command: str) -> bool:
    if not command:
        return False
    try:
        result = subprocess.run(
            command,
            shell=True,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except Exception as exc:
        print(f"[watchdog] local restart command failed: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(
            f"[watchdog] local restart command exited {result.returncode}: {result.stderr}",
            file=sys.stderr,
        )
        return False
    return True


def _restart_via_docker(container: str) -> bool:
    if not container:
        return False
    _, host = _docker_config()
    if _restart_via_docker_api(container, host):
        return True
    try:
        result = subprocess.run(
            ["docker", "restart", container],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except Exception as exc:
        print(f"[watchdog] docker restart failed: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(
            f"[watchdog] docker restart exited {result.returncode}: {result.stderr}",
            file=sys.stderr,
        )
        return False
    return True


class _UnixSocketHTTPConnection(http_client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


def _restart_via_docker_api(container: str, host: str | None) -> bool:
    container = container.strip()
    if not container:
        return False

    endpoint = (host or "").strip() or "unix:///var/run/docker.sock"
    path = f"/containers/{urllib.parse.quote(container, safe='')}/restart"

    if endpoint.startswith("unix://"):
        socket_path = endpoint[len("unix://") :] or "/var/run/docker.sock"
        conn = _UnixSocketHTTPConnection(socket_path, timeout=8.0)
        try:
            conn.request("POST", path)
            resp = conn.getresponse()
            resp.read()
            if 200 <= int(resp.status) < 300:
                return True
            print(
                f"[watchdog] docker api restart failed: status={resp.status}",
                file=sys.stderr,
            )
            return False
        except Exception as exc:
            print(f"[watchdog] docker api restart failed: {exc}", file=sys.stderr)
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    base = endpoint if "://" in endpoint else f"http://{endpoint}"
    url = f"{base.rstrip('/')}{path}"
    req = urllib.request.Request(url, method="POST", data=b"")
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            status = int(getattr(resp, "status", 200))
            resp.read()
        if 200 <= status < 300:
            return True
        print(f"[watchdog] docker api restart failed: status={status}", file=sys.stderr)
        return False
    except urllib.error.HTTPError as exc:
        print(f"[watchdog] docker api restart failed: status={exc.code}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"[watchdog] docker api restart failed: {exc}", file=sys.stderr)
        return False


async def _restart_via_api() -> bool:
    base = _strategy_api_base()
    url = f"{base}/services/strategy/restart"
    return await _post_json(
        url,
        payload={
            "reason": RESTART_REQUEST_REASON,
            "source": RESTART_REQUEST_SOURCE,
        },
    )


async def _restart_strategy_service(
    *,
    mode: str,
    restart_command: str | None,
) -> bool:
    container, _ = _docker_config()
    command = restart_command or "./scripts/run/restart_strategy.sh"

    if mode == "auto":
        if await _restart_via_api():
            return True
        if container and _restart_via_docker(container):
            return True
        if command:
            return _restart_via_command(command)
        return False

    if mode == "docker":
        if not container:
            print("[watchdog] docker restart requested but container not configured", file=sys.stderr)
            return False
        return _restart_via_docker(container)

    if mode == "api":
        ok = await _restart_via_api()
        if ok:
            return True
        if container and _restart_via_docker(container):
            return True
        if command:
            return _restart_via_command(command)
        return False

    if mode in {"local", "command"}:
        return _restart_via_command(command)

    if mode == "disabled":
        print("[watchdog] restart mode disabled", file=sys.stderr)
        return False

    return False


async def run_once(
    *,
    dom_threshold: float,
    bar_threshold: float,
    restart_mode: str,
    restart_command: str | None,
    max_failures: int,
    restart_cooldown: float,
    post_restart_grace: float,
) -> int:
    resolved_restart_mode = _resolve_restart_mode(restart_mode)
    now = _utc_now()
    watchdog_state = _load_state()
    grace_until = _parse_timestamp(watchdog_state.get("restart_grace_until"))
    if grace_until is not None and now < grace_until:
        remaining = (grace_until - now).total_seconds()
        print(f"[watchdog] restart grace active; skip checks for {remaining:.1f}s")
        return 0

    states = await _collect_strategy_states()
    if not states:
        print("[watchdog] no strategy runtime states found")
        if watchdog_state.get("failures"):
            watchdog_state["failures"] = 0
            watchdog_state["last_failure_at"] = None
            watchdog_state["next_resync_at"] = None
            _save_state(watchdog_state)
        return 0
    stalled_dom: list[StrategyStreamState] = []
    stalled_bar: list[StrategyStreamState] = []
    for stream_state in states:
        dom_inactive = stream_state.inactivity_seconds("dom")
        bar_inactive = stream_state.inactivity_seconds("bar")
        if dom_inactive is not None and dom_inactive >= dom_threshold:
            stalled_dom.append(stream_state)
        effective_bar_threshold = _effective_bar_threshold_seconds(
            baseline=bar_threshold,
            interval_seconds=stream_state.bar_interval_seconds,
        )
        if bar_inactive is not None and bar_inactive >= effective_bar_threshold:
            stalled_bar.append(stream_state)
    if not stalled_dom and not stalled_bar:
        print("[watchdog] all strategy streams are healthy")
        if watchdog_state.get("failures"):
            watchdog_state["failures"] = 0
            watchdog_state["last_failure_at"] = None
            watchdog_state["next_resync_at"] = None
            _save_state(watchdog_state)
        return 0

    if stalled_dom:
        names = ", ".join(s.name for s in stalled_dom)
        print(f"[watchdog] stalled DOM streams detected for: {names}")
    if stalled_bar:
        names = ", ".join(s.name for s in stalled_bar)
        print(f"[watchdog] stalled bar streams detected for: {names}")

    failures = int(watchdog_state.get("failures") or 0) + 1
    watchdog_state["failures"] = failures
    watchdog_state["last_failure_at"] = now.isoformat()

    next_resync_raw = _parse_timestamp(watchdog_state.get("next_resync_at"))
    if next_resync_raw is not None and now < next_resync_raw:
        remaining = (next_resync_raw - now).total_seconds()
        print(f"[watchdog] resync skipped; next retry in {remaining:.1f}s")
    else:
        jitter = random.uniform(0.1, 0.6)
        await asyncio.sleep(jitter)
        target_map: dict[str, StrategyStreamState] = {}
        for entry in stalled_dom:
            target_map[entry.identifier] = entry
        for entry in stalled_bar:
            target_map[entry.identifier] = entry
        kinds = tuple(
            kind for kind, items in (("dom", stalled_dom), ("bar", stalled_bar)) if items
        )
        refresh_outcomes = await _refresh_strategy_streams(
            strategies=target_map.values(),
            kinds=kinds,
        )
        if any(refresh_outcomes.values()):
            print(
                "[watchdog] resync accepted by strategy service; "
                "clearing escalation counter and skipping restart"
            )
            watchdog_state["failures"] = 0
            watchdog_state["last_failure_at"] = None
            backoff = min(300.0, max(60.0, bar_threshold))
            watchdog_state["next_resync_at"] = (now + timedelta(seconds=backoff)).isoformat()
            _save_state(watchdog_state)
            return 1
        backoff = min(300.0, 30.0 * (2 ** max(0, failures - 1)))
        watchdog_state["next_resync_at"] = (now + timedelta(seconds=backoff)).isoformat()

    restarted = False
    if failures >= max_failures and resolved_restart_mode != "disabled":
        last_restart_at = _parse_timestamp(watchdog_state.get("last_restart_at"))
        if last_restart_at is not None and restart_cooldown > 0:
            elapsed = (now - last_restart_at).total_seconds()
            if elapsed < restart_cooldown:
                remaining = restart_cooldown - elapsed
                print(
                    f"[watchdog] restart skipped due to cooldown "
                    f"({remaining:.1f}s remaining)"
                )
                _save_state(watchdog_state)
                return 1
        restarted = await _restart_strategy_service(
            mode=resolved_restart_mode,
            restart_command=restart_command,
        )
        status = "ok" if restarted else "failed"
        print(f"[watchdog] restart strategy service via {resolved_restart_mode}: {status}")
        if restarted:
            watchdog_state["failures"] = 0
            restart_at = _utc_now()
            watchdog_state["last_restart_at"] = restart_at.isoformat()
            if post_restart_grace > 0:
                watchdog_state["restart_grace_until"] = (
                    restart_at + timedelta(seconds=post_restart_grace)
                ).isoformat()
            else:
                watchdog_state["restart_grace_until"] = None
            watchdog_state["next_resync_at"] = None

    _save_state(watchdog_state)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strategy stream watchdog for DOM/bar inactivity")
    parser.add_argument(
        "--dom-threshold",
        type=float,
        default=120.0,
        help="DOM stream inactivity threshold in seconds (default: 120)",
    )
    parser.add_argument(
        "--bar-threshold",
        type=float,
        default=120.0,
        help="Bar stream inactivity threshold in seconds (default: 120)",
    )
    parser.add_argument(
        "--restart-mode",
        type=str,
        default=os.getenv("WATCHDOG_RESTART_MODE", "auto"),
        help="Restart mode: auto/api/local/docker/disabled",
    )
    parser.add_argument(
        "--restart-command",
        type=str,
        default=os.getenv("WATCHDOG_RESTART_COMMAND"),
        help="Local restart command when restart mode is local",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=int(os.getenv("WATCHDOG_MAX_FAILURES", "3")),
        help="Number of consecutive failures before restart (default: 3)",
    )
    parser.add_argument(
        "--restart-cooldown",
        type=float,
        default=float(os.getenv("WATCHDOG_RESTART_COOLDOWN", "600")),
        help="Minimum seconds between successful restart requests (default: 600)",
    )
    parser.add_argument(
        "--post-restart-grace",
        type=float,
        default=float(os.getenv("WATCHDOG_POST_RESTART_GRACE", "180")),
        help="Grace period after restart where stale checks are skipped (default: 180)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.0,
        help="Run in a loop with specified interval in seconds (default: 0, run once)",
    )
    parser.add_argument(
        "--startup-delay",
        type=float,
        default=0.0,
        help="Delay in seconds before first check (default: 0)",
    )
    args = parser.parse_args(argv)
    _reset_persisted_failures_on_start()

    async def _run_loop() -> None:
        if args.startup_delay > 0:
            print(f"[watchdog] waiting {args.startup_delay}s before starting...")
            await asyncio.sleep(args.startup_delay)

        while True:
            try:
                await run_once(
                    dom_threshold=float(args.dom_threshold),
                    bar_threshold=float(args.bar_threshold),
                    restart_mode=str(args.restart_mode),
                    restart_command=args.restart_command,
                    max_failures=int(args.max_failures),
                    restart_cooldown=max(0.0, float(args.restart_cooldown)),
                    post_restart_grace=max(0.0, float(args.post_restart_grace)),
                )
            except Exception as exc:
                print(f"[watchdog] unexpected error: {exc}", file=sys.stderr)

            if args.interval <= 0:
                break
            await asyncio.sleep(args.interval)

    try:
        asyncio.run(_run_loop())
        return 0
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
