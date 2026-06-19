#!/usr/bin/env python3
"""Run Studio-managed simulations for admitted public-source candidates."""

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

import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.studio_protocol_defaults import asset_defaults


DEFAULT_BASE_URL = "http://127.0.0.1:8112"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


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
        req = urllib.request.Request(f"{self.base_url}{path}", data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} failed: HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"{method} {path} failed: {exc.reason}") from exc
        return json.loads(text) if text else None

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, payload: Any) -> Any:
        return self.request("POST", path, payload)


def simulation_request(
    *,
    workflow_id: str,
    variant_id: str,
    symbols: list[str],
    timeframe: str,
    start_time: str,
    end_time: str,
) -> dict[str, Any]:
    defaults = asset_defaults(symbols)
    return {
        "workflowId": workflow_id,
        "name": f"{variant_id} paper-admission simulation",
        "symbols": symbols,
        "timeframe": timeframe,
        "timeframes": [timeframe],
        "startTime": start_time,
        "endTime": end_time,
        "template": {
            "templateId": "deployment_readiness",
            "templateIds": ["deployment_readiness"],
            "useCurrentSimulationSpec": True,
        },
        "execution": {
            "initialCash": 100000,
            "defaultQuantity": defaults["defaultQuantity"],
            "commissionModel": "fixed_bps_research",
            "fillModel": "next_bar_open",
            "slippageTicks": [0, 1, 2],
        },
        "optimizationObjective": "balanced_activity",
        "postRunAnalyses": {
            "monteCarloStress": {
                "enabled": True,
                "profile": "deployment_readiness",
                "seed": 20260618,
                "iterationCount": 1000,
                "methods": ["execution_stress", "parameter_fragility"],
                "stress": {"costMultiplier": 3},
            }
        },
        "tags": ["public-source-coded", "paper-admitted", variant_id],
    }


def assert_workflow_has_simulation_spec(client: StudioClient, workflow_id: str) -> None:
    response = client.get(f"/strategy-studio/workflows/{urllib.parse.quote(workflow_id)}")
    workflow = response.get("workflow") if isinstance(response, dict) else None
    if not isinstance(workflow, dict):
        raise RuntimeError(f"Workflow {workflow_id} not found before simulation")
    simulation_spec = workflow.get("simulationSpec")
    if not isinstance(simulation_spec, dict) or not simulation_spec.get("enabled"):
        raise RuntimeError(f"Workflow {workflow_id} is missing enabled simulationSpec")


def poll_runs(client: StudioClient, run_ids: list[str], poll_seconds: int) -> list[dict[str, Any]]:
    deadline = time.monotonic() + poll_seconds
    remaining = list(run_ids)
    snapshots: list[dict[str, Any]] = []
    while remaining and time.monotonic() < deadline:
        latest = []
        next_remaining = []
        for run_id in remaining:
            try:
                response = client.get(f"/strategy-studio/simulations/runs/{urllib.parse.quote(run_id)}")
                run = response.get("run") if isinstance(response, dict) else None
                if isinstance(run, dict):
                    latest.append(run)
                    if run.get("status") in {"queued", "running"}:
                        next_remaining.append(run_id)
            except Exception as exc:  # noqa: BLE001
                latest.append({"runId": run_id, "status": "poll_failed", "error": str(exc)})
        snapshots.append({"observedAt": utc_now(), "runs": latest})
        remaining = next_remaining
        if remaining:
            time.sleep(5)
    return snapshots


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--artifact-dir", type=Path, default=Path("artifacts/public_source_coded_strategy_candidates_20260618"))
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--poll-seconds", type=int, default=600)
    parser.add_argument("--variant", action="append", required=True, help="variantId=workflowId, e.g. day20-008-v2=research_coded_day20-008_v2")
    parser.add_argument("--symbols", default="SPY")
    parser.add_argument("--timeframe", default="1h")
    parser.add_argument("--start-time", default="2026-01-01T00:00:00Z")
    parser.add_argument("--end-time", default="2026-06-18T00:00:00Z")
    args = parser.parse_args()

    run_dir = args.artifact_dir / "simulation_protocol_runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    client = StudioClient(args.base_url, args.timeout)
    log: dict[str, Any] = {
        "startedAt": utc_now(),
        "baseUrl": args.base_url,
        "artifactDir": str(args.artifact_dir),
        "policy": {
            "noLocalParquetRead": True,
            "noLocalSimulationImplementation": True,
            "studioSimulationApiOnly": True,
        },
    }
    submissions: list[dict[str, Any]] = []
    try:
        log["healthz"] = client.get("/healthz")
        symbols = [item.strip().upper() for item in args.symbols.split(",") if item.strip()]
        for item in args.variant:
            if "=" not in item:
                raise RuntimeError(f"Invalid --variant `{item}`, expected variantId=workflowId")
            variant_id, workflow_id = [part.strip() for part in item.split("=", 1)]
            assert_workflow_has_simulation_spec(client, workflow_id)
            request_payload = simulation_request(
                workflow_id=workflow_id,
                variant_id=variant_id,
                symbols=symbols,
                timeframe=args.timeframe,
                start_time=args.start_time,
                end_time=args.end_time,
            )
            record = {"variantId": variant_id, "workflowId": workflow_id, "request": request_payload}
            try:
                response = client.post("/strategy-studio/simulations/runs", request_payload)
                run = response.get("run") if isinstance(response, dict) else None
                record.update(
                    {
                        "status": "submitted",
                        "runId": run.get("runId") if isinstance(run, dict) else None,
                        "runStatus": run.get("status") if isinstance(run, dict) else None,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                record.update({"status": "failed", "error": str(exc)})
            submissions.append(record)
        write_json(run_dir / "simulation_submissions.json", submissions)
        run_ids = [str(item["runId"]) for item in submissions if item.get("runId")]
        snapshots = poll_runs(client, run_ids, args.poll_seconds)
        write_json(run_dir / "simulation_poll_snapshots.json", snapshots)
        reports = []
        for item in submissions:
            run_id = item.get("runId")
            if not run_id:
                reports.append({**item, "run": None, "report": None})
                continue
            run_response = client.get(f"/strategy-studio/simulations/runs/{urllib.parse.quote(str(run_id))}")
            run = run_response.get("run") if isinstance(run_response, dict) else None
            report = None
            if isinstance(run, dict) and run.get("status") in {"completed", "passed"}:
                try:
                    report = client.get(f"/strategy-studio/simulations/runs/{urllib.parse.quote(str(run_id))}/report/summary")
                except Exception as exc:  # noqa: BLE001
                    report = {"error": str(exc)}
            reports.append({**item, "run": run, "report": report})
        write_json(run_dir / "simulation_reports.json", reports)
        log["simulationSubmission"] = {
            "total": len(submissions),
            "submitted": sum(1 for item in submissions if item.get("status") == "submitted"),
            "failed": sum(1 for item in submissions if item.get("status") == "failed"),
        }
        log["reportsFetched"] = len(reports)
        log["finishedAt"] = utc_now()
        log["status"] = "completed"
    except Exception as exc:  # noqa: BLE001
        log["finishedAt"] = utc_now()
        log["status"] = "failed"
        log["error"] = str(exc)
        write_json(run_dir / "simulation_protocol_log.json", log)
        raise
    write_json(run_dir / "simulation_protocol_log.json", log)
    print(json.dumps({"runDir": str(run_dir), **log}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
