from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

import urllib.request
import urllib.error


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


@dataclass
class StrategyStreamState:
    identifier: str
    name: str
    last_dom_at: datetime | None = None
    last_bar_at: datetime | None = None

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
        req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            if int(code) // 100 != 2:
                return False
            return True
    except Exception as exc:
        print(f"[watchdog] POST {url} failed: {exc}", file=sys.stderr)
        return False


def _strategy_api_base() -> str:
    api_url = os.getenv("API_SERVICE_URL") or "http://localhost:8000"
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


def _extract_stream_timestamps(telemetry: Mapping[str, Any] | None) -> tuple[datetime | None, datetime | None]:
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
    strategy_id: str, name: str, base: str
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
    tasks: list[asyncio.Future[StrategyStreamState | None]] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        strategy_id = entry.get("id") or entry.get("strategy_id")
        name = str(entry.get("name") or entry.get("title") or "").strip()
        if strategy_id is None or not name:
            continue
        tasks.append(asyncio.ensure_future(_fetch_runtime_state(str(strategy_id), name, base)))
    if not tasks:
        return []
    results = await asyncio.gather(*tasks, return_exceptions=True)
    states: list[StrategyStreamState] = []
    for result in results:
        if isinstance(result, StrategyStreamState):
            states.append(result)
    return states


async def _refresh_strategy_streams(
    *,
    strategies: Iterable[StrategyStreamState],
    kinds: Sequence[str],
) -> None:
    base = _strategy_api_base()
    for state in strategies:
        url = f"{base}/strategies/{state.identifier}/subscription/resync"
        ok = await _post_json(url, payload={})
        status = "ok" if ok else "failed"
        suffix = ",".join(kinds) if kinds else "all"
        print(f"[watchdog] resync subscription ({suffix}) for strategy={state.name}: {status}")


async def _restart_strategy_service() -> None:
    base = _strategy_api_base()
    url = f"{base}/services/strategy/restart"
    ok = await _post_json(url, payload={})
    status = "ok" if ok else "failed"
    print(f"[watchdog] restart strategy service via API: {status}")


async def run_once(
    *,
    dom_threshold: float,
    bar_threshold: float,
    restart_on_failure: bool,
) -> int:
    states = await _collect_strategy_states()
    if not states:
        print("[watchdog] no strategy runtime states found")
        return 0
    stalled_dom: list[StrategyStreamState] = []
    stalled_bar: list[StrategyStreamState] = []
    for state in states:
        dom_inactive = state.inactivity_seconds("dom")
        bar_inactive = state.inactivity_seconds("bar")
        if dom_inactive is not None and dom_inactive >= dom_threshold:
            stalled_dom.append(state)
        if bar_inactive is not None and bar_inactive >= bar_threshold:
            stalled_bar.append(state)
    if not stalled_dom and not stalled_bar:
        print("[watchdog] all strategy streams are healthy")
        return 0
    if stalled_dom:
        names = ", ".join(s.name for s in stalled_dom)
        print(f"[watchdog] stalled DOM streams detected for: {names}")
    if stalled_bar:
        names = ", ".join(s.name for s in stalled_bar)
        print(f"[watchdog] stalled bar streams detected for: {names}")
    await _refresh_strategy_streams(
        strategies=stalled_dom or stalled_bar,
        kinds=("dom", "bar"),
    )
    if restart_on_failure:
        await _restart_strategy_service()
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
        "--restart-on-failure",
        action="store_true",
        help="Restart strategy service via API when stalled streams are detected",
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
    
    async def _run_loop():
        if args.startup_delay > 0:
            print(f"[watchdog] waiting {args.startup_delay}s before starting...")
            await asyncio.sleep(args.startup_delay)
        
        while True:
            try:
                await run_once(
                    dom_threshold=float(args.dom_threshold),
                    bar_threshold=float(args.bar_threshold),
                    restart_on_failure=bool(args.restart_on_failure),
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
