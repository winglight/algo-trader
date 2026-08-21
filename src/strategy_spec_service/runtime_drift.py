"""Deterministic drift classification for Strategy Spec runtime evaluation."""

from __future__ import annotations

from typing import Any, Mapping

from .runtime_evaluation_schemas import StrategySpecRuntimeDriftThresholds


IMMEDIATE_PAUSE_DRIFT_TYPES = frozenset({"execution_drift", "data_drift", "logic_drift"})


def requires_immediate_pause(drift_type: str) -> bool:
    return drift_type in IMMEDIATE_PAUSE_DRIFT_TYPES


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed


def _metric(payload: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in payload:
            return payload.get(name)
    metrics = payload.get("metrics")
    if isinstance(metrics, Mapping):
        for name in names:
            if name in metrics:
                return metrics.get(name)
    return None


def _relative_deviation(current: float | None, baseline: float | None) -> float | None:
    if current is None or baseline is None:
        return None
    denominator = abs(baseline)
    if denominator <= 1e-9:
        return abs(current - baseline) if abs(current) > 1e-9 else 0.0
    return abs(current - baseline) / denominator


def _string(payload: Mapping[str, Any], *names: str) -> str | None:
    value = _metric(payload, *names)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def classify_runtime_drift(
    *,
    paper: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
    thresholds: StrategySpecRuntimeDriftThresholds,
    min_trades: int,
) -> dict[str, Any]:
    trade_count = int(_number(_metric(paper, "tradeCount", "trade_count")) or 0)
    if baseline is None:
        return {
            "driftType": "baseline_missing",
            "summary": "No backtest baseline is configured for this deployment.",
            "details": {"tradeCount": trade_count, "baselineConfigured": False},
        }
    paper_spec_hash = _string(paper, "specHash")
    baseline_spec_hash = _string(baseline, "specHash")
    if paper_spec_hash and baseline_spec_hash and paper_spec_hash != baseline_spec_hash:
        return {
            "driftType": "logic_drift",
            "summary": "Runtime SPEC hash differs from the frozen baseline hash.",
            "details": {
                "tradeCount": trade_count,
                "baselineConfigured": True,
                "immediatePause": True,
                "reasonCode": "SPEC_HASH_MISMATCH",
                "evidence": ["specHash mismatch"],
            },
        }
    execution_mode = (_string(paper, "executionMode", "accountMode", "mode") or "").lower()
    if _metric(baseline, "paperOnly") is True and execution_mode in {
        "live",
        "real",
        "production",
    }:
        return {
            "driftType": "logic_drift",
            "summary": "A paper-only Strategy Audit cohort is running in a live execution mode.",
            "details": {
                "tradeCount": trade_count,
                "baselineConfigured": True,
                "immediatePause": True,
                "reasonCode": "PAPER_MODE_MISMATCH",
                "executionMode": execution_mode,
                "evidence": ["paper-only cohort imported into live execution mode"],
            },
        }
    if trade_count <= 0:
        return {
            "driftType": "insufficient_data",
            "summary": "No filled trades are available for this deployment in the selected period.",
            "details": {"tradeCount": trade_count, "baselineConfigured": True},
        }
    if trade_count < min_trades:
        return {
            "driftType": "random_variation",
            "summary": "Paper sample size is below the configured minimum for firm judgement.",
            "details": {"tradeCount": trade_count, "minTrades": min_trades, "baselineConfigured": True},
        }

    baseline_trade_count = _number(_metric(baseline, "tradeCount", "trade_count", "signalFrequency"))
    paper_win_rate = _number(_metric(paper, "winRate", "win_rate"))
    baseline_win_rate = _number(_metric(baseline, "winRate", "win_rate"))
    paper_profit_factor = _number(_metric(paper, "profitFactor", "profit_factor"))
    baseline_profit_factor = _number(_metric(baseline, "profitFactor", "profit_factor"))
    paper_drawdown = _number(_metric(paper, "maxDrawdown", "max_drawdown"))
    baseline_drawdown = _number(_metric(baseline, "maxDrawdown", "max_drawdown"))
    paper_slippage = _number(_metric(paper, "averageSlippage", "average_slippage", "realizedSlippage"))
    baseline_slippage = _number(_metric(baseline, "assumedSlippage", "averageSlippage", "average_slippage"))
    order_rejections = int(_number(_metric(paper, "orderRejections", "order_rejections", "rejectedOrderCount")) or 0)
    latency = _number(_metric(paper, "latencyMs", "averageLatencyMs"))
    baseline_latency = _number(_metric(baseline, "latencyMs", "averageLatencyMs"))

    trade_count_deviation = _relative_deviation(float(trade_count), baseline_trade_count)
    win_rate_deviation = _relative_deviation(paper_win_rate, baseline_win_rate)
    profit_factor_deviation = _relative_deviation(paper_profit_factor, baseline_profit_factor)
    drawdown_multiplier = (
        paper_drawdown / baseline_drawdown
        if paper_drawdown is not None and baseline_drawdown is not None and baseline_drawdown > 1e-9
        else None
    )
    slippage_deviation = _relative_deviation(paper_slippage, baseline_slippage)
    latency_deviation = _relative_deviation(latency, baseline_latency)

    evidence: list[str] = []
    drift_type = "random_variation"
    summary = "Paper performance remains within configured baseline drift thresholds."

    data_issue_count = int(_number(_metric(paper, "marketDataGapCount", "subscriptionErrorCount", "timeframeMismatchCount")) or 0)
    runtime_exceptions = int(_number(_metric(paper, "runtimeExceptionCount", "runtimeExceptions")) or 0)
    if data_issue_count > 0 or runtime_exceptions > 0:
        drift_type = "data_drift"
        summary = "Runtime data quality or runtime exception signals indicate data drift."
        evidence.append(f"dataIssueCount={data_issue_count}, runtimeExceptions={runtime_exceptions}")
    elif (
        order_rejections > 0
        or (slippage_deviation is not None and slippage_deviation > thresholds.slippage_deviation_warning)
        or (latency_deviation is not None and latency_deviation > thresholds.slippage_deviation_warning)
    ):
        drift_type = "execution_drift"
        summary = "Execution quality deviated from baseline assumptions."
        evidence.append(f"orderRejections={order_rejections}")
        if slippage_deviation is not None:
            evidence.append(f"slippageDeviation={slippage_deviation:.4f}")
        if latency_deviation is not None:
            evidence.append(f"latencyDeviation={latency_deviation:.4f}")
    elif trade_count_deviation is not None and trade_count_deviation > thresholds.trade_count_deviation_warning:
        drift_type = "signal_drift"
        summary = "Signal or trade frequency deviated from the backtest baseline."
        evidence.append(f"tradeCountDeviation={trade_count_deviation:.4f}")
    elif (
        (win_rate_deviation is not None and win_rate_deviation > thresholds.win_rate_deviation_warning)
        or (profit_factor_deviation is not None and profit_factor_deviation > thresholds.profit_factor_deviation_warning)
        or (drawdown_multiplier is not None and drawdown_multiplier > thresholds.max_drawdown_warning_multiplier)
    ):
        drift_type = "market_drift"
        summary = "Outcome metrics moved away from the baseline while execution and signal quality stayed acceptable."
        if win_rate_deviation is not None:
            evidence.append(f"winRateDeviation={win_rate_deviation:.4f}")
        if profit_factor_deviation is not None:
            evidence.append(f"profitFactorDeviation={profit_factor_deviation:.4f}")
        if drawdown_multiplier is not None:
            evidence.append(f"drawdownMultiplier={drawdown_multiplier:.4f}")

    return {
        "driftType": drift_type,
        "summary": summary,
        "details": {
            "tradeCount": trade_count,
            "baselineConfigured": True,
            "tradeCountDeviation": trade_count_deviation,
            "winRateDeviation": win_rate_deviation,
            "profitFactorDeviation": profit_factor_deviation,
            "maxDrawdownMultiplier": drawdown_multiplier,
            "slippageDeviation": slippage_deviation,
            "latencyDeviation": latency_deviation,
            "orderRejections": order_rejections,
            "evidence": evidence,
        },
    }
