#!/usr/bin/env python3
"""Build final audit for public-source coded Strategy Studio experiments."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


BACKTEST_RUN_DIRS = [
    "studio_protocol_runs/20260618T041112Z",
    "studio_protocol_runs/20260618T043951Z",
    "studio_protocol_runs/20260618T044446Z",
    "studio_protocol_runs/20260618T045312Z",
    "studio_protocol_runs/20260618T045843Z",
]
PAPER_RUN_DIRS = [
    "studio_protocol_runs/20260618T044216Z",
    "studio_protocol_runs/20260618T045919Z",
]
SIMULATION_RUN_DIRS = [
    "simulation_protocol_runs/20260618T044355Z",
    "simulation_protocol_runs/20260618T050018Z",
]
RESEARCH_IMPORT_RUN_DIR = "studio_protocol_runs/20260618T050246Z"
SUPERSEDED_RUNS = [
    {
        "runDir": "studio_protocol_runs/20260618T040419Z",
        "reason": "Superseded: variant parameters were not embedded into coded workflows, so variants were not independent.",
    },
    {
        "runDir": "studio_protocol_runs/20260618T045635Z",
        "reason": "Invalid protocol attempt after Docker/API instability; no backtest reports produced.",
    },
    {
        "runDir": "studio_protocol_runs/20260618T045651Z",
        "reason": "Superseded day20-019 pair attempt before ratio/input compatibility revision.",
    },
]


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def get_number(row: dict[str, Any], section: str, name: str) -> float | int | None:
    report = row.get("report")
    if not isinstance(report, dict):
        return None
    value = (report.get(section) or {}).get(name)
    return value if isinstance(value, (int, float)) else None


def load_rows(artifact_dir: Path, relatives: list[str], filename: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for relative in relatives:
        path = artifact_dir / relative / filename
        if path.exists():
            loaded = read_json(path)
            if isinstance(loaded, list):
                rows.extend(loaded)
    return rows


def row_status(row: dict[str, Any]) -> str:
    run = row.get("run")
    return str(run.get("status") if isinstance(run, dict) else "")


def is_completed_status(status: str) -> bool:
    return status in {"completed", "passed"}


def best_oos(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    completed = [
        row
        for row in rows
        if row.get("window") == "outOfSample"
        and float(row.get("costMultiplier") or 0) == 1.0
        and is_completed_status(row_status(row))
    ]
    if not completed:
        return None
    best = max(completed, key=lambda item: float(get_number(item, "execution", "totalPnl") or -10**18))
    return {
        "variantId": best.get("variantId"),
        "totalPnl": get_number(best, "execution", "totalPnl"),
        "sharpeRatio": get_number(best, "execution", "sharpeRatio"),
        "maxDrawdownPct": get_number(best, "execution", "maxDrawdownPct"),
        "trades": get_number(best, "trades", "total"),
    }


def paper_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if float(row.get("costMultiplier") or 0) != 1.0:
            continue
        out.append(
            {
                "variantId": row.get("variantId"),
                "status": row_status(row),
                "totalPnl": get_number(row, "execution", "totalPnl"),
                "sharpeRatio": get_number(row, "execution", "sharpeRatio"),
                "maxDrawdownPct": get_number(row, "execution", "maxDrawdownPct"),
                "trades": get_number(row, "trades", "total"),
            }
        )
    return sorted(out, key=lambda item: str(item.get("variantId") or ""))


def simulation_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        report = row.get("report") if isinstance(row.get("report"), dict) else {}
        activity = report.get("activityDiagnostics") if isinstance(report.get("activityDiagnostics"), dict) else {}
        signal_activity = activity.get("signalActivity") if isinstance(activity.get("signalActivity"), dict) else {}
        order_activity = activity.get("orderActivity") if isinstance(activity.get("orderActivity"), dict) else {}
        trade_activity = activity.get("tradeActivity") if isinstance(activity.get("tradeActivity"), dict) else {}
        risk = report.get("riskDiagnostics") if isinstance(report.get("riskDiagnostics"), dict) else {}
        out.append(
            {
                "variantId": row.get("variantId"),
                "runId": report.get("runId") or row.get("runId"),
                "verdict": report.get("verdict"),
                "confidenceScore": report.get("confidenceScore"),
                "signalCount": signal_activity.get("signalCount"),
                "avgSignalsPerDay": signal_activity.get("avgSignalsPerDay"),
                "orderEvents": order_activity.get("orderEvents"),
                "avgOrdersPerDay": order_activity.get("avgOrdersPerDay"),
                "referenceOrdersPerDay": order_activity.get("referenceOrdersPerDay"),
                "closedTrades": trade_activity.get("closedTrades"),
                "riskStatus": risk.get("status"),
                "riskCoverage": risk.get("coverage"),
            }
        )
    return sorted(out, key=lambda item: str(item.get("variantId") or ""))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, default=Path("artifacts/public_source_coded_strategy_candidates_20260618"))
    args = parser.parse_args()
    artifact_dir = args.artifact_dir

    specs = {item["candidateId"]: item for item in read_json(artifact_dir / "candidate_specs.json")}
    backtest_rows = load_rows(artifact_dir, BACKTEST_RUN_DIRS, "backtest_reports.json")
    paper_rows = load_rows(artifact_dir, PAPER_RUN_DIRS, "backtest_reports.json")
    simulation_rows = load_rows(artifact_dir, SIMULATION_RUN_DIRS, "simulation_reports.json")

    gate_by_candidate: dict[str, dict[str, Any]] = {}
    run_summaries: list[dict[str, Any]] = []
    for relative in BACKTEST_RUN_DIRS:
        run_dir = artifact_dir / relative
        gate_path = run_dir / "gate_evaluation.json"
        if gate_path.exists():
            gate = read_json(gate_path)
            run_summaries.append({"runDir": relative, "summary": gate.get("summary")})
            for item in gate.get("candidates", []):
                gate_by_candidate[str(item.get("candidateId"))] = item
        else:
            rows = read_json(run_dir / "backtest_reports.json")
            failed = [row for row in rows if row_status(row) == "failed"]
            candidate_id = str(rows[0].get("candidateId") if rows else "")
            if candidate_id:
                gate_by_candidate[candidate_id] = {
                    "candidateId": candidate_id,
                    "status": "workflow_backtest_failed",
                    "passedVariantCount": 0,
                    "simulationDecision": "skip_until_workflow_supports_strategy",
                    "failureReasons": sorted({str((row.get("run") or {}).get("error") or "backtest_failed") for row in failed}),
                    "variantResults": [],
                }
            run_summaries.append(
                {
                    "runDir": relative,
                    "summary": {
                        "runStatusCounts": {
                            "completed": sum(1 for row in rows if is_completed_status(row_status(row))),
                            "failed": sum(1 for row in rows if row_status(row) == "failed"),
                        }
                    },
                }
            )

    by_candidate: dict[str, list[dict[str, Any]]] = {}
    for row in backtest_rows:
        by_candidate.setdefault(str(row.get("candidateId") or ""), []).append(row)
    paper_by_candidate: dict[str, list[dict[str, Any]]] = {}
    for row in paper_rows:
        paper_by_candidate.setdefault(str(row.get("candidateId") or ""), []).append(row)
    sim_by_candidate: dict[str, list[dict[str, Any]]] = {}
    for row in simulation_rows:
        variant = str(row.get("variantId") or "")
        candidate_id = "-".join(variant.split("-")[:2]) if variant.startswith("day20-") else str(row.get("candidateId") or "")
        sim_by_candidate.setdefault(candidate_id, []).append(row)

    candidate_summaries: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    for candidate_id in sorted(specs):
        spec = specs[candidate_id]
        gate = gate_by_candidate.get(candidate_id, {})
        sim = simulation_summary(sim_by_candidate.get(candidate_id, []))
        has_not_ready_sim = any(item.get("verdict") == "not_ready" for item in sim)
        status = str(gate.get("status") or "not_evaluated")
        final_status = status
        final_failure_reasons = list(gate.get("failureReasons") or [])
        if sim:
            if has_not_ready_sim:
                final_status = "rejected_after_simulation_not_ready"
                final_failure_reasons.append("Simulation verdict not_ready: Risk evaluator coverage incomplete and simulated executable orders/trades were zero.")
            else:
                final_status = "retained_after_simulation"
        if candidate_id == "day20-019":
            final_status = "workflow_backtest_failed"
            final_failure_reasons.append(
                "Dual-symbol pair workflow could not produce vectorized signal rows in current Studio backtest runner without execution-core changes."
            )
        item = {
            "candidateId": candidate_id,
            "name": spec.get("name"),
            "source": spec.get("source"),
            "theory": spec.get("theory"),
            "workflowId": (spec.get("workflow") or {}).get("workflowId"),
            "variantWorkflows": spec.get("variantWorkflows"),
            "noLookahead": spec.get("noLookahead"),
            "status": final_status,
            "passedVariantCount": gate.get("passedVariantCount", 0),
            "simulationDecision": gate.get("simulationDecision", "skip_until_backtest_passes"),
            "bestOos1x": best_oos(by_candidate.get(candidate_id, [])),
            "paperObservation": paper_summary(paper_by_candidate.get(candidate_id, [])),
            "simulation": sim,
            "failureReasons": sorted(set(str(reason) for reason in final_failure_reasons)),
            "variantResults": gate.get("variantResults", []),
        }
        if final_status == "retained_after_simulation":
            retained.append(item)
        candidate_summaries.append(item)

    audit = {
        "generatedAt": "2026-06-18T05:05:00Z",
        "batch": "public-source-coded-20260618-v2",
        "policy": {
            "noTradingExecutionCoreChanges": True,
            "noLocalParquetRead": True,
            "noLocalBacktestImplementation": True,
            "noLocalSimulationImplementation": True,
            "paperAfterBacktestGatesOnly": True,
        },
        "priorBatchCorrection": {
            "status": "previous_strategyType_batch_inconclusive",
            "reason": "Unsupported custom strategyType values fell into a common signal_rule_engine path, producing homogeneous results and buy-and-hold-like equity curves.",
        },
        "supersededRuns": SUPERSEDED_RUNS,
        "researchImport": read_json(artifact_dir / RESEARCH_IMPORT_RUN_DIR / "protocol_run_log.json")
        if (artifact_dir / RESEARCH_IMPORT_RUN_DIR / "protocol_run_log.json").exists()
        else None,
        "runCounts": {
            "candidates": len(candidate_summaries),
            "backtestRowsLoaded": len(backtest_rows),
            "backtestCompleted": sum(1 for row in backtest_rows if is_completed_status(row_status(row))),
            "backtestFailed": sum(1 for row in backtest_rows if row_status(row) == "failed"),
            "paperRowsLoaded": len(paper_rows),
            "simulationRowsLoaded": len(simulation_rows),
            "backtestGateEligible": sum(1 for item in candidate_summaries if item.get("passedVariantCount", 0) >= 2),
            "paperEvaluatedCandidates": len({row.get("candidateId") for row in paper_rows}),
            "simulationEvaluatedCandidates": len(sim_by_candidate),
            "retained": len(retained),
        },
        "runSummaries": run_summaries,
        "candidates": candidate_summaries,
        "retained": retained,
    }
    write_json(artifact_dir / "final_public_source_coded_experiment_audit.json", audit)

    lines = [
        "# Public-Source Coded Strategy Experiment Audit",
        "",
        "- Generated: 2026-06-18T05:05:00Z",
        "- Data access: no local parquet reads by Codex; Strategy Studio services loaded market data.",
        "- Backtest/simulation: Studio API only; no local backtest or simulation implementation.",
        "- Trading execution core: unchanged.",
        "- Workflow correction: public-source ideas were rebuilt as `decision.coded_signal` workflows with variant-specific parameters embedded in workflow IDs.",
        "- Lookahead policy: signal code uses only current/prior bars and Studio executes on next bar open.",
        "",
        "## Result",
        "",
        f"- Candidates evaluated: {audit['runCounts']['candidates']}",
        f"- Backtest rows loaded: {audit['runCounts']['backtestRowsLoaded']} completed={audit['runCounts']['backtestCompleted']} failed={audit['runCounts']['backtestFailed']}",
        f"- Backtest-gate candidates: {audit['runCounts']['backtestGateEligible']}",
        f"- Paper-evaluated candidates: {audit['runCounts']['paperEvaluatedCandidates']}",
        f"- Simulation-evaluated candidates: {audit['runCounts']['simulationEvaluatedCandidates']}",
        f"- Retained after simulation: {audit['runCounts']['retained']}",
        "",
        "## Prior Batch Correction",
        "",
        "The earlier strategyType-based workflows are inconclusive. Unsupported strategy types used the same generic rule-engine path, which plausibly explains similar PnL clusters and equity curves tracking buy-and-hold.",
        "",
        "## Candidate Decisions",
        "",
    ]
    for item in candidate_summaries:
        source = item.get("source") or {}
        best = item.get("bestOos1x") or {}
        lines.append(f"### {item['candidateId']} - {item['name']}")
        lines.append(f"- Status: {item['status']}")
        lines.append(f"- Source: {source.get('title')} ({source.get('url')})")
        lines.append(f"- Theory: {item.get('theory')}")
        if best:
            lines.append(
                "- Best OOS 1x: "
                f"{best.get('variantId')} pnl={best.get('totalPnl')} "
                f"sharpe={best.get('sharpeRatio')} maxDD={best.get('maxDrawdownPct')} trades={best.get('trades')}"
            )
        for paper in item.get("paperObservation") or []:
            lines.append(
                "- Paper 1x: "
                f"{paper.get('variantId')} pnl={paper.get('totalPnl')} "
                f"sharpe={paper.get('sharpeRatio')} maxDD={paper.get('maxDrawdownPct')} trades={paper.get('trades')}"
            )
        for sim in item.get("simulation") or []:
            lines.append(
                "- Simulation: "
                f"{sim.get('variantId')} verdict={sim.get('verdict')} "
                f"risk={sim.get('riskStatus')} coverage={sim.get('riskCoverage')} "
                f"orders={sim.get('orderEvents')} closedTrades={sim.get('closedTrades')}"
            )
        failures = item.get("failureReasons") or []
        for reason in failures[:6]:
            lines.append(f"- Failure: {reason}")
        if len(failures) > 6:
            lines.append(f"- Failure: ... {len(failures) - 6} more")
        lines.append("")
    (artifact_dir / "final_public_source_coded_experiment_audit.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(audit["runCounts"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
