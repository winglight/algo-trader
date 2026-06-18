#!/usr/bin/env python3
"""Generate MNQ intraday Strategy Studio candidates.

This creates workflow/SPEC drafts only. It does not read market data and does
not implement a backtest; generated queues are intended for Studio services.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.generate_intraday_strategy_candidates import (
    BACKTEST_PROTOCOL,
    GENERATED_AT,
    Candidate,
    backtest_queue_item,
    research_payload,
    spec_for,
    write_json,
)


OUT_ROOT = ROOT / "artifacts" / "intraday_strategy_candidates_20260618_mnq"
MNQ_WINDOWS = {
    "inSample": {"startTime": "2024-06-03T00:00:00Z", "endTime": "2025-06-30T23:59:59Z"},
    "outOfSample": {"startTime": "2025-07-01T00:00:00Z", "endTime": "2025-12-31T23:59:59Z"},
    "paperObservation": {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-06-18T00:00:00Z"},
}


def mnq_candidates() -> list[Candidate]:
    raw = [
        ("mnq-001", "MNQ EMA pullback trend", "ma_rule", ("MNQ",), "ema_cross", {"fast": 9, "slow": 21}, [{"fast": 6, "slow": 18}, {"fast": 9, "slow": 21}, {"fast": 12, "slow": 30}], "Use 5m EMA trend state, enter after pullback recovery; decision uses completed bar only."),
        ("mnq-002", "MNQ Donchian micro breakout", "donchian", ("MNQ",), "donchian_breakout", {"lookback": 24}, [{"lookback": 18}, {"lookback": 24}, {"lookback": 36}], "Break prior 5m channel highs/lows; current bar is excluded from channel construction."),
        ("mnq-003", "MNQ VWAP reclaim", "vwap_execution", ("MNQ",), "vwap_cross", {"threshold": 0.0008}, [{"threshold": 0.0005}, {"threshold": 0.0008}, {"threshold": 0.0012}], "Trade confirmed reclaim/rejection of same-session VWAP, with next-bar-open execution."),
        ("mnq-004", "MNQ VWAP stretch fade", "vwap_optimal", ("MNQ",), "vwap_fade", {"threshold": 0.0025, "rsi": "30/70"}, [{"threshold": 0.0018, "rsi": "35/65"}, {"threshold": 0.0025, "rsi": "30/70"}, {"threshold": 0.0035, "rsi": "25/75"}], "Fade large distance from session VWAP only after the stretched bar closes."),
        ("mnq-005", "MNQ Bollinger volatility squeeze", "bollinger", ("MNQ",), "bollinger_squeeze_breakout", {"lookback": 20, "widthQuantile": 0.2}, [{"lookback": 16, "widthQuantile": 0.25}, {"lookback": 20, "widthQuantile": 0.2}, {"lookback": 24, "widthQuantile": 0.25}], "Use compressed 5m Bollinger width as setup, then trade completed-bar breakout."),
        ("mnq-006", "MNQ Bollinger mean reversion", "bollinger_practitioner", ("MNQ",), "bollinger_reversion", {"lookback": 20, "z": 2.0}, [{"lookback": 14, "z": 1.8}, {"lookback": 20, "z": 2.0}, {"lookback": 28, "z": 2.2}], "Fade 5m band extremes with no current-bar leakage in rolling bands."),
        ("mnq-007", "MNQ RSI exhaustion reversal", "rsi", ("MNQ",), "rsi_reversion", {"period": 14, "low": 25, "high": 75}, [{"period": 10, "low": 25, "high": 75}, {"period": 14, "low": 25, "high": 75}, {"period": 14, "low": 30, "high": 70}], "Trade RSI exhaustion states only after oscillator value is finalized at bar close."),
        ("mnq-008", "MNQ MACD volume impulse", "macd", ("MNQ",), "macd_volume_cross", {"fast": 8, "slow": 21, "signal": 5}, [{"fast": 6, "slow": 18, "signal": 5}, {"fast": 8, "slow": 21, "signal": 5}, {"fast": 12, "slow": 26, "signal": 9}], "Use faster 5m MACD cross with volume confirmation from completed bars."),
        ("mnq-009", "MNQ opening range continuation", "opening_range", ("MNQ",), "opening_range_breakout", {"afterBar": 6}, [{"afterBar": 3}, {"afterBar": 6}, {"afterBar": 9}], "Trade break of completed early-session range; no signal before range is fully observed."),
        ("mnq-010", "MNQ first-hour continuation", "intraday_momentum", ("MNQ",), "first_hour_continuation", {"afterBar": 12, "threshold": 0.0015}, [{"afterBar": 6, "threshold": 0.001}, {"afterBar": 12, "threshold": 0.0015}, {"afterBar": 18, "threshold": 0.002}], "Use completed first-hour return as directional state for later intraday continuation."),
    ]
    return [Candidate(*item) for item in raw]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default=str(OUT_ROOT))
    args = parser.parse_args()

    original_timeframe = BACKTEST_PROTOCOL["timeframe"]
    original_windows = dict(BACKTEST_PROTOCOL["windows"])
    BACKTEST_PROTOCOL["timeframe"] = "5m"
    BACKTEST_PROTOCOL["windows"] = MNQ_WINDOWS
    try:
        out = Path(args.output_dir)
        specs = [spec_for(item) for item in mnq_candidates()]
        for spec in specs:
            write_json(out / "specs" / f"{spec['candidateId']}.json", spec)
            write_json(out / "workflows" / f"{spec['workflow']['workflowId']}.json", spec["workflow"])
        queue = [backtest_queue_item(spec) for spec in specs]
        payloads = [research_payload(spec) for spec in specs]
        summary: dict[str, Any] = {
            "generatedAt": GENERATED_AT,
            "totalCandidates": len(specs),
            "retainedCount": 0,
            "retained": [],
            "pendingEvaluation": [{"candidateId": spec["candidateId"], "workflowId": spec["workflow"]["workflowId"]} for spec in specs],
            "rejected": [],
            "protocol": BACKTEST_PROTOCOL,
            "note": "MNQ extension batch generated after SPY/QQQ batch was rejected before simulation.",
        }
        write_json(out / "candidate_specs.json", specs)
        write_json(out / "studio_backtest_queue.json", queue)
        write_json(out / "experiment_summary.json", summary)
        write_json(
            out / "experiment_results.json",
            [
                {
                    "candidateId": spec["candidateId"],
                    "status": "pending_studio_backtest",
                    "failureReasons": ["not_evaluated_by_studio_backtest_or_simulation"],
                }
                for spec in specs
            ],
        )
        (out / "research_payloads.jsonl").write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in payloads),
            encoding="utf-8",
        )
        md = [
            "# MNQ Intraday Strategy Candidate Experiment",
            "",
            f"Generated at: {GENERATED_AT}",
            "",
            "Status: workflow/SPEC candidates generated; official Studio backtest/simulation pending.",
            "",
            "## Pending Studio Backtest",
        ]
        md.extend(f"- {spec['candidateId']} {spec['name']} -> {spec['workflow']['workflowId']}" for spec in specs)
        (out / "experiment_log.md").write_text("\n".join(md) + "\n", encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    finally:
        BACKTEST_PROTOCOL["timeframe"] = original_timeframe
        BACKTEST_PROTOCOL["windows"] = original_windows


if __name__ == "__main__":
    main()
