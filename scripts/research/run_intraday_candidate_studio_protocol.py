#!/usr/bin/env python3
"""Import intraday research specs and submit Studio-managed backtest runs.

This script intentionally does not read market-data files and does not
calculate backtest metrics. It only orchestrates Strategy Studio APIs and
persists the service responses for audit.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_ARTIFACT_DIR = Path("artifacts/intraday_strategy_candidates_20260618")
DEFAULT_BASE_URL = "http://127.0.0.1:8112"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class StudioClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, payload: Any | None = None) -> Any:
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                content = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} failed: HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"{method} {path} failed: {exc.reason}") from exc
        return json.loads(content) if content else None

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: Any) -> Any:
        return self.request("POST", path, payload)

    def put(self, path: str, payload: Any) -> Any:
        return self.request("PUT", path, payload)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def disable_research_auto_eval(client: StudioClient, log: dict[str, Any]) -> dict[str, Any] | None:
    settings_response = client.get("/strategy-studio/research/settings")
    original = settings_response.get("settings")
    if not isinstance(original, dict):
        return None
    patched = json.loads(json.dumps(original))
    patched["manualEntryAutoEvaluate"] = False
    patched.setdefault("llm", {})["enabled"] = False
    if patched != original:
        client.put("/strategy-studio/research/settings", patched)
        log["researchSettingsChanged"] = True
    return original


def restore_research_settings(client: StudioClient, original: dict[str, Any] | None, log: dict[str, Any]) -> None:
    if original is None:
        return
    client.put("/strategy-studio/research/settings", original)
    log["researchSettingsRestored"] = True


def selected_workspace_id(client: StudioClient) -> str:
    response = client.get("/strategy-studio/workspaces")
    workspace_id = response.get("selectedWorkspaceId")
    if not workspace_id and response.get("items"):
        workspace_id = response["items"][0].get("workspaceId")
    if not workspace_id:
        raise RuntimeError("Strategy Studio has no workspace to receive generated workflows")
    return str(workspace_id)


def import_research_sources(
    client: StudioClient,
    artifact_dir: Path,
    candidate_ids: set[str] | None,
) -> list[dict[str, Any]]:
    imported: list[dict[str, Any]] = []
    for payload in load_jsonl(artifact_dir / "research_payloads.jsonl"):
        title = str(payload.get("title") or "")
        candidate_id = title.split(" ", 1)[0] if title else ""
        if candidate_ids is not None and candidate_id not in candidate_ids:
            continue
        try:
            response = client.post("/strategy-studio/research/sources/manual", payload)
            imported.append(
                {
                    "candidateId": candidate_id,
                    "status": "imported",
                    "sourceId": response.get("source", {}).get("sourceId"),
                    "processingStatus": response.get("source", {}).get("processingStatus"),
                }
            )
        except Exception as exc:  # noqa: BLE001 - persisted for audit.
            imported.append({"candidateId": candidate_id, "status": "failed", "error": str(exc)})
    return imported


def import_workflows(
    client: StudioClient,
    artifact_dir: Path,
    workspace_id: str,
    candidate_ids: set[str] | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for path in sorted((artifact_dir / "workflows").glob("*.json")):
        workflow = read_json(path)
        candidate_id = str((workflow.get("metadata") or {}).get("researchCandidateId") or "")
        if candidate_ids is not None and candidate_id not in candidate_ids:
            continue
        workflow_id = str(workflow.get("workflowId") or path.stem)
        try:
            response = client.put(
                f"/strategy-studio/workflows/{urllib.parse.quote(workflow_id)}",
                {
                    "workflow": workflow,
                    "sourceWorkspaceId": workspace_id,
                    "changeNote": "Import intraday public-source research candidate workflow for fixed backtest protocol.",
                },
            )
            saved = response.get("workflow") if isinstance(response, dict) else None
            results.append(
                {
                    "candidateId": candidate_id,
                    "workflowId": workflow_id,
                    "status": "imported",
                    "version": saved.get("version") if isinstance(saved, dict) else None,
                }
            )
        except Exception as exc:  # noqa: BLE001 - persisted for audit.
            results.append({"candidateId": candidate_id, "workflowId": workflow_id, "status": "failed", "error": str(exc)})
    return results


def backtest_request(item: dict[str, Any], cost_multiplier: float, batch_id: str) -> dict[str, Any]:
    execution = json.loads(json.dumps(item.get("execution") or {}))
    execution["costStressMultiplier"] = cost_multiplier
    return {
        "mode": "backtest",
        "workflowId": item["workflowId"],
        "name": f"{item['candidateId']} {item['variantId']} {item['window']} cost {cost_multiplier:g}x",
        "symbols": item["symbols"],
        "timeframe": item["timeframe"],
        "timeframes": [item["timeframe"]],
        "startTime": item["startTime"],
        "endTime": item["endTime"],
        "dataSource": {"type": "studio_cache", "requireCompleteCoverage": True},
        "execution": execution,
        "risk": {"enabled": False, "reason": "studio_backtest_runs_ee_only"},
        "parameters": item.get("parameters") or {},
        "postRunAnalyses": {
            "monteCarlo": {
                "enabled": True,
                "profile": "deployment_readiness",
                "seed": 20260618,
                "iterationCount": 1000,
                "stress": {"costMultiplier": cost_multiplier},
            }
        },
        "tags": [*item.get("tags", []), f"cost-{cost_multiplier:g}x", "fixed-protocol"],
        "batchId": batch_id,
    }


def submit_backtests(
    client: StudioClient,
    artifact_dir: Path,
    candidate_ids: set[str] | None,
    variant_ids: set[str] | None,
    windows: set[str] | None,
    include_paper: bool,
    submit_limit: int | None,
    batch_id: str,
) -> list[dict[str, Any]]:
    submitted: list[dict[str, Any]] = []
    queue = read_json(artifact_dir / "studio_backtest_queue.json")
    for group in queue:
        if candidate_ids is not None and group.get("candidateId") not in candidate_ids:
            continue
        for item in group.get("items", []):
            if variant_ids is not None and item.get("variantId") not in variant_ids:
                continue
            window = item.get("window")
            if windows is not None and str(window) not in windows:
                continue
            if window == "paperObservation" and not include_paper:
                continue
            multipliers = [1.0] if window == "inSample" else [1.0, 2.0, 3.0]
            for multiplier in multipliers:
                if submit_limit is not None and len(submitted) >= submit_limit:
                    return submitted
                request_payload = backtest_request(item, multiplier, batch_id)
                record = {
                    "candidateId": item.get("candidateId"),
                    "variantId": item.get("variantId"),
                    "window": window,
                    "costMultiplier": multiplier,
                    "request": request_payload,
                }
                try:
                    response = client.post("/strategy-studio/backtests/runs", request_payload)
                    run = response.get("run") if isinstance(response, dict) else None
                    record.update(
                        {
                            "status": "submitted",
                            "runId": run.get("runId") if isinstance(run, dict) else None,
                            "runStatus": run.get("status") if isinstance(run, dict) else None,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - persisted for audit.
                    record.update({"status": "failed", "error": str(exc)})
                submitted.append(record)
    return submitted


def poll_runs(client: StudioClient, submitted: list[dict[str, Any]], poll_seconds: int) -> list[dict[str, Any]]:
    if poll_seconds <= 0:
        return []
    deadline = time.monotonic() + poll_seconds
    run_ids = [row.get("runId") for row in submitted if row.get("runId")]
    snapshots: list[dict[str, Any]] = []
    while run_ids and time.monotonic() < deadline:
        latest: list[dict[str, Any]] = []
        remaining: list[str] = []
        for run_id in run_ids:
            try:
                response = client.get(f"/strategy-studio/backtests/runs/{urllib.parse.quote(str(run_id))}")
                run = response.get("run") if isinstance(response, dict) else None
                if isinstance(run, dict):
                    latest.append(run)
                    if run.get("status") in {"queued", "running"}:
                        remaining.append(str(run_id))
            except Exception as exc:  # noqa: BLE001
                latest.append({"runId": run_id, "status": "poll_failed", "error": str(exc)})
        snapshots.append({"observedAt": utc_now(), "runs": latest})
        run_ids = remaining
        if run_ids:
            time.sleep(5)
    return snapshots


def fetch_completed_reports(client: StudioClient, submitted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for row in submitted:
        run_id = row.get("runId")
        if not run_id:
            continue
        try:
            run_response = client.get(f"/strategy-studio/backtests/runs/{urllib.parse.quote(str(run_id))}")
            run = run_response.get("run") if isinstance(run_response, dict) else {}
            report = None
            if isinstance(run, dict) and run.get("status") == "completed":
                try:
                    report = client.get(
                        f"/strategy-studio/backtests/runs/{urllib.parse.quote(str(run_id))}/report/summary"
                    )
                except Exception as exc:  # noqa: BLE001
                    report = {"status": "report_failed", "error": str(exc)}
            reports.append({**{k: row.get(k) for k in ("candidateId", "variantId", "window", "costMultiplier")}, "run": run, "report": report})
        except Exception as exc:  # noqa: BLE001
            reports.append({**{k: row.get(k) for k in ("candidateId", "variantId", "window", "costMultiplier")}, "runId": run_id, "error": str(exc)})
    return reports


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--artifact-dir", type=Path, default=DEFAULT_ARTIFACT_DIR)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--max-candidates", type=int, default=0)
    parser.add_argument("--candidate-ids", default="")
    parser.add_argument("--variant-ids", default="")
    parser.add_argument("--windows", default="")
    parser.add_argument("--submit-limit", type=int, default=0)
    parser.add_argument("--poll-seconds", type=int, default=0)
    parser.add_argument("--include-paper", action="store_true")
    parser.add_argument("--skip-research-import", action="store_true")
    parser.add_argument("--preserve-research-settings", action="store_true")
    parser.add_argument("--batch-id", default="intraday-candidates-20260618")
    parser.add_argument("--research-only", action="store_true")
    args = parser.parse_args()

    client = StudioClient(args.base_url, args.timeout)
    artifact_dir: Path = args.artifact_dir
    run_dir = artifact_dir / "studio_protocol_runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log: dict[str, Any] = {
        "startedAt": utc_now(),
        "baseUrl": args.base_url,
        "artifactDir": str(artifact_dir),
        "policy": {
            "noLocalParquetRead": True,
            "noLocalBacktestImplementation": True,
            "paperRunsRequireExplicitIncludePaper": True,
        },
    }
    candidate_ids: set[str] | None = None
    if args.candidate_ids.strip():
        candidate_ids = {item.strip() for item in args.candidate_ids.split(",") if item.strip()}
        log["candidateFilter"] = sorted(candidate_ids)
    elif args.max_candidates > 0:
        candidate_ids = {f"day20-{idx:03d}" for idx in range(1, args.max_candidates + 1)}
        log["candidateFilter"] = sorted(candidate_ids)
    variant_ids: set[str] | None = None
    if args.variant_ids.strip():
        variant_ids = {item.strip() for item in args.variant_ids.split(",") if item.strip()}
        log["variantFilter"] = sorted(variant_ids)
    windows: set[str] | None = None
    if args.windows.strip():
        windows = {item.strip() for item in args.windows.split(",") if item.strip()}
        log["windowFilter"] = sorted(windows)

    try:
        log["healthz"] = client.get("/healthz")
        workspace_id = selected_workspace_id(client)
        log["workspaceId"] = workspace_id

        original_settings = None
        try:
            if not args.skip_research_import:
                if args.preserve_research_settings:
                    log["researchSettingsPreserved"] = True
                else:
                    original_settings = disable_research_auto_eval(client, log)
                research_results = import_research_sources(client, artifact_dir, candidate_ids)
                write_json(run_dir / "research_import_results.json", research_results)
                log["researchImport"] = {
                    "total": len(research_results),
                    "failed": sum(1 for item in research_results if item.get("status") == "failed"),
                }
        finally:
            if not args.preserve_research_settings:
                restore_research_settings(client, original_settings, log)

        if args.research_only:
            log["workflowImport"] = {"total": 0, "failed": 0, "skipped": True}
            log["backtestSubmission"] = {
                "total": 0,
                "submitted": 0,
                "failed": 0,
                "includePaper": bool(args.include_paper),
                "skipped": True,
            }
            log["reportsFetched"] = 0
            log["finishedAt"] = utc_now()
            log["status"] = "completed"
            write_json(run_dir / "protocol_run_log.json", log)
            print(json.dumps({"runDir": str(run_dir), **log}, indent=2, sort_keys=True))
            return 0

        workflow_results = import_workflows(client, artifact_dir, workspace_id, candidate_ids)
        write_json(run_dir / "workflow_import_results.json", workflow_results)
        log["workflowImport"] = {
            "total": len(workflow_results),
            "failed": sum(1 for item in workflow_results if item.get("status") == "failed"),
        }

        submitted = submit_backtests(
            client,
            artifact_dir,
            candidate_ids,
            variant_ids,
            windows,
            include_paper=args.include_paper,
            submit_limit=args.submit_limit or None,
            batch_id=args.batch_id,
        )
        write_json(run_dir / "backtest_submissions.json", submitted)
        log["backtestSubmission"] = {
            "total": len(submitted),
            "submitted": sum(1 for item in submitted if item.get("status") == "submitted"),
            "failed": sum(1 for item in submitted if item.get("status") == "failed"),
            "includePaper": bool(args.include_paper),
        }

        snapshots = poll_runs(client, submitted, args.poll_seconds)
        write_json(run_dir / "backtest_poll_snapshots.json", snapshots)
        reports = fetch_completed_reports(client, submitted)
        write_json(run_dir / "backtest_reports.json", reports)
        log["reportsFetched"] = len(reports)
        log["finishedAt"] = utc_now()
        log["status"] = "completed"
    except Exception as exc:  # noqa: BLE001 - persisted for audit.
        log["finishedAt"] = utc_now()
        log["status"] = "failed"
        log["error"] = str(exc)
        write_json(run_dir / "protocol_run_log.json", log)
        raise

    write_json(run_dir / "protocol_run_log.json", log)
    print(json.dumps({"runDir": str(run_dir), **log}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
