#!/usr/bin/env python3
"""Run Strategy Studio idea backtests with resumable progress.

The script submits Studio-managed backtests only. It does not implement local
backtest logic. Resume state is keyed by candidate/variant/window/cost/exit.
"""

from __future__ import annotations

import argparse
import json
import socket
import time
import urllib.parse
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from run_intraday_candidate_studio_protocol import (
    EXIT_SCENARIO_TYPES,
    StudioClient,
    backtest_request,
    import_workflows,
    selected_workspace_id,
    write_json,
)


DEFAULT_ARTIFACT_DIRS = [
    Path("artifacts/public_source_coded_strategy_candidates_20260618"),
    Path("artifacts/community_strategy_candidates_20260618"),
]
DEFAULT_BASE_URL = "http://127.0.0.1:8112"
TERMINAL_STATUSES = {"completed", "passed", "failed"}
API_TRANSIENT_ERRORS = (TimeoutError, socket.timeout, urllib.error.URLError)
API_RETRY_ERRORS = (*API_TRANSIENT_ERRORS, RuntimeError)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def retry_call(label: str, attempts: int, sleep_seconds: float, callback: Any) -> Any:
    last_error: Exception | None = None
    for attempt in range(1, max(int(attempts), 1) + 1):
        try:
            return callback()
        except API_RETRY_ERRORS as exc:
            last_error = exc
            if attempt >= max(int(attempts), 1):
                break
            print(
                json.dumps(
                    {
                        "event": "api_retry",
                        "label": label,
                        "attempt": attempt,
                        "error": str(exc),
                    },
                    sort_keys=True,
                )
            )
            time.sleep(max(float(sleep_seconds), 0.0))
    raise RuntimeError(f"{label} failed after {max(int(attempts), 1)} attempts: {last_error}") from last_error


def task_key(row: dict[str, Any]) -> str:
    return "|".join(
        [
            str(row.get("artifactId") or ""),
            str(row.get("candidateId") or ""),
            str(row.get("variantId") or ""),
            str(row.get("window") or ""),
            f"{float(row.get('costMultiplier') or 1.0):g}",
            str(row.get("exitType") or "spec"),
        ]
    )


def load_queue(artifact_dir: Path) -> list[dict[str, Any]]:
    return read_json(artifact_dir / "studio_backtest_queue.json", [])


def expand_tasks(
    artifact_dir: Path,
    *,
    artifact_id: str,
    candidate_ids: set[str] | None,
    variant_ids: set[str] | None,
    windows: set[str] | None,
    include_paper: bool,
    exit_types: list[str],
    batch_id: str,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for group in load_queue(artifact_dir):
        if candidate_ids is not None and group.get("candidateId") not in candidate_ids:
            continue
        for item in group.get("items", []):
            if variant_ids is not None and item.get("variantId") not in variant_ids:
                continue
            window = str(item.get("window") or "")
            if windows is not None and window not in windows:
                continue
            if window == "paperObservation" and not include_paper:
                continue
            multipliers = [1.0] if window == "inSample" else [1.0, 2.0, 3.0]
            for multiplier in multipliers:
                for exit_type in exit_types:
                    task = {
                        "artifactId": artifact_id,
                        "artifactDir": str(artifact_dir),
                        "candidateId": item.get("candidateId"),
                        "variantId": item.get("variantId"),
                        "window": window,
                        "costMultiplier": multiplier,
                        "exitType": exit_type,
                    }
                    task["request"] = backtest_request(item, multiplier, batch_id, exit_type)
                    tasks.append(task)
    return tasks


def fetch_run(client: StudioClient, run_id: str) -> dict[str, Any] | None:
    try:
        response = client.get(f"/strategy-studio/backtests/runs/{urllib.parse.quote(run_id)}")
    except Exception:
        return None
    run = response.get("run") if isinstance(response, dict) else None
    return run if isinstance(run, dict) else None


def list_runs(
    client: StudioClient,
    *,
    page_size: int = 100,
    max_pages: int = 20,
    api_retries: int = 3,
    retry_sleep: float = 5.0,
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        response = retry_call(
            f"list_runs_page_{page}",
            api_retries,
            retry_sleep,
            lambda: client.get(f"/strategy-studio/backtests/runs?page={page}&page_size={page_size}"),
        )
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list) or not items:
            break
        runs.extend(item for item in items if isinstance(item, dict))
        total = int(response.get("total") or 0) if isinstance(response, dict) else 0
        if total and len(runs) >= total:
            break
    return runs


def normalize_time(value: Any) -> str:
    if value is None:
        return ""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_matches_task(run: dict[str, Any], task: dict[str, Any]) -> bool:
    request = task.get("request") or {}
    exit_engine = request.get("exitEngine") or {}
    expected_ee = str(exit_engine.get("overrideId") or exit_engine.get("source") or "")
    expected_symbols = {str(item).strip().upper() for item in request.get("symbols", []) if str(item).strip()}
    run_symbols = {str(item).strip().upper() for item in run.get("symbols", []) if str(item).strip()}
    return (
        str(run.get("batchId") or "") == str(request.get("batchId") or "")
        and str(run.get("workflowId") or "") == str(request.get("workflowId") or "")
        and str(run.get("timeframe") or "") == str(request.get("timeframe") or "")
        and str(run.get("eeVariantId") or "") == expected_ee
        and run_symbols == expected_symbols
        and normalize_time(run.get("startTime")) == normalize_time(request.get("startTime"))
        and normalize_time(run.get("endTime")) == normalize_time(request.get("endTime"))
    )


def find_existing_run_for_task_in_list(runs: list[dict[str, Any]], task: dict[str, Any]) -> dict[str, Any] | None:
    matches = [run for run in runs if run_matches_task(run, task)]
    matches.sort(key=lambda item: normalize_time(item.get("createdAt")), reverse=True)
    return matches[0] if matches else None


def find_existing_run_for_task(
    client: StudioClient,
    task: dict[str, Any],
    *,
    api_retries: int = 3,
    retry_sleep: float = 5.0,
) -> dict[str, Any] | None:
    return find_existing_run_for_task_in_list(
        list_runs(client, api_retries=api_retries, retry_sleep=retry_sleep),
        task,
    )


def submit_task(
    client: StudioClient,
    task: dict[str, Any],
    *,
    api_retries: int = 3,
    retry_sleep: float = 5.0,
) -> dict[str, Any]:
    attempts = max(int(api_retries), 1)
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            response = client.post("/strategy-studio/backtests/runs", task["request"])
            run = response.get("run") if isinstance(response, dict) else None
            if not isinstance(run, dict) or not run.get("runId"):
                raise RuntimeError("Backtest submission did not return a runId")
            return run
        except API_TRANSIENT_ERRORS as exc:
            last_error = exc
            print(
                json.dumps(
                    {
                        "event": "api_retry",
                        "label": "submit_backtest",
                        "attempt": attempt,
                        "error": str(exc),
                        "candidateId": task.get("candidateId"),
                        "variantId": task.get("variantId"),
                        "exitType": task.get("exitType"),
                    },
                    sort_keys=True,
                )
            )
            time.sleep(max(float(retry_sleep), 0.0))
            try:
                recovered = find_existing_run_for_task(
                    client,
                    task,
                    api_retries=1,
                    retry_sleep=retry_sleep,
                )
                if recovered is not None and recovered.get("runId"):
                    return recovered
            except RuntimeError as recovery_error:
                print(
                    json.dumps(
                        {
                            "event": "api_retry",
                            "label": "recover_submitted_backtest",
                            "attempt": attempt,
                            "error": str(recovery_error),
                        },
                        sort_keys=True,
                    )
                )
        except RuntimeError:
            raise
    raise RuntimeError(
        "Backtest submission timed out and no matching existing run could be confirmed. "
        "Rerun the same command later; the script will recover the run if the server created it."
    ) from last_error


def state_counts(state: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in state.get("tasks", {}).values():
        status = str(item.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--artifact-dir", action="append", type=Path, default=[])
    parser.add_argument("--batch-prefix", default="strategy-ideas-ee4")
    parser.add_argument("--candidate-ids", default="")
    parser.add_argument("--variant-ids", default="")
    parser.add_argument("--windows", default="inSample")
    parser.add_argument("--exit-types", default="spec,fixed,atr,trail_atr")
    parser.add_argument("--include-paper", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=0, help="0 means wait until all tasks are terminal")
    parser.add_argument("--poll-interval", type=int, default=20)
    parser.add_argument("--submit-burst", type=int, default=0, help="0 submits all missing tasks")
    parser.add_argument("--import-workflows", choices=["auto", "always", "never"], default="auto")
    parser.add_argument("--no-import-workflows", action="store_true")
    parser.add_argument("--api-retries", type=int, default=5)
    parser.add_argument("--retry-sleep", type=float, default=5.0)
    args = parser.parse_args()

    artifact_dirs = args.artifact_dir or [path for path in DEFAULT_ARTIFACT_DIRS if path.exists()]
    if not artifact_dirs:
        raise RuntimeError("No artifact directories found. Pass --artifact-dir explicitly.")
    exit_types = [item.strip() for item in args.exit_types.split(",") if item.strip()]
    invalid_exit_types = [item for item in exit_types if item not in EXIT_SCENARIO_TYPES]
    if invalid_exit_types:
        raise ValueError(f"Unsupported exit types: {', '.join(invalid_exit_types)}")
    candidate_ids = {item.strip() for item in args.candidate_ids.split(",") if item.strip()} or None
    variant_ids = {item.strip() for item in args.variant_ids.split(",") if item.strip()} or None
    windows = {item.strip() for item in args.windows.split(",") if item.strip()} or None

    all_tasks: list[dict[str, Any]] = []
    for artifact_dir in artifact_dirs:
        artifact_id = artifact_dir.name
        batch_id = f"{args.batch_prefix}-{artifact_id}"
        all_tasks.extend(
            expand_tasks(
                artifact_dir,
                artifact_id=artifact_id,
                candidate_ids=candidate_ids,
                variant_ids=variant_ids,
                windows=windows,
                include_paper=args.include_paper,
                exit_types=exit_types,
                batch_id=batch_id,
            )
        )

    state_dir = artifact_dirs[0] / "studio_protocol_resume" / args.batch_prefix
    state_path = state_dir / "state.json"
    state = read_json(state_path, {"startedAt": utc_now(), "tasks": {}})
    state.setdefault("tasks", {})
    task_map = {task_key(task): task for task in all_tasks}
    for key, task in task_map.items():
        state["tasks"].setdefault(key, {**task, "status": "pending", "runId": None})
    write_json(state_path, state)

    client = StudioClient(args.base_url, args.timeout)
    try:
        existing_runs = list_runs(client, api_retries=args.api_retries, retry_sleep=args.retry_sleep)
    except RuntimeError as exc:
        raise RuntimeError(
            "Could not list existing backtest runs. Refusing to submit new tasks because that could duplicate "
            "runs after a previous timeout. Wait for the Studio API to respond, then rerun the same command."
        ) from exc
    batch_ids = {
        f"{args.batch_prefix}-{artifact_dir.name}"
        for artifact_dir in artifact_dirs
    }
    has_existing_batch_runs = any(str(run.get("batchId") or "") in batch_ids for run in existing_runs)
    has_resume_records = any(bool(record.get("runId")) for record in state["tasks"].values()) or has_existing_batch_runs
    import_mode = "never" if args.no_import_workflows else args.import_workflows
    should_import_workflows = import_mode == "always" or (import_mode == "auto" and not has_resume_records)
    if should_import_workflows:
        try:
            workspace_id = retry_call(
                "selected_workspace_id",
                args.api_retries,
                args.retry_sleep,
                lambda: selected_workspace_id(client),
            )
        except RuntimeError:
            if has_resume_records:
                workspace_id = ""
                should_import_workflows = False
            else:
                raise RuntimeError(
                    "Could not fetch Strategy Studio workspace before workflow import. "
                    "If workflows are already imported, rerun with --no-import-workflows."
                )
        if should_import_workflows:
            for artifact_dir in artifact_dirs:
                retry_call(
                    f"import_workflows_{artifact_dir.name}",
                    args.api_retries,
                    args.retry_sleep,
                    lambda artifact_dir=artifact_dir: import_workflows(
                        client,
                        artifact_dir,
                        workspace_id,
                        candidate_ids,
                    ),
                )
            existing_runs = list_runs(client, api_retries=args.api_retries, retry_sleep=args.retry_sleep)

    submitted_this_pass = 0
    for key, task in task_map.items():
        record = state["tasks"][key]
        run_id = record.get("runId")
        run = fetch_run(client, str(run_id)) if run_id else None
        status = "missing" if run_id and run is None else str((run or {}).get("status") or record.get("status") or "pending")
        if status in {"pending", "missing"}:
            existing = find_existing_run_for_task_in_list(existing_runs, task)
            if existing is not None:
                status = str(existing.get("status") or "queued")
                record.update({"status": status, "runId": existing.get("runId"), "run": existing})
                write_json(state_path, state)
                continue
        if status in TERMINAL_STATUSES:
            record.update({"status": status, "run": run})
            continue
        if status in {"queued", "running"} and run is not None:
            record.update({"status": status, "run": run})
            continue
        if args.submit_burst and submitted_this_pass >= args.submit_burst:
            continue
        run = submit_task(client, task, api_retries=args.api_retries, retry_sleep=args.retry_sleep)
        submitted_this_pass += 1
        existing_runs.append(run)
        record.update({"status": str(run.get("status") or "queued"), "runId": run.get("runId"), "run": run})
        write_json(state_path, state)

    deadline = None if args.poll_seconds <= 0 else time.monotonic() + args.poll_seconds
    while True:
        incomplete = 0
        existing_runs = list_runs(client, api_retries=args.api_retries, retry_sleep=args.retry_sleep)
        for key in sorted(task_map):
            record = state["tasks"][key]
            run_id = record.get("runId")
            run = fetch_run(client, str(run_id)) if run_id else None
            status = "missing" if run_id and run is None else str((run or {}).get("status") or record.get("status") or "pending")
            if status in {"cancelled", "missing", "pending"}:
                existing = find_existing_run_for_task_in_list(existing_runs, task_map[key])
                if existing is not None:
                    run = existing
                    status = str(run.get("status") or "queued")
                else:
                    run = submit_task(
                        client,
                        task_map[key],
                        api_retries=args.api_retries,
                        retry_sleep=args.retry_sleep,
                    )
                    existing_runs.append(run)
                    status = str(run.get("status") or "queued")
            record.update({"status": status, "runId": (run or {}).get("runId") or run_id, "run": run})
            if status not in TERMINAL_STATUSES:
                incomplete += 1
        state["updatedAt"] = utc_now()
        state["counts"] = state_counts(state)
        write_json(state_path, state)
        print(json.dumps({"statePath": str(state_path), "counts": state["counts"], "incomplete": incomplete}, sort_keys=True))
        if incomplete == 0:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(max(int(args.poll_interval), 5))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
