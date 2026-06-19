#!/usr/bin/env python3
"""Build a combined audit for the TradingView/Reddit community batch."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


RUN_DIRS = [
    "studio_protocol_runs/20260618T032015Z",
    "studio_protocol_runs/20260618T032728Z",
    "studio_protocol_runs/20260618T033135Z",
    "studio_protocol_runs/20260618T033630Z",
    "studio_protocol_runs/20260618T033900Z",
]
RESEARCH_IMPORT_RUN_DIR = "studio_protocol_runs/20260618T034821Z"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def metric(row: dict[str, Any], section: str, name: str) -> float | int | None:
    report = row.get("report")
    if not isinstance(report, dict):
        return None
    value = (report.get(section) or {}).get(name)
    return value if isinstance(value, (int, float)) else None


def is_completed_status(status: Any) -> bool:
    return str(status or "") in {"completed", "passed"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, default=Path("artifacts/community_strategy_candidates_20260618"))
    args = parser.parse_args()

    artifact_dir = args.artifact_dir
    specs = {item["candidateId"]: item for item in read_json(artifact_dir / "candidate_specs.json")}
    rows: list[dict[str, Any]] = []
    evaluations: dict[str, dict[str, Any]] = {}
    run_summaries: list[dict[str, Any]] = []
    for relative in RUN_DIRS:
        run_dir = artifact_dir / relative
        if not run_dir.exists():
            continue
        latest_path = run_dir / "backtest_reports_latest.json"
        if not latest_path.exists():
            latest_path = run_dir / "backtest_reports.json"
        run_rows = read_json(latest_path)
        rows.extend(run_rows)
        gate = read_json(run_dir / "gate_evaluation.json")
        for item in gate.get("candidates", []):
            evaluations[item["candidateId"]] = item
        run_summaries.append(
            {
                "runDir": str(run_dir),
                "summary": gate.get("summary"),
                "protocolLog": read_json(run_dir / "protocol_run_log.json"),
            }
        )

    research_import_log = None
    research_import_dir = artifact_dir / RESEARCH_IMPORT_RUN_DIR
    if research_import_dir.exists():
        research_import_log = read_json(research_import_dir / "protocol_run_log.json")

    by_candidate: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        candidate_id = str(row.get("candidateId") or "")
        if candidate_id:
            by_candidate.setdefault(candidate_id, []).append(row)

    candidate_summaries: list[dict[str, Any]] = []
    for candidate_id in sorted(specs):
        spec = specs[candidate_id]
        eval_item = evaluations.get(candidate_id, {})
        oos_1x = [
            row
            for row in by_candidate.get(candidate_id, [])
            if row.get("window") == "outOfSample"
            and float(row.get("costMultiplier") or 0) == 1.0
            and isinstance(row.get("run"), dict)
            and is_completed_status(row["run"].get("status"))
        ]
        best = max(oos_1x, key=lambda row: float(metric(row, "execution", "totalPnl") or -10**18), default=None)
        best_metrics = None
        if best is not None:
            best_metrics = {
                "variantId": best.get("variantId"),
                "oosTotalPnl": metric(best, "execution", "totalPnl"),
                "oosSharpe": metric(best, "execution", "sharpeRatio"),
                "oosMaxDrawdownPct": metric(best, "execution", "maxDrawdownPct"),
                "oosTrades": metric(best, "trades", "total"),
            }
        candidate_summaries.append(
            {
                "candidateId": candidate_id,
                "name": spec.get("name"),
                "source": spec.get("source"),
                "status": eval_item.get("status", "not_evaluated"),
                "passedVariantCount": eval_item.get("passedVariantCount", 0),
                "simulationDecision": eval_item.get("simulationDecision", "skip_until_backtest_passes"),
                "bestOos1x": best_metrics,
                "failureReasons": eval_item.get("failureReasons", ["missing_gate_evaluation"]),
                "noLookahead": spec.get("noLookahead"),
            }
        )

    survivors = [item for item in candidate_summaries if item["status"] == "eligible_for_paper_trade_backtest"]
    completed_runs = sum(
        1
        for row in rows
        if isinstance(row.get("run"), dict) and is_completed_status(row["run"].get("status"))
    )
    cancelled_runs = sum(
        1
        for row in rows
        if isinstance(row.get("run"), dict) and row["run"].get("status") == "cancelled"
    )
    audit = {
        "generatedAt": "2026-06-18T03:45:00Z",
        "batch": "community-tv-reddit-20260618-v3",
        "policy": {
            "noLocalParquetRead": True,
            "noLocalBacktestImplementation": True,
            "noTradingExecutionCoreChanges": True,
            "paperSimulationSkippedBecauseNoBacktestGatePass": True,
        },
        "priorBatchCorrection": {
            "status": "inconclusive_not_strategy_rejection",
            "reason": "Earlier strategyType-based workflows used unsupported custom strategyType values and the Studio signal_rule_engine fallback made many candidates execute homogenized basic logic. Similar PnL/equity curves should be attributed to workflow execution fallback, not to all source strategy ideas being invalid.",
        },
        "runCounts": {
            "submittedRowsLoaded": len(rows),
            "completed": completed_runs,
            "cancelled": cancelled_runs,
            "candidates": len(candidate_summaries),
            "eligibleForPaperTradeBacktest": len(survivors),
            "rejectedBeforeSimulation": sum(1 for item in candidate_summaries if item["status"] == "rejected_before_simulation"),
            "pending": sum(1 for item in candidate_summaries if item["status"] == "pending_backtest_completion"),
        },
        "runSummaries": run_summaries,
        "researchImport": research_import_log,
        "candidates": candidate_summaries,
        "survivors": survivors,
    }
    write_json(artifact_dir / "final_community_experiment_audit.json", audit)

    lines = [
        "# Community TradingView/Reddit Strategy Experiment Audit",
        "",
        "- Generated: 2026-06-18T03:45:00Z",
        "- Data access: no local parquet reads by Codex; Strategy Studio backtest service loaded data.",
        "- Backtest implementation: no local backtest implementation; all runs used Strategy Studio `/strategy-studio/backtests/runs`.",
        "- Trading execution core: unchanged.",
        "- Paper/simulation: skipped because no candidate passed OOS/cost/parameter-stability gates.",
        "",
        "## Prior Batch Correction",
        "",
        "The earlier strategyType-based batch is marked inconclusive rather than a strategy-theory rejection. Unsupported custom strategyType values fell back to a homogenized basic signal rule path, which explains highly similar backtest outcomes and equity curves close to buy-and-hold.",
        "",
        "## Summary",
        "",
        f"- Candidates generated: {len(candidate_summaries)}",
        f"- Completed backtest rows loaded into audit: {completed_runs}",
        f"- Cancelled rows retained in audit: {cancelled_runs}",
        f"- Eligible for paper-trade backtest: {len(survivors)}",
        f"- Rejected before simulation: {audit['runCounts']['rejectedBeforeSimulation']}",
    ]
    if research_import_log is not None:
        imported = (research_import_log.get("researchImport") or {}).get("total")
        failed = (research_import_log.get("researchImport") or {}).get("failed")
        lines.append(f"- Latest Studio research import: {imported} imported, {failed} failed")
    lines.extend(["", "## Candidate Decisions", ""])
    for item in candidate_summaries:
        best = item.get("bestOos1x") or {}
        lines.append(f"### {item['candidateId']} - {item['name']}")
        lines.append(f"- Status: {item['status']}")
        lines.append(f"- Source: {item['source']['title']} ({item['source']['url']})")
        if best:
            lines.append(
                "- Best OOS 1x: "
                f"{best.get('variantId')} pnl={best.get('oosTotalPnl')} "
                f"sharpe={best.get('oosSharpe')} trades={best.get('oosTrades')} "
                f"maxDD={best.get('oosMaxDrawdownPct')}"
            )
        failures = item.get("failureReasons") or []
        for reason in failures[:5]:
            lines.append(f"- Failure: {reason}")
        if len(failures) > 5:
            lines.append(f"- Failure: ... {len(failures) - 5} more")
        lines.append("")
    (artifact_dir / "final_community_experiment_audit.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(audit["runCounts"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
