#!/usr/bin/env python3
"""Collect Studio backtest results and apply research admission gates.

The script evaluates only metrics returned by Strategy Studio backtest reports.
It does not read market-data files and does not perform backtest calculations.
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


DEFAULT_BASE_URL = "http://127.0.0.1:8112"


GATES = {
    "minOosSharpe": 0.5,
    "maxOosDrawdownPct": 0.15,
    "minOosTrades": 30,
    "maxPaperDrawdownPct": 0.08,
    "minStablePassingVariants": 2,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class StudioClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def get(self, path: str) -> Any:
        req = urllib.request.Request(f"{self.base_url}{path}", headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GET {path} failed: HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"GET {path} failed: {exc.reason}") from exc
        return json.loads(body) if body else None


def fetch_latest(client: StudioClient, submissions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in submissions:
        run_id = item.get("runId")
        if not run_id:
            rows.append({**item, "run": None, "report": None, "fetchError": item.get("error") or "missing runId"})
            continue
        try:
            run_response = client.get(f"/strategy-studio/backtests/runs/{urllib.parse.quote(str(run_id))}")
            run = run_response.get("run") if isinstance(run_response, dict) else None
            report = None
            if isinstance(run, dict) and run.get("status") in {"completed", "passed"}:
                try:
                    report = client.get(
                        f"/strategy-studio/backtests/runs/{urllib.parse.quote(str(run_id))}/report/summary"
                    )
                except Exception as exc:  # noqa: BLE001 - audit record.
                    report = {"error": str(exc)}
            rows.append({**{k: item.get(k) for k in ("candidateId", "variantId", "window", "costMultiplier", "exitType", "runId")}, "run": run, "report": report})
        except Exception as exc:  # noqa: BLE001 - audit record.
            rows.append({**{k: item.get(k) for k in ("candidateId", "variantId", "window", "costMultiplier", "exitType", "runId")}, "run": None, "report": None, "fetchError": str(exc)})
    return rows


def metric(row: dict[str, Any], section: str, name: str) -> float | int | None:
    report = row.get("report")
    if not isinstance(report, dict):
        return None
    value = (report.get(section) or {}).get(name)
    return value if isinstance(value, (int, float)) else None


def by_key(rows: list[dict[str, Any]]) -> dict[tuple[str, str, str, str, float], dict[str, Any]]:
    out: dict[tuple[str, str, str, str, float], dict[str, Any]] = {}
    for row in rows:
        out[
            (
                str(row.get("candidateId")),
                str(row.get("variantId")),
                str(row.get("exitType") or "spec"),
                str(row.get("window")),
                float(row.get("costMultiplier") or 1.0),
            )
        ] = row
    return out


def evaluate_candidate(candidate_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    variants = sorted({str(row.get("variantId")) for row in rows if row.get("variantId")})
    exit_types = sorted({str(row.get("exitType") or "spec") for row in rows if row.get("variantId")})
    indexed = by_key(rows)
    failures: list[str] = []
    pending: list[str] = []
    variant_results: list[dict[str, Any]] = []

    for variant_id in variants:
        for exit_type in exit_types:
            result_id = f"{variant_id}/{exit_type}"
            is_row = indexed.get((candidate_id, variant_id, exit_type, "inSample", 1.0))
            oos_1 = indexed.get((candidate_id, variant_id, exit_type, "outOfSample", 1.0))
            oos_2 = indexed.get((candidate_id, variant_id, exit_type, "outOfSample", 2.0))
            oos_3 = indexed.get((candidate_id, variant_id, exit_type, "outOfSample", 3.0))
            required = [("inSample 1x", is_row), ("OOS 1x", oos_1), ("OOS 2x", oos_2), ("OOS 3x", oos_3)]
            missing_or_incomplete = [
                label
                for label, row in required
                if not row or not isinstance(row.get("run"), dict) or row["run"].get("status") != "completed"
            ]
            if missing_or_incomplete:
                pending.append(f"{result_id}: incomplete {', '.join(missing_or_incomplete)}")
                variant_results.append(
                    {
                        "variantId": variant_id,
                        "exitType": exit_type,
                        "status": "pending",
                        "reason": missing_or_incomplete,
                    }
                )
                continue

            oos_pnl = metric(oos_1, "execution", "totalPnl")
            oos_sharpe = metric(oos_1, "execution", "sharpeRatio")
            oos_dd = metric(oos_1, "execution", "maxDrawdownPct")
            oos_trades = metric(oos_1, "trades", "total")
            cost3_pnl = metric(oos_3, "execution", "totalPnl")
            reasons: list[str] = []
            if oos_pnl is None or oos_pnl <= 0:
                reasons.append(f"OOS 1x totalPnl <= 0 ({oos_pnl})")
            if oos_sharpe is None or oos_sharpe < GATES["minOosSharpe"]:
                reasons.append(f"OOS Sharpe < {GATES['minOosSharpe']} ({oos_sharpe})")
            if oos_dd is None or oos_dd > GATES["maxOosDrawdownPct"]:
                reasons.append(f"OOS maxDrawdownPct > {GATES['maxOosDrawdownPct']} ({oos_dd})")
            if oos_trades is None or oos_trades < GATES["minOosTrades"]:
                reasons.append(f"OOS trades < {GATES['minOosTrades']} ({oos_trades})")
            if cost3_pnl is None or cost3_pnl <= 0:
                reasons.append(f"OOS 3x cost totalPnl <= 0 ({cost3_pnl})")

            status = "passed_backtest_gates" if not reasons else "rejected"
            variant_results.append(
                {
                    "variantId": variant_id,
                    "exitType": exit_type,
                    "status": status,
                    "metrics": {
                        "oosTotalPnl": oos_pnl,
                        "oosSharpe": oos_sharpe,
                        "oosMaxDrawdownPct": oos_dd,
                        "oosTrades": oos_trades,
                        "oosCost3TotalPnl": cost3_pnl,
                    },
                    "failureReasons": reasons,
                }
            )
            failures.extend(f"{result_id}: {reason}" for reason in reasons)

    passed_variants = [item for item in variant_results if item.get("status") == "passed_backtest_gates"]
    status = "pending_backtest_completion"
    candidate_failure_reasons: list[str] = []
    if pending:
        candidate_failure_reasons.extend(pending)
    elif len(passed_variants) >= GATES["minStablePassingVariants"]:
        status = "eligible_for_paper_trade_backtest"
    else:
        status = "rejected_before_simulation"
        candidate_failure_reasons.extend(failures or ["parameterStability gate failed: fewer than 2 variants passed"])

    return {
        "candidateId": candidate_id,
        "status": status,
        "passedVariantCount": len(passed_variants),
        "variantResults": variant_results,
        "failureReasons": candidate_failure_reasons,
        "simulationDecision": "skip_until_backtest_passes" if status != "eligible_for_paper_trade_backtest" else "paper_backtest_required_before_simulation",
    }


def build_markdown(summary: dict[str, Any], evaluations: list[dict[str, Any]]) -> str:
    lines = [
        "# Intraday Candidate Experiment Log",
        "",
        f"- Generated: {utc_now()}",
        "- Data access: not read locally; Strategy Studio backtest service reads data.",
        "- Backtest implementation: not local; all runs are Strategy Studio `/strategy-studio/backtests/runs`.",
        f"- Gates: OOS PnL > 0, Sharpe >= {GATES['minOosSharpe']}, max drawdown <= {GATES['maxOosDrawdownPct']:.0%}, OOS trades >= {GATES['minOosTrades']}, OOS 3x cost PnL > 0, at least {GATES['minStablePassingVariants']} passing parameter variants.",
        "",
        "## Run Status",
        "",
    ]
    for status, count in summary["runStatusCounts"].items():
        lines.append(f"- {status}: {count}")
    lines.extend(["", "## Candidate Decisions", ""])
    for item in evaluations:
        lines.append(f"### {item['candidateId']} - {item['status']}")
        if item["failureReasons"]:
            for reason in item["failureReasons"][:8]:
                lines.append(f"- {reason}")
            if len(item["failureReasons"]) > 8:
                lines.append(f"- ... {len(item['failureReasons']) - 8} more failure reasons")
        else:
            lines.append("- No failure reason recorded.")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()

    client = StudioClient(args.base_url, args.timeout)
    submissions = read_json(args.run_dir / "backtest_submissions.json")
    deadline = time.monotonic() + args.wait_seconds
    latest: list[dict[str, Any]] = []
    while True:
        latest = fetch_latest(client, submissions)
        incomplete = [
            row
            for row in latest
            if isinstance(row.get("run"), dict) and row["run"].get("status") in {"queued", "running"}
        ]
        if not incomplete or time.monotonic() >= deadline:
            break
        time.sleep(10)

    write_json(args.run_dir / "backtest_reports_latest.json", latest)
    counts: dict[str, int] = {}
    for row in latest:
        status = row.get("run", {}).get("status") if isinstance(row.get("run"), dict) else "fetch_failed"
        counts[str(status)] = counts.get(str(status), 0) + 1

    candidate_ids = sorted({str(row.get("candidateId")) for row in latest if row.get("candidateId")})
    evaluations = [evaluate_candidate(candidate_id, [row for row in latest if row.get("candidateId") == candidate_id]) for candidate_id in candidate_ids]
    survivors = [item for item in evaluations if item["status"] == "eligible_for_paper_trade_backtest"]
    summary = {
        "generatedAt": utc_now(),
        "runDir": str(args.run_dir),
        "runStatusCounts": counts,
        "candidateCounts": {
            "total": len(evaluations),
            "eligibleForPaperTradeBacktest": len(survivors),
            "pending": sum(1 for item in evaluations if item["status"] == "pending_backtest_completion"),
            "rejectedBeforeSimulation": sum(1 for item in evaluations if item["status"] == "rejected_before_simulation"),
        },
        "gates": GATES,
    }
    write_json(args.run_dir / "gate_evaluation.json", {"summary": summary, "candidates": evaluations})
    write_json(args.run_dir / "survivors.json", survivors)
    (args.run_dir / "experiment_log.md").write_text(build_markdown(summary, evaluations), encoding="utf-8")
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
