#!/usr/bin/env python3
"""Generate public-source intraday strategy workflow candidates for Studio.

This script does not read market data and does not implement a backtest. It
only creates research payloads, workflow/SPEC drafts, and the fixed Studio
backtest/simulation protocol that should be executed by Strategy Studio.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
OUT_ROOT = ROOT / "artifacts" / "intraday_strategy_candidates_20260618"
GENERATED_AT = "2026-06-18T02:20:00Z"

BACKTEST_PROTOCOL = {
    "timeframe": "1h",
    "windows": {
        "inSample": {"startTime": "2020-06-01T00:00:00Z", "endTime": "2023-12-31T23:59:59Z"},
        "outOfSample": {"startTime": "2024-01-01T00:00:00Z", "endTime": "2025-12-31T23:59:59Z"},
        "paperObservation": {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-06-18T00:00:00Z"},
    },
    "execution": {
        "fillModel": {"type": "next_bar_open"},
        "commissionModel": "fixed_bps_research",
        "baseCostBpsPerPositionChange": 1.0,
        "costStressMultipliers": [1, 2, 3],
        "allowPyramiding": False,
        "flattenAtEnd": True,
    },
    "gates": {
        "outOfSample": "OOS total return > 0, Sharpe >= 0.5, max drawdown <= 15%, enough trades for the symbol/timeframe.",
        "costPressure": "The selected OOS variant must remain profitable under 3x configured costs.",
        "parameterStability": "Neighboring parameter variants must not collapse; prefer parameter plateaus over single best points.",
        "paperTradeAdmission": "Only after OOS/cost/stability pass, run paper-observation window; require positive return, positive Sharpe, drawdown <= 8%, and no execution diagnostics requiring block.",
        "simulation": "Run simulation only for candidates whose backtest gates are not poor; skip simulation when backtest is clearly rejected.",
        "optimization": "Run simulation-driven parameter optimization only when simulation shows enough edge and diagnostics identify a targeted parameter issue.",
    },
    "lookaheadPolicy": "Signals are evaluated from data available at current bar close; Studio backtest must execute on the next bar open and must not let OOS/paper data influence parameter selection.",
}


SOURCES: dict[str, dict[str, str]] = {
    "intraday_momentum": {
        "title": "Intraday Momentum: The First Half-Hour Return Predicts the Last Half-Hour Return",
        "url": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2440866",
        "summary": "Public paper motivates first-session return as a predictor of later-session direction; workflow uses completed early bars only.",
    },
    "vwap_execution": {
        "title": "VWAP Execution as an Optimal Strategy",
        "url": "https://arxiv.org/abs/1408.6118",
        "summary": "VWAP is a standard volume-weighted intraday benchmark; workflows use same-day cumulative VWAP as a state/filter.",
    },
    "vwap_optimal": {
        "title": "Volume Weighted Average Price Optimal Execution",
        "url": "https://arxiv.org/abs/1509.08503",
        "summary": "VWAP benchmark literature motivates volume-aware intraday price location and execution-cost sensitivity.",
    },
    "bollinger": {
        "title": "Bollinger Bands Thirty Years Later",
        "url": "https://arxiv.org/abs/1212.4890",
        "summary": "Bollinger literature frames rolling mean/volatility bands and spread variants; workflows test reversion and squeeze-breakout forms.",
    },
    "bollinger_practitioner": {
        "title": "Tales from the Trenches: A Simple Bollinger Band Strategy",
        "url": "https://www.investopedia.com/articles/trading/07/bollinger.asp",
        "summary": "Practitioner source describes lower/upper band reversal logic and highlights need for explicit stops/exits.",
    },
    "donchian": {
        "title": "Using Donchian Channels in Your Trading Strategy",
        "url": "https://www.investopedia.com/ask/answers/121714/how-are-donchian-channels-used-when-building-trading-strategies.asp",
        "summary": "Donchian channels define prior highest-high/lowest-low breakout levels; workflows shift channel levels to avoid current-bar leakage.",
    },
    "opening_range": {
        "title": "Spotting Breakouts As Easy As ACD",
        "url": "https://www.investopedia.com/articles/technical/04/032404.asp",
        "summary": "ACD/opening-range material motivates completed opening-range breakout and failure levels.",
    },
    "opening_price": {
        "title": "Master the Opening Price Principle for Trading Success",
        "url": "https://www.investopedia.com/articles/active-trading/012215/expert-trader-strategies-opening-price-principle.asp",
        "summary": "Opening price is treated as intraday support/resistance after the opening bar is known.",
    },
    "macd": {
        "title": "A Volume-Price-Adjusted MACD Trading Strategy with Sensitivity Calibration",
        "url": "https://arxiv.org/abs/2604.26063",
        "summary": "Recent public preprint motivates MACD with volume/volatility/intraday structure filters and OOS validation.",
    },
    "ma_rule": {
        "title": "Detailed study of a moving average trading rule",
        "url": "https://arxiv.org/abs/1907.00212",
        "summary": "Moving-average rule study links edge to autocorrelation and lookback choice; workflows test short intraday MA variants.",
    },
    "rsi": {
        "title": "Relative Strength Index",
        "url": "https://en.wikipedia.org/wiki/Relative_strength_index",
        "summary": "RSI is a bounded momentum oscillator; workflows test reversal and momentum interpretations with explicit thresholds.",
    },
    "pairs": {
        "title": "A General Framework for Pairs Trading with a Control-Theoretic Point of View",
        "url": "https://arxiv.org/abs/1608.03636",
        "summary": "Pairs-trading framework monitors a spread between related assets; workflow draft uses QQQ/SPY z-score spread as a research candidate.",
    },
}


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    name: str
    source_key: str
    symbols: tuple[str, ...]
    signal_type: str
    parameters: dict[str, Any]
    variants: list[dict[str, Any]]
    theory: str


def candidates() -> list[Candidate]:
    raw = [
        ("day20-001", "EMA 6/18 intraday trend", "ma_rule", ("SPY",), "ema_cross", {"fast": 6, "slow": 18}, [{"fast": 4, "slow": 14}, {"fast": 6, "slow": 18}, {"fast": 8, "slow": 24}], "Short EMA above slow EMA follows intraday autocorrelation."),
        ("day20-002", "QQQ EMA momentum", "ma_rule", ("QQQ",), "ema_cross", {"fast": 6, "slow": 20}, [{"fast": 4, "slow": 16}, {"fast": 6, "slow": 20}, {"fast": 8, "slow": 26}], "Nasdaq ETF EMA momentum candidate."),
        ("day20-003", "SPY Donchian breakout", "donchian", ("SPY",), "donchian_breakout", {"lookback": 10}, [{"lookback": 8}, {"lookback": 10}, {"lookback": 14}], "Prior high/low channel breakout."),
        ("day20-004", "QQQ Donchian breakout", "donchian", ("QQQ",), "donchian_breakout", {"lookback": 12}, [{"lookback": 8}, {"lookback": 12}, {"lookback": 16}], "QQQ prior-window channel breakout."),
        ("day20-005", "SPY Bollinger fade", "bollinger", ("SPY",), "bollinger_reversion", {"lookback": 20, "z": 2.0}, [{"lookback": 16, "z": 1.8}, {"lookback": 20, "z": 2.0}, {"lookback": 24, "z": 2.2}], "Fade statistically stretched price from rolling mean."),
        ("day20-006", "QQQ Bollinger fade", "bollinger_practitioner", ("QQQ",), "bollinger_reversion", {"lookback": 20, "z": 2.0}, [{"lookback": 14, "z": 1.8}, {"lookback": 20, "z": 2.0}, {"lookback": 28, "z": 2.2}], "QQQ band-touch reversal with explicit exits."),
        ("day20-007", "Bollinger squeeze breakout", "bollinger", ("SPY",), "bollinger_squeeze_breakout", {"lookback": 20, "widthQuantile": 0.2}, [{"lookback": 20, "widthQuantile": 0.25}, {"lookback": 20, "widthQuantile": 0.2}, {"lookback": 24, "widthQuantile": 0.25}], "Trade breakouts only after compressed band width."),
        ("day20-008", "RSI 14 reversal", "rsi", ("SPY",), "rsi_reversion", {"period": 14, "low": 30, "high": 70}, [{"period": 10, "low": 30, "high": 70}, {"period": 14, "low": 30, "high": 70}, {"period": 14, "low": 25, "high": 75}], "Buy oversold and sell overbought RSI states."),
        ("day20-009", "QQQ RSI momentum", "rsi", ("QQQ",), "rsi_momentum", {"period": 14, "low": 40, "high": 60, "trendFast": 8, "trendSlow": 26}, [{"period": 10, "low": 40, "high": 60}, {"period": 14, "low": 40, "high": 60}, {"period": 14, "low": 35, "high": 65}], "RSI momentum gated by EMA trend."),
        ("day20-010", "SPY MACD volume filter", "macd", ("SPY",), "macd_volume_cross", {"fast": 12, "slow": 26, "signal": 9}, [{"fast": 8, "slow": 21, "signal": 5}, {"fast": 12, "slow": 26, "signal": 9}, {"fast": 10, "slow": 30, "signal": 9}], "MACD cross confirmed by above-median hourly volume."),
        ("day20-011", "QQQ MACD volume filter", "macd", ("QQQ",), "macd_volume_cross", {"fast": 12, "slow": 26, "signal": 9}, [{"fast": 8, "slow": 21, "signal": 5}, {"fast": 12, "slow": 26, "signal": 9}, {"fast": 10, "slow": 30, "signal": 9}], "QQQ volume-confirmed MACD cross."),
        ("day20-012", "SPY VWAP reclaim trend", "vwap_execution", ("SPY",), "vwap_cross", {"threshold": 0.001}, [{"threshold": 0.0005}, {"threshold": 0.001}, {"threshold": 0.0015}], "Follow price crossing away from same-day VWAP."),
        ("day20-013", "QQQ VWAP extreme fade", "vwap_optimal", ("QQQ",), "vwap_fade", {"threshold": 0.003, "rsi": "30/70"}, [{"threshold": 0.002, "rsi": "35/65"}, {"threshold": 0.003, "rsi": "30/70"}, {"threshold": 0.004, "rsi": "25/75"}], "Fade stretched distance from same-day VWAP with RSI confirmation."),
        ("day20-014", "SPY opening range breakout", "opening_range", ("SPY",), "opening_range_breakout", {"afterBar": 1}, [{"afterBar": 1}, {"afterBar": 2}, {"afterBar": 3}], "Trade break of completed first-hour high/low."),
        ("day20-015", "QQQ opening price failure", "opening_price", ("QQQ",), "opening_price_failure", {"afterBar": 2}, [{"afterBar": 1}, {"afterBar": 2}, {"afterBar": 3}], "Fade failed break around first-hour range and day open."),
        ("day20-016", "QQQ ACD ATR breakout", "opening_range", ("QQQ",), "acd_atr_breakout", {"afterBar": 1, "atrPeriod": 14, "atrMult": 0.3}, [{"afterBar": 1, "atrMult": 0.2}, {"afterBar": 1, "atrMult": 0.3}, {"afterBar": 2, "atrMult": 0.3}], "Opening range plus ATR offset breakout."),
        ("day20-017", "SPY Keltner ATR breakout", "donchian", ("SPY",), "keltner_breakout", {"lookback": 20, "atrMult": 1.5}, [{"lookback": 16, "atrMult": 1.2}, {"lookback": 20, "atrMult": 1.5}, {"lookback": 24, "atrMult": 1.6}], "EMA plus ATR envelope breakout."),
        ("day20-018", "QQQ ATR channel reversion", "bollinger_practitioner", ("QQQ",), "atr_channel_reversion", {"lookback": 20, "atrZ": 2.0}, [{"lookback": 16, "atrZ": 1.5}, {"lookback": 20, "atrZ": 2.0}, {"lookback": 24, "atrZ": 2.2}], "Fade close far from SMA in ATR units."),
        ("day20-019", "QQQ/SPY pair z-score", "pairs", ("QQQ", "SPY"), "pair_spread_zscore", {"lookback": 60, "z": 2.0, "beta": 1.0}, [{"lookback": 40, "z": 1.5}, {"lookback": 60, "z": 2.0}, {"lookback": 80, "z": 2.0}], "Long QQQ/short SPY spread when QQQ underperforms; reverse when rich."),
        ("day20-020", "SPY first-hour continuation", "intraday_momentum", ("SPY",), "first_hour_continuation", {"afterBar": 4, "threshold": 0.0015}, [{"afterBar": 3, "threshold": 0.001}, {"afterBar": 4, "threshold": 0.0015}, {"afterBar": 5, "threshold": 0.002}], "Continue direction implied by first-hour return later in the session."),
    ]
    return [Candidate(*item) for item in raw]


def workflow_for(candidate: Candidate) -> dict[str, Any]:
    symbol = candidate.symbols[0]
    return {
        "workflowId": f"research_{candidate.candidate_id}",
        "name": candidate.name,
        "description": candidate.theory,
        "runtimeMode": "research",
        "metadata": {
            "researchCandidateId": candidate.candidate_id,
            "sourceUrl": SOURCES[candidate.source_key]["url"],
            "generatedAt": GENERATED_AT,
            "stage": "candidate_workflow_draft",
        },
        "nodes": [
            {
                "nodeId": "market_bars",
                "type": "input.market_bars",
                "title": "Market Bars",
                "config": {
                    "symbol": symbol,
                    "symbols": list(candidate.symbols),
                    "timeframe": BACKTEST_PROTOCOL["timeframe"],
                },
                "outputObjectType": "market_bars",
            },
            {
                "nodeId": "indicator_features",
                "type": "feature.indicator_pack",
                "title": "Indicator Features",
                "config": {"symbol": symbol, "featureSet": candidate.signal_type, "parameters": candidate.parameters},
                "outputObjectType": "feature_set",
            },
            {
                "nodeId": "signal_rules",
                "type": "decision.signal_rule_engine",
                "title": "Signal Rules",
                "config": {
                    "strategyType": candidate.signal_type,
                    "direction": "long_short",
                    "parameters": candidate.parameters,
                    "noLookahead": True,
                    "decisionTime": "bar_close",
                },
                "outputObjectType": "decision_result",
            },
            {
                "nodeId": "trade_signal_batch",
                "type": "execution.trade_signal_batch",
                "title": "Trade Signal Batch",
                "config": {"channel": "strategy_studio.trade_signals", "execution": BACKTEST_PROTOCOL["execution"]},
                "outputObjectType": "trade_signal_batch",
            },
        ],
        "edges": [
            {"fromNodeId": "market_bars", "toNodeId": "indicator_features", "fromPath": "$.data.bars", "toInputKey": "bars"},
            {"fromNodeId": "indicator_features", "toNodeId": "signal_rules", "fromPath": "$", "toInputKey": "features"},
            {"fromNodeId": "signal_rules", "toNodeId": "trade_signal_batch", "fromPath": "$", "toInputKey": "decision"},
        ],
        "executionProfile": {
            "subscriptionTargets": [{"symbol": item, "timeframe": BACKTEST_PROTOCOL["timeframe"]} for item in candidate.symbols],
            "runtimeMode": "research",
        },
        "outputContract": {"type": "trade_signal_batch", "publishable": True},
    }


def spec_for(candidate: Candidate) -> dict[str, Any]:
    source = SOURCES[candidate.source_key]
    return {
        "candidateId": candidate.candidate_id,
        "name": candidate.name,
        "generatedAt": GENERATED_AT,
        "status": "pending_studio_backtest",
        "source": source,
        "sourceSummary": source["summary"],
        "theory": candidate.theory,
        "workflow": workflow_for(candidate),
        "parameterVariants": candidate.variants,
        "implementableFields": {
            "symbols": list(candidate.symbols),
            "timeframe": BACKTEST_PROTOCOL["timeframe"],
            "signalType": candidate.signal_type,
            "parameters": candidate.parameters,
            "nodeTypes": ["input.market_bars", "feature.indicator_pack", "decision.signal_rule_engine", "execution.trade_signal_batch"],
            "backtestProtocol": BACKTEST_PROTOCOL,
        },
        "noLookahead": {
            "statement": "The workflow must compute indicators from bars available at current bar close and rely on Studio next_bar_open execution.",
            "guards": [
                "Rolling features must use historical windows only.",
                "Opening range features must wait until the opening range is complete.",
                "VWAP features must use same-session cumulative price-volume only up to decision time.",
                "Backtest parameter selection must use in-sample only; OOS and paper-observation are locked evaluation windows.",
            ],
        },
        "screeningState": {
            "backtest": "pending",
            "simulation": "blocked_until_backtest_not_poor",
            "optimization": "blocked_until_simulation_evidence",
            "failureReason": "not_evaluated_by_studio_backtest_or_simulation",
        },
    }


def backtest_queue_item(spec: dict[str, Any]) -> dict[str, Any]:
    workflow = spec["workflow"]
    items = []
    for variant_id, params in enumerate(spec["parameterVariants"], start=1):
        merged = {**spec["implementableFields"]["parameters"], **params}
        for window_name in ["inSample", "outOfSample", "paperObservation"]:
            window = BACKTEST_PROTOCOL["windows"][window_name]
            items.append(
                {
                    "candidateId": spec["candidateId"],
                    "variantId": f"{spec['candidateId']}-v{variant_id}",
                    "window": window_name,
                    "workflowId": workflow["workflowId"],
                    "symbols": spec["implementableFields"]["symbols"],
                    "timeframe": BACKTEST_PROTOCOL["timeframe"],
                    "startTime": window["startTime"],
                    "endTime": window["endTime"],
                    "parameters": {"workflowVariables": merged},
                    "execution": BACKTEST_PROTOCOL["execution"],
                    "tags": ["research-candidate", spec["candidateId"], window_name],
                }
            )
    return {"candidateId": spec["candidateId"], "workflowId": workflow["workflowId"], "items": items}


def research_payload(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"{spec['candidateId']} {spec['name']}",
        "description": json.dumps(spec, ensure_ascii=False, indent=2),
        "contentFormat": "markdown",
        "sourceUrl": spec["source"]["url"],
        "author": "Codex research run 2026-06-18",
        "symbolsMentioned": spec["implementableFields"]["symbols"],
        "timeframesMentioned": [BACKTEST_PROTOCOL["timeframe"]],
        "tags": ["intraday", "candidate-workflow", "public-source", "pending-backtest"],
        "rightsStatus": "public_summary",
        "note": "Workflow/SPEC draft only. Backtest, simulation, and optimization must be run by Studio services.",
    }


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default=str(OUT_ROOT))
    args = parser.parse_args()
    out = Path(args.output_dir)
    specs = [spec_for(item) for item in candidates()]
    for spec in specs:
        write_json(out / "specs" / f"{spec['candidateId']}.json", spec)
        write_json(out / "workflows" / f"{spec['workflow']['workflowId']}.json", spec["workflow"])

    queue = [backtest_queue_item(spec) for spec in specs]
    payloads = [research_payload(spec) for spec in specs]
    summary = {
        "generatedAt": GENERATED_AT,
        "totalCandidates": len(specs),
        "retainedCount": 0,
        "retained": [],
        "pendingEvaluation": [{"candidateId": spec["candidateId"], "workflowId": spec["workflow"]["workflowId"]} for spec in specs],
        "rejected": [],
        "protocol": BACKTEST_PROTOCOL,
    }
    write_json(out / "candidate_specs.json", specs)
    write_json(out / "studio_backtest_queue.json", queue)
    write_json(out / "experiment_summary.json", summary)
    write_json(out / "experiment_results.json", [{"candidateId": spec["candidateId"], "status": "pending_studio_backtest", "failureReasons": ["not_evaluated_by_studio_backtest_or_simulation"]} for spec in specs])
    (out / "research_payloads.jsonl").write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in payloads), encoding="utf-8")
    md = ["# Intraday Strategy Candidate Experiment", "", f"Generated at: {GENERATED_AT}", "", "Status: workflow/SPEC candidates generated; official backtest/simulation pending in Studio.", "", "## Pending Studio Backtest"]
    md.extend(f"- {spec['candidateId']} {spec['name']} -> {spec['workflow']['workflowId']}" for spec in specs)
    (out / "experiment_log.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
