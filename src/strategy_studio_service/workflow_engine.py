"""Workflow engine for Strategy Studio DAG execution."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
import hashlib
import json
import os
from math import sqrt
from statistics import pstdev
from typing import Any, Awaitable, Callable, Mapping, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from src.market_data.storage import DataUnavailableError, HistoricalDataProvider
from src.risk.pre_entry import evaluate_pre_entry_trend_risk

from .builtin_nodes import (
    AnalysisMarketRegimeNode,
    AnalysisNewsSentimentNode,
    ContentNewsFetchNode,
    DecisionCodedSignalNode,
    DecisionSignalRuleEngineNode,
    DecisionEESignalEngineNode,
    ExecutionTradeSignalBatchNode,
    FeatureIndicatorPackNode,
    RiskSignalGuardrailsNode,
    RiskTrendGuardrailsNode,
    RiskVolatilityRangeGateNode,
    SelectorSymbolRankerNode,
    SourceAccountPositionsNode,
    SourceMarketBarsNode,
    SourceMarketQuoteNode,
    SourceOptionChainNode,
    SourceRealtimeSubscriptionNode,
)
from .node_framework import NodeContext as RuntimeNodeContext
from .schemas import (
    StrategyStudioNodeDefinition,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowValidationIssue,
    strategy_studio_node_compatible_from_paths,
    strategy_studio_node_input_contracts,
    strategy_studio_node_output_contract,
    strategy_studio_node_primary_from_path,
)

_US_EASTERN = ZoneInfo("America/New_York")
_OPTION_LATE_CLOSE_UNDERLYINGS = frozenset({"SPY", "QQQ", "IWM"})


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _is_us_equity_option_session(timestamp: Any, symbol: Any = None) -> bool:
    parsed = _parse_timestamp(timestamp)
    if parsed is None:
        return False
    eastern = parsed.astimezone(_US_EASTERN)
    if eastern.weekday() >= 5:
        return False
    start = time(9, 30)
    symbol_token = str(symbol or "").strip().upper()
    end = time(16, 15) if symbol_token in _OPTION_LATE_CLOSE_UNDERLYINGS else time(16, 0)
    current = eastern.time()
    return start <= current <= end


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("%", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any, *, default: int) -> int:
    parsed = _coerce_float(value)
    if parsed is None:
        return default
    return int(parsed)


def _is_active_account_position(position: Mapping[str, Any]) -> bool:
    for key in (
        "position",
        "netPosition",
        "net_position",
        "quantity",
        "netQuantity",
        "net_quantity",
        "size",
    ):
        if key not in position:
            continue
        value = _coerce_float(position.get(key))
        if value is None:
            continue
        return abs(value) > 1e-9
    return True


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        return lowered in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _normalize_symbol(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text or None


def _bars_to_dicts(items: Sequence[MarketDataBarPayload]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _bar_timestamp(bar: Mapping[str, Any]) -> datetime | None:
    return _parse_timestamp(bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start"))


def _merge_bars_by_timestamp(*groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    undated: list[dict[str, Any]] = []
    for group in groups:
        for item in group:
            if not isinstance(item, Mapping):
                continue
            record = dict(item)
            timestamp = _bar_timestamp(record)
            if timestamp is None:
                undated.append(record)
                continue
            merged[timestamp.astimezone(UTC).isoformat()] = record
    dated = sorted(merged.values(), key=lambda item: _bar_timestamp(item) or datetime.min.replace(tzinfo=UTC))
    return [*undated, *dated]


def _infer_interval_seconds_from_timestamps(timestamps: Sequence[Any]) -> int | None:
    parsed = [
        item.astimezone(UTC)
        for item in (_parse_timestamp(value) for value in timestamps)
        if item is not None
    ]
    if len(parsed) < 2:
        return None
    deltas = [
        int((current - previous).total_seconds())
        for previous, current in zip(parsed[:-1], parsed[1:], strict=False)
        if int((current - previous).total_seconds()) > 0
    ]
    if not deltas:
        return None
    deltas.sort()
    return deltas[len(deltas) // 2]


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _interval_seconds(timeframe: str) -> int:
    normalized = (timeframe or "").strip().lower()
    if not normalized:
        return 300
    if normalized.startswith("bar_"):
        normalized = normalized[4:]
    digits = "".join(char for char in normalized if char.isdigit())
    unit = normalized[len(digits) :]
    magnitude = int(digits or "1")
    mapping = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "mo": 2592000,
        "y": 31536000,
    }
    return magnitude * mapping.get(unit, 300)


def _history_window_seconds_for_bars(lookback_bars: int, interval_seconds: int) -> int:
    base_seconds = max(lookback_bars, 1) * max(interval_seconds, 1)
    if interval_seconds < 3600:
        multiplier = 4
        minimum_seconds = 4 * 86400
    elif interval_seconds < 86400:
        multiplier = 3
        minimum_seconds = 14 * 86400
    else:
        multiplier = 2
        minimum_seconds = 120 * 86400
    return max(base_seconds * multiplier, minimum_seconds)


def _duration_seconds(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = int(float(value))
        return seconds if seconds > 0 else None
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    digits = "".join(char for char in normalized if char.isdigit())
    unit = normalized[len(digits) :]
    magnitude = int(digits or "1")
    mapping = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "mo": 2592000,
        "y": 31536000,
    }
    seconds = magnitude * mapping.get(unit, 0)
    return seconds if seconds > 0 else None


def _json_path_get(payload: Any, path: str) -> Any:
    normalized = (path or "$").strip()
    if normalized in {"", "$"}:
        return payload
    if not normalized.startswith("$."):
        if normalized.startswith("."):
            normalized = f"${normalized}"
        elif normalized.startswith("$"):
            raise ValueError(f"Unsupported JSON path: {path}")
        else:
            normalized = f"$.{normalized.lstrip('.')}"
    current = payload
    for token in normalized[2:].split("."):
        if isinstance(current, Mapping):
            current = current.get(token)
        else:
            return None
    return current


def _unwrap_node_output_data(payload: Any) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if isinstance(data, Mapping):
        return data
    return payload


def _extract_signal_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    signals: list[dict[str, Any]] = []
    for candidate in candidates:
        raw_signals = candidate.get("signals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            for item in raw_signals:
                if isinstance(item, Mapping):
                    signals.append(dict(item))
        latest_signal = candidate.get("latestSignal")
        if not signals and isinstance(latest_signal, Mapping):
            signals.append(dict(latest_signal))
    return signals


def _extract_runtime_signal_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    signals: list[dict[str, Any]] = []
    saw_runtime_contract = False
    for candidate in candidates:
        if "runtimeSignals" in candidate or "latestSignal" in candidate:
            saw_runtime_contract = True
        raw_signals = candidate.get("runtimeSignals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            for item in raw_signals:
                if isinstance(item, Mapping):
                    signals.append(dict(item))
        latest_signal = candidate.get("latestSignal")
        if not signals and isinstance(latest_signal, Mapping):
            signals.append(dict(latest_signal))
    if signals:
        return signals
    if saw_runtime_contract:
        return []
    return _extract_signal_rows(payload)


def _wma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = []
    weights = list(range(1, period + 1))
    divisor = float(sum(weights))
    for index in range(len(values)):
        if index + 1 < period:
            result.append(None)
            continue
        window = values[index - period + 1 : index + 1]
        if any(item is None for item in window):
            result.append(None)
            continue
        weighted = sum(float(value) * weight for value, weight in zip(window, weights, strict=False))
        result.append(weighted / divisor)
    return result


def _hma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    if period <= 1:
        return [float(value) if value is not None else None for value in values]
    half_period = max(int(period / 2), 1)
    sqrt_period = max(int(sqrt(period)), 1)
    wma_half = _wma_series(values, half_period)
    wma_full = _wma_series(values, period)
    diff: list[float | None] = []
    for half, full in zip(wma_half, wma_full, strict=False):
        if half is None or full is None:
            diff.append(None)
        else:
            diff.append((2.0 * half) - full)
    return _wma_series(diff, sqrt_period)


def _rsi_series(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) <= period:
        return result
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[:-1], values[1:], strict=False):
        if previous is None or current is None:
            gains.append(0.0)
            losses.append(0.0)
            continue
        delta = float(current) - float(previous)
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    result[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    for offset, (gain, loss) in enumerate(zip(gains[period:], losses[period:], strict=False), start=period + 1):
        avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
        result[offset] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    return result


def _atr_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    period: int,
    *,
    timestamps: Sequence[Any] | None = None,
    interval_seconds: int | None = None,
) -> list[float | None]:
    result: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) <= period:
        return result
    parsed_timestamps = (
        [_parse_timestamp(value) for value in timestamps]
        if timestamps is not None
        else []
    )
    resolved_interval_seconds = interval_seconds
    if resolved_interval_seconds is None and timestamps is not None:
        resolved_interval_seconds = _infer_interval_seconds_from_timestamps(timestamps)
    true_ranges: list[float] = []
    previous_close: float | None = None
    previous_timestamp: datetime | None = None
    for index, (high, low, close) in enumerate(zip(highs, lows, closes, strict=False)):
        timestamp = parsed_timestamps[index] if index < len(parsed_timestamps) else None
        if high is None or low is None or close is None:
            true_ranges.append(0.0)
        elif previous_close is None:
            true_ranges.append(high - low)
            previous_close = close
            previous_timestamp = timestamp
        else:
            gap_exceeds_interval = False
            if (
                resolved_interval_seconds is not None
                and resolved_interval_seconds > 0
                and resolved_interval_seconds < 86400
                and timestamp is not None
                and previous_timestamp is not None
            ):
                gap_exceeds_interval = (
                    timestamp.astimezone(UTC) - previous_timestamp.astimezone(UTC)
                ).total_seconds() > (resolved_interval_seconds * 2)
            if gap_exceeds_interval:
                true_ranges.append(high - low)
            else:
                true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
            previous_close = close
            previous_timestamp = timestamp
    initial = sum(true_ranges[:period]) / float(period)
    result[period - 1] = initial
    running = initial
    for index in range(period, len(true_ranges)):
        running = ((running * (period - 1)) + true_ranges[index]) / float(period)
        result[index] = running
    return result


def _adx_series(
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    closes: Sequence[float | None],
    di_len: int,
    adx_smoothing: int,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    length = len(closes)
    plus_di: list[float | None] = [None] * length
    minus_di: list[float | None] = [None] * length
    adx: list[float | None] = [None] * length
    if di_len <= 0 or adx_smoothing <= 0 or length <= di_len:
        return plus_di, minus_di, adx

    tr_values: list[float] = [0.0] * length
    plus_dm_values: list[float] = [0.0] * length
    minus_dm_values: list[float] = [0.0] * length
    for index in range(1, length):
        prev_high = highs[index - 1]
        prev_low = lows[index - 1]
        prev_close = closes[index - 1]
        high = highs[index]
        low = lows[index]
        if None in {prev_high, prev_low, prev_close, high, low}:
            continue
        up_move = float(high) - float(prev_high)
        down_move = float(prev_low) - float(low)
        plus_dm_values[index] = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm_values[index] = down_move if down_move > up_move and down_move > 0 else 0.0
        tr_values[index] = max(
            float(high) - float(low),
            abs(float(high) - float(prev_close)),
            abs(float(low) - float(prev_close)),
        )

    tr_smooth = sum(tr_values[1 : di_len + 1])
    plus_dm_smooth = sum(plus_dm_values[1 : di_len + 1])
    minus_dm_smooth = sum(minus_dm_values[1 : di_len + 1])
    dx_values: list[float | None] = [None] * length

    for index in range(di_len, length):
        if index > di_len:
            tr_smooth = tr_smooth - (tr_smooth / float(di_len)) + tr_values[index]
            plus_dm_smooth = plus_dm_smooth - (plus_dm_smooth / float(di_len)) + plus_dm_values[index]
            minus_dm_smooth = minus_dm_smooth - (minus_dm_smooth / float(di_len)) + minus_dm_values[index]
        if tr_smooth <= 0:
            continue
        plus_value = 100.0 * (plus_dm_smooth / tr_smooth)
        minus_value = 100.0 * (minus_dm_smooth / tr_smooth)
        plus_di[index] = plus_value
        minus_di[index] = minus_value
        total = plus_value + minus_value
        if total > 0:
            dx_values[index] = 100.0 * (abs(plus_value - minus_value) / total)

    valid_dx = [value for value in dx_values[di_len:] if value is not None]
    if len(valid_dx) < adx_smoothing:
        return plus_di, minus_di, adx
    first_adx_index = di_len + adx_smoothing - 1
    adx_value = sum(valid_dx[:adx_smoothing]) / float(adx_smoothing)
    adx[first_adx_index] = adx_value
    for index in range(first_adx_index + 1, length):
        dx = dx_values[index]
        if dx is None:
            continue
        adx_value = ((adx_value * (adx_smoothing - 1)) + dx) / float(adx_smoothing)
        adx[index] = adx_value
    return plus_di, minus_di, adx


def _percentile_linear(values: Sequence[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * max(0.0, min(percentile, 100.0)) / 100.0
    lower_index = int(rank)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    lower = ordered[lower_index]
    upper = ordered[upper_index]
    fraction = rank - lower_index
    return lower + ((upper - lower) * fraction)


@dataclass
class WorkflowExecutionContext:
    workflow: StrategyStudioWorkflowDefinition
    inputs: Mapping[str, Any]
    variables: Mapping[str, Any]
    market_data_client: MarketDataServiceClient | None = None
    workflow_resolver: Callable[[str], Awaitable[StrategyStudioWorkflowDefinition]] | None = None
    run_recorder: Callable[[StrategyStudioWorkflowRunState], Awaitable[None]] | None = None
    event_emitter: Callable[[dict[str, Any]], None] | None = None


WorkflowExecutor = Callable[[StrategyStudioWorkflowNode, dict[str, Any], WorkflowExecutionContext], Awaitable[Any]]


class StrategyStudioWorkflowEngine:
    def __init__(
        self,
        *,
        market_data_client: MarketDataServiceClient | None = None,
        workflow_resolver: Callable[[str], Awaitable[StrategyStudioWorkflowDefinition]] | None = None,
        run_recorder: Callable[[StrategyStudioWorkflowRunState], Awaitable[None]] | None = None,
        event_emitter: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._market_data_client = market_data_client
        self._workflow_resolver = workflow_resolver
        self._run_recorder = run_recorder
        self._event_emitter = event_emitter
        self._node_cache: dict[str, dict[str, Any]] = {}
        self._definitions: dict[str, StrategyStudioNodeDefinition] = {
            "input.market_bars": StrategyStudioNodeDefinition(
                nodeType="input.market_bars",
                title="Market Bars",
                category="input",
                description="读取内联 bars 或通过 market_data_service 拉取历史 K 线。",
                inputKeys=[],
                configSchema={"required": ["symbol", "timeframe"]},
                uiSchema={"fields": [
                    {"name": "symbol", "component": "text"},
                    {"name": "timeframe", "component": "select", "options": ["1m", "5m", "1h", "1d"]},
                    {"name": "lookbackBars", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "source.market_bars": StrategyStudioNodeDefinition(
                nodeType="source.market_bars",
                title="Market Bars",
                category="source",
                description="读取内联 bars 或通过 market_data_service / Parquet 拉取历史 K 线。",
                inputKeys=[],
                configSchema={"required": ["symbol", "timeframe"]},
                uiSchema={"fields": [
                    {"name": "symbol", "component": "text"},
                    {"name": "timeframe", "component": "select", "options": ["1m", "5m", "1h", "1d"]},
                    {"name": "lookbackBars", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "source.market_quote": StrategyStudioNodeDefinition(
                nodeType="source.market_quote",
                title="Market Quote",
                category="source",
                description="读取行情快照并输出 market_snapshot。",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "source.option_chain": StrategyStudioNodeDefinition(
                nodeType="source.option_chain",
                title="Option Chain",
                category="source",
                description="读取期权链快照并输出 market_snapshot。",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "source.realtime_subscription": StrategyStudioNodeDefinition(
                nodeType="source.realtime_subscription",
                title="Realtime Subscription",
                category="source",
                description="输出 research/paper 模式下的实时快照结果。",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "content.news_fetch": StrategyStudioNodeDefinition(
                nodeType="content.news_fetch",
                title="News Fetch",
                category="content",
                description="读取新闻并输出 content_bundle。",
                inputKeys=[],
                configSchema={"required": []},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "analysis.news_sentiment": StrategyStudioNodeDefinition(
                nodeType="analysis.news_sentiment",
                title="News Sentiment",
                category="analysis",
                description="对新闻 bundle 做情绪分析，输出 analysis_result。",
                inputKeys=["content"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "analysis.market_regime": StrategyStudioNodeDefinition(
                nodeType="analysis.market_regime",
                title="Market Regime",
                category="analysis",
                description="结合 bars 和新闻上下文判断市场状态。",
                inputKeys=["bars", "content"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "selector.symbol_ranker": StrategyStudioNodeDefinition(
                nodeType="selector.symbol_ranker",
                title="Symbol Ranker",
                category="selector",
                description="根据 feature_set 和 analysis_result 输出 selection_result。",
                inputKeys=["features", "analysis"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "feature.indicator_pack": StrategyStudioNodeDefinition(
                nodeType="feature.indicator_pack",
                title="Indicator Pack",
                category="feature",
                description="计算 HMA / RSI / ATR / ADX 等技术特征，输出 feature_set。",
                inputKeys=["bars"],
                configSchema={"required": []},
                uiSchema={"fields": [
                    {"name": "hmaLen", "component": "number"},
                    {"name": "rsiLen", "component": "number"},
                    {"name": "adxLen", "component": "number"},
                    {"name": "adxSmooth", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "decision.signal_rule_engine": StrategyStudioNodeDefinition(
                nodeType="decision.signal_rule_engine",
                title="Signal Rule Engine",
                category="decision",
                description="根据 feature_set 输出基础 decision_result。",
                inputKeys=["features"],
                configSchema={"required": []},
                uiSchema={"fields": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "decision.coded_signal": StrategyStudioNodeDefinition(
                nodeType="decision.coded_signal",
                title="Coded Signal",
                category="decision",
                description="通过可编辑 Python 代码实现自定义交易信号逻辑。",
                inputKeys=[],
                configSchema={"required": ["sourceCode"]},
                uiSchema={"fields": [
                    {"name": "entryFunction", "component": "text"},
                    {"name": "promptTemplateId", "component": "text"},
                    {"name": "sourceCode", "component": "textarea"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "decision.ee_signal_engine": StrategyStudioNodeDefinition(
                nodeType="decision.ee_signal_engine",
                title="EE Signal Engine",
                category="decision",
                description="结合 feature_set 与 analysis_result 输出增强 decision_result。",
                inputKeys=["features", "analysis"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.signal_guardrails": StrategyStudioNodeDefinition(
                nodeType="risk.signal_guardrails",
                title="Signal Guardrails",
                category="risk",
                description="根据账户与市场快照过滤 decision_result。",
                inputKeys=["decision", "market", "account"],
                optionalInputKeys=["market", "account"],
                configSchema={"required": []},
                uiSchema={"fields": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.trend_guardrails": StrategyStudioNodeDefinition(
                nodeType="risk.trend_guardrails",
                title="Trend Guardrails",
                category="risk",
                description="在开仓前基于多周期趋势、regime、位置和执行质量对 decision_result 做 allow/degrade/block 评估。",
                inputKeys=["decision", "features"],
                optionalInputKeys=["trendFeatures", "market", "execution", "context", "account"],
                configSchema={"required": []},
                uiSchema={"fields": [
                    {"name": "requireMtfAlignment", "component": "boolean"},
                    {"name": "minAdx", "component": "number"},
                    {"name": "maxDistanceToVwapAtr", "component": "number"},
                    {"name": "maxSpreadTicks", "component": "number"},
                    {"name": "maxEstimatedSlippageTicks", "component": "number"},
                    {"name": "allowThreshold", "component": "number"},
                    {"name": "degradeThreshold", "component": "number"},
                    {"name": "degradePositionMultiplier", "component": "number"},
                    {"name": "degradeRequireLimitOrder", "component": "boolean"},
                    {"name": "degradeTtlSeconds", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.volatility_range_gate": StrategyStudioNodeDefinition(
                nodeType="risk.volatility_range_gate",
                title="Volatility Range Gate",
                category="risk",
                description="在开仓前过滤 ATR、近期振幅、K 线实体和方向效率不足的低波动压缩时段。",
                inputKeys=["decision", "bars"],
                configSchema={"required": []},
                uiSchema={"fields": [
                    {"name": "atrLen", "component": "number"},
                    {"name": "minAtrPoints", "component": "number"},
                    {"name": "rangeLookback", "component": "number"},
                    {"name": "minRangePoints", "component": "number"},
                    {"name": "minRangeAtr", "component": "number"},
                    {"name": "minBodyAtrRatio", "component": "number"},
                    {"name": "minDirectionalEfficiency", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "execution.trade_signal_batch": StrategyStudioNodeDefinition(
                nodeType="execution.trade_signal_batch",
                title="Trade Signal Batch",
                category="execution",
                description="将 decision_result 标准化为 trade_signal_batch。",
                inputKeys=["decision"],
                configSchema={"required": []},
                outputSchema={
                    "type": "object",
                    "required": ["type", "data"],
                    "properties": {
                        "latestSignal": {"type": ["object", "null"]},
                        "runtimeSignals": {"type": "array"},
                    },
                },
            ),
            "source.account_positions": StrategyStudioNodeDefinition(
                nodeType="source.account_positions",
                title="Account Positions",
                category="source",
                description="读取账户/仓位快照并输出 market_snapshot。",
                inputKeys=[],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "strategy.trend_tracker": StrategyStudioNodeDefinition(
                nodeType="strategy.trend_tracker",
                title="TrendTracker Strategy",
                category="strategy",
                description="执行 TrendTracker Pine Script 对应的趋势跟踪策略逻辑。`signals` 保留历史触发，`runtimeSignals`/`latestSignal` 只表示当前运行可发出的信号。",
                inputKeys=["bars"],
                configSchema={"required": ["hmaLen", "rsiLen", "autoLen"]},
                uiSchema={"fields": [
                    {"name": "hmaLen", "component": "number"},
                    {"name": "rsiLen", "component": "number"},
                    {"name": "autoLen", "component": "number"},
                    {"name": "useAdxFilter", "component": "boolean"},
                ]},
                outputSchema={"type": "object", "required": ["signals", "runtimeSignals", "latestSignal", "summary"]},
            ),
            "signal.trade_plan": StrategyStudioNodeDefinition(
                nodeType="signal.trade_plan",
                title="Trade Plan",
                category="output",
                description="将策略运行结果整理为标准化交易计划。",
                inputKeys=["strategy"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["status", "latestSignal", "summary"]},
            ),
            "workflow.subflow": StrategyStudioNodeDefinition(
                nodeType="workflow.subflow",
                title="Workflow Subflow",
                category="workflow",
                description="执行一个已存在的子工作流，并将其输出映射回当前 DAG。",
                inputKeys=[],
                configSchema={"required": ["workflowId"]},
                outputSchema={"type": "object", "required": ["subflowRunId", "result"]},
            ),
        }
        self._executors: dict[str, WorkflowExecutor] = {
            "input.market_bars": self._execute_input_market_bars,
            "source.market_bars": self._execute_source_market_bars,
            "source.market_quote": self._execute_market_quote,
            "source.option_chain": self._execute_option_chain,
            "source.realtime_subscription": self._execute_realtime_subscription,
            "content.news_fetch": self._execute_news_fetch,
            "analysis.news_sentiment": self._execute_news_sentiment,
            "analysis.market_regime": self._execute_market_regime,
            "selector.symbol_ranker": self._execute_symbol_ranker,
            "feature.indicator_pack": self._execute_indicator_pack,
            "decision.signal_rule_engine": self._execute_signal_rule_engine,
            "decision.coded_signal": self._execute_coded_signal,
            "decision.ee_signal_engine": self._execute_ee_signal_engine,
            "risk.signal_guardrails": self._execute_signal_guardrails,
            "risk.trend_guardrails": self._execute_trend_guardrails,
            "risk.volatility_range_gate": self._execute_volatility_range_gate,
            "execution.trade_signal_batch": self._execute_trade_signal_batch,
            "source.account_positions": self._execute_account_positions,
            "strategy.trend_tracker": self._execute_trend_tracker,
            "signal.trade_plan": self._execute_trade_plan,
            "workflow.subflow": self._execute_subflow,
        }
        self._framework_nodes: dict[str, FunctionNode] = {}
        self._register_framework_nodes()
        self._local_bar_provider: HistoricalDataProvider | None = None

    def list_node_definitions(self) -> list[StrategyStudioNodeDefinition]:
        return [self._decorate_node_definition(self._definitions[item]) for item in sorted(self._definitions.keys())]

    def get_node_definition(self, node_type: str) -> StrategyStudioNodeDefinition:
        return self._decorate_node_definition(self._definitions[node_type])

    def _decorate_node_definition(self, definition: StrategyStudioNodeDefinition) -> StrategyStudioNodeDefinition:
        return definition.model_copy(
            update={
                "input_contracts": strategy_studio_node_input_contracts(
                    definition.node_type,
                    definition.input_keys,
                    definition.optional_input_keys,
                ),
                "output_contract": strategy_studio_node_output_contract(definition.node_type),
            },
            deep=True,
        )

    def _register_framework_nodes(self) -> None:
        self._framework_nodes["source.market_bars"] = SourceMarketBarsNode(
            lambda node_ctx, inputs: self._run_framework_node("source.market_bars", node_ctx, inputs)
        )
        self._framework_nodes["source.market_quote"] = SourceMarketQuoteNode(
            lambda node_ctx, inputs: self._run_framework_node("source.market_quote", node_ctx, inputs)
        )
        self._framework_nodes["source.option_chain"] = SourceOptionChainNode(
            lambda node_ctx, inputs: self._run_framework_node("source.option_chain", node_ctx, inputs)
        )
        self._framework_nodes["source.realtime_subscription"] = SourceRealtimeSubscriptionNode(
            lambda node_ctx, inputs: self._run_framework_node("source.realtime_subscription", node_ctx, inputs)
        )
        self._framework_nodes["content.news_fetch"] = ContentNewsFetchNode(
            lambda node_ctx, inputs: self._run_framework_node("content.news_fetch", node_ctx, inputs)
        )
        self._framework_nodes["analysis.news_sentiment"] = AnalysisNewsSentimentNode(
            lambda node_ctx, inputs: self._run_framework_node("analysis.news_sentiment", node_ctx, inputs)
        )
        self._framework_nodes["analysis.market_regime"] = AnalysisMarketRegimeNode(
            lambda node_ctx, inputs: self._run_framework_node("analysis.market_regime", node_ctx, inputs)
        )
        self._framework_nodes["selector.symbol_ranker"] = SelectorSymbolRankerNode(
            lambda node_ctx, inputs: self._run_framework_node("selector.symbol_ranker", node_ctx, inputs)
        )
        self._framework_nodes["feature.indicator_pack"] = FeatureIndicatorPackNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.indicator_pack", node_ctx, inputs)
        )
        self._framework_nodes["decision.signal_rule_engine"] = DecisionSignalRuleEngineNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.signal_rule_engine", node_ctx, inputs)
        )
        self._framework_nodes["decision.coded_signal"] = DecisionCodedSignalNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.coded_signal", node_ctx, inputs)
        )
        self._framework_nodes["decision.ee_signal_engine"] = DecisionEESignalEngineNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.ee_signal_engine", node_ctx, inputs)
        )
        self._framework_nodes["risk.signal_guardrails"] = RiskSignalGuardrailsNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.signal_guardrails", node_ctx, inputs)
        )
        self._framework_nodes["risk.trend_guardrails"] = RiskTrendGuardrailsNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.trend_guardrails", node_ctx, inputs)
        )
        self._framework_nodes["risk.volatility_range_gate"] = RiskVolatilityRangeGateNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.volatility_range_gate", node_ctx, inputs)
        )
        self._framework_nodes["execution.trade_signal_batch"] = ExecutionTradeSignalBatchNode(
            lambda node_ctx, inputs: self._run_framework_node("execution.trade_signal_batch", node_ctx, inputs)
        )
        self._framework_nodes["source.account_positions"] = SourceAccountPositionsNode(
            lambda node_ctx, inputs: self._run_framework_node("source.account_positions", node_ctx, inputs)
        )

    async def _run_framework_node(
        self,
        node_type: str,
        node_ctx: RuntimeNodeContext,
        inputs: dict[str, Any],
    ) -> dict[str, Any]:
        workflow_definition = node_ctx.variables.get("__workflow_definition__")
        if isinstance(workflow_definition, StrategyStudioWorkflowDefinition):
            workflow = workflow_definition
        else:
            workflow = StrategyStudioWorkflowDefinition(
                workflowId=node_ctx.workflow_id,
                name=node_ctx.workflow_id,
                executionProfile={"mode": node_ctx.mode},
            )
        workflow_ctx = WorkflowExecutionContext(
            workflow=workflow,
            inputs=node_ctx.runtime_inputs,
            variables=node_ctx.variables,
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter,
        )
        legacy_node = StrategyStudioWorkflowNode(
            nodeId=node_ctx.node_id,
            type=node_type,
            title=node_type,
            config=node_ctx.config,
        )
        return await self._executors[node_type](legacy_node, inputs, workflow_ctx)

    def _build_node_context(
        self,
        *,
        run_id: str,
        node: StrategyStudioWorkflowNode,
        workflow: StrategyStudioWorkflowDefinition,
        resolved_inputs: dict[str, Any],
        workflow_inputs: Mapping[str, Any],
        variables: Mapping[str, Any],
    ) -> RuntimeNodeContext:
        runtime_variables = dict(variables)
        runtime_variables["__workflow_definition__"] = workflow
        return RuntimeNodeContext(
            workflow_id=workflow.workflow_id,
            workflow_version="1",
            run_id=run_id,
            node_id=node.node_id,
            node_type=node.type,
            mode=workflow.execution_profile.mode,
            config=dict(node.config),
            runtime_inputs=dict(workflow_inputs),
            variables=runtime_variables,
        )

    def validate(self, workflow: StrategyStudioWorkflowDefinition) -> list[StrategyStudioWorkflowValidationIssue]:
        issues: list[StrategyStudioWorkflowValidationIssue] = []
        nodes_by_id: dict[str, StrategyStudioWorkflowNode] = {}
        incoming: dict[str, list[str]] = defaultdict(list)
        outgoing: dict[str, list[str]] = defaultdict(list)

        if not workflow.universe_spec.symbols:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="universeSpec.symbols",
                    message="Universe symbols are empty. Configure at least one primary symbol for a stable SPEC V2 package.",
                )
            )
        if not workflow.universe_spec.primary_timeframe:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="universeSpec.primaryTimeframe",
                    message="Primary timeframe is empty. Configure `universeSpec.primaryTimeframe` or `executionProfile.timeframe`.",
                )
            )
        if not workflow.data_subscription_spec.subscriptions:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="dataSubscriptionSpec.subscriptions",
                    message="No explicit data subscriptions are configured. The package will fall back to execution profile derived subscriptions.",
                )
            )
        if not workflow.runtime_specs.risk_spec:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="runtimeSpecs.riskSpec",
                    message="Risk spec is empty. SPEC V2 packages should provide explicit riskSpec configuration.",
                )
            )
        if not workflow.runtime_specs.order_spec:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="runtimeSpecs.orderSpec",
                    message="Order spec is empty. SPEC V2 packages should provide explicit orderSpec configuration.",
                )
            )
        if not workflow.runtime_specs.ee_spec:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="runtimeSpecs.eeSpec",
                    message="Exit Engine spec is empty. SPEC V2 packages should provide explicit eeSpec configuration or explicit legacy asset EE fallback.",
                )
            )

        for index, node in enumerate(workflow.nodes):
            if node.node_id in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}].nodeId",
                        message=f"Duplicate nodeId `{node.node_id}`.",
                    )
                )
                continue
            nodes_by_id[node.node_id] = node
            if node.type not in self._definitions:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}].type",
                        message=f"Unsupported node type `{node.type}`.",
                    )
                )

        for index, edge in enumerate(workflow.edges):
            if edge.from_node_id not in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].fromNodeId",
                        message=f"Unknown source node `{edge.from_node_id}`.",
                    )
                )
                continue
            if edge.to_node_id not in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].toNodeId",
                        message=f"Unknown target node `{edge.to_node_id}`.",
                    )
                )
                continue
            incoming[edge.to_node_id].append(edge.to_input_key)
            outgoing[edge.from_node_id].append(edge.to_node_id)
            source_node = nodes_by_id[edge.from_node_id]
            normalized_from_path = str(edge.from_path or "$").strip() or "$"
            compatible_paths = strategy_studio_node_compatible_from_paths(source_node.type)
            preferred_path = strategy_studio_node_primary_from_path(source_node.type)
            if normalized_from_path not in compatible_paths:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].fromPath",
                        message=(
                            f"Edge from `{edge.from_node_id}` (`{source_node.type}`) uses unsupported fromPath "
                            f"`{edge.from_path}`. Preferred path is `{preferred_path}`; allowed paths: {', '.join(compatible_paths)}."
                        ),
                    )
                )

        if workflow.output_node_id and workflow.output_node_id not in nodes_by_id:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="outputNodeId",
                    message=f"Unknown output node `{workflow.output_node_id}`.",
                )
            )

        order = self._topological_order(workflow)
        if order is None:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="edges",
                    message="Workflow contains a cycle.",
                )
            )

        for index, node in enumerate(workflow.nodes):
            definition = self._definitions.get(node.type)
            if definition is None:
                continue
            optional_inputs = set(definition.optional_input_keys)
            required_inputs = {key for key in definition.input_keys if key not in optional_inputs}
            missing_inputs = sorted(key for key in required_inputs if key not in incoming.get(node.node_id, []))
            for key in missing_inputs:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}]",
                        message=f"Node `{node.node_id}` is missing required input `{key}`.",
                    )
                )
            required_config = definition.config_schema.get("required", [])
            for key in required_config:
                if key not in node.config:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config",
                            message=f"Node `{node.node_id}` is missing required config `{key}`.",
                        )
                    )
            if node.type == "strategy.trend_tracker":
                auto_len = _coerce_int(node.config.get("autoLen"), default=600)
                bars_requirement = max(
                    auto_len + 20,
                    _coerce_int(node.config.get("hmaLen"), default=30) * 3,
                    _coerce_int(node.config.get("adxLen"), default=14) + _coerce_int(node.config.get("adxSmooth"), default=14),
                )
                source_nodes = [
                    edge.from_node_id
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id and edge.to_input_key == "bars"
                ]
                source_lookback = None
                for source_node_id in source_nodes:
                    source_node = nodes_by_id.get(source_node_id)
                    if source_node and source_node.type == "input.market_bars":
                        source_lookback = _coerce_int(source_node.config.get("lookbackBars"), default=720)
                        break
                if bars_requirement > 0 and source_lookback is not None and source_lookback < bars_requirement:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="warning",
                            path=f"nodes[{index}].config.autoLen",
                            message=(
                                f"TrendTracker 建议至少提供 {bars_requirement} 根 bars；运行时会自动补足，"
                                "少量数据优先走 market_data API，大窗口优先读取本地 Parquet。"
                            ),
                        )
                    )
        return issues

    async def debug_node(
        self,
        *,
        node_type: str,
        config: Mapping[str, Any] | None = None,
        resolved_inputs: Mapping[str, Any] | None = None,
        runtime_mode: str = "research",
        workflow_id: str | None = None,
        variables: Mapping[str, Any] | None = None,
    ) -> StrategyStudioWorkflowNodeRun:
        definition = self.get_node_definition(node_type)
        node = StrategyStudioWorkflowNode(
            nodeId="debug-node",
            type=node_type,
            title=definition.title,
            description=definition.description,
            config=dict(config or {}),
        )
        workflow = StrategyStudioWorkflowDefinition(
            workflowId=workflow_id or "debug-workflow",
            name="Debug Workflow",
            executionProfile={"mode": runtime_mode},
            nodes=[node],
            edges=[],
            outputNodeId=node.node_id,
        )
        started_at = datetime.now(UTC)
        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs=dict(resolved_inputs or {}),
            variables=dict(variables or {}),
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter,
        )
        try:
            if node_type in self._framework_nodes:
                output = await self._framework_nodes[node_type].run(
                    self._build_node_context(
                        run_id="debug-run",
                        node=node,
                        workflow=workflow,
                        resolved_inputs=dict(resolved_inputs or {}),
                        workflow_inputs=dict(resolved_inputs or {}),
                        variables=dict(variables or {}),
                    ),
                    dict(resolved_inputs or {}),
                )
            else:
                output = await self._executors[node_type](node, dict(resolved_inputs or {}), context)
            finished_at = datetime.now(UTC)
            return StrategyStudioWorkflowNodeRun(
                nodeId=node.node_id,
                nodeType=node.type,
                status="completed",
                inputs=dict(resolved_inputs or {}),
                output=output,
                metrics={"debugRun": True, "explain": self._build_explain_summary(output)},
                startedAt=started_at.isoformat(),
                finishedAt=finished_at.isoformat(),
                durationMs=(finished_at - started_at).total_seconds() * 1000.0,
            )
        except Exception as exc:
            finished_at = datetime.now(UTC)
            return StrategyStudioWorkflowNodeRun(
                nodeId=node.node_id,
                nodeType=node.type,
                status="failed",
                inputs=dict(resolved_inputs or {}),
                output=None,
                metrics={"debugRun": True},
                error=str(exc),
                startedAt=started_at.isoformat(),
                finishedAt=finished_at.isoformat(),
                durationMs=(finished_at - started_at).total_seconds() * 1000.0,
            )

    async def run(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        inputs: Mapping[str, Any] | None = None,
        variables: Mapping[str, Any] | None = None,
        run_id: str | None = None,
    ) -> StrategyStudioWorkflowRunState:
        run_id = run_id or f"workflow-run-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}-{uuid4().hex[:6]}"
        started_at = datetime.now(UTC).isoformat()
        issues = self.validate(workflow)
        hard_errors = [item for item in issues if item.severity == "error"]
        if hard_errors:
            return StrategyStudioWorkflowRunState(
                runId=run_id,
                workflowId=workflow.workflow_id,
                status="failed",
                startedAt=started_at,
                finishedAt=datetime.now(UTC).isoformat(),
                outputNodeId=workflow.output_node_id,
                output=None,
                nodeRuns=[],
                validationIssues=issues,
                error="Workflow validation failed.",
            )

        runtime_variables = dict(variables or {})
        workflow_stack = runtime_variables.get("__workflow_stack__")
        normalized_stack = list(workflow_stack) if isinstance(workflow_stack, Sequence) and not isinstance(workflow_stack, (str, bytes)) else []
        runtime_variables["__workflow_stack__"] = [*normalized_stack, workflow.workflow_id]
        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs=dict(inputs or {}),
            variables=runtime_variables,
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter,
        )
        outputs: dict[str, Any] = {}
        node_runs: list[StrategyStudioWorkflowNodeRun] = []
        edges_by_target: dict[str, list[Any]] = defaultdict(list)
        for edge in workflow.edges:
            edges_by_target[edge.to_node_id].append(edge)

        order = self._topological_order(workflow) or []
        nodes_by_id = {node.node_id: node for node in workflow.nodes}
        workflow_error: str | None = None
        status = "completed"
        self._emit_event(context, {"runId": run_id, "workflowId": workflow.workflow_id, "kind": "run_started", "status": "running"})
        for node_id in order:
            node = nodes_by_id[node_id]
            if not node.enabled:
                skipped_time = datetime.now(UTC).isoformat()
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_skipped", "status": "skipped", "timestamp": skipped_time},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="skipped",
                        inputs={},
                        output=None,
                        metrics={"streamEvents": 1, "cacheHit": False},
                        startedAt=skipped_time,
                        finishedAt=skipped_time,
                    )
                )
                continue
            executor = self._executors[node.type]
            resolved_inputs: dict[str, Any] = {}
            for edge in edges_by_target.get(node.node_id, []):
                resolved_inputs[edge.to_input_key] = _json_path_get(outputs.get(edge.from_node_id), edge.from_path)
            node_started_at = datetime.now(UTC)
            cache_key = self._build_cache_key(node, resolved_inputs)
            cache_enabled = self._is_cache_enabled(node)
            stream_events = 1
            self._emit_event(
                context,
                {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_started", "status": "running", "timestamp": node_started_at.isoformat()},
            )
            try:
                cached = self._node_cache.get(cache_key) if cache_enabled and cache_key else None
                cache_hit = cached is not None
                if cache_hit:
                    output = cached["output"]
                    stream_events += 1
                    self._emit_event(
                        context,
                        {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_cache_hit", "status": "running", "timestamp": datetime.now(UTC).isoformat()},
                    )
                else:
                    if node.type in self._framework_nodes:
                        output = await self._framework_nodes[node.type].run(
                            self._build_node_context(
                                run_id=run_id,
                                node=node,
                                workflow=workflow,
                                resolved_inputs=resolved_inputs,
                                workflow_inputs=context.inputs,
                                variables=context.variables,
                            ),
                            resolved_inputs,
                        )
                    else:
                        output = await executor(node, resolved_inputs, context)
                    if cache_enabled and cache_key:
                        self._node_cache[cache_key] = {"output": output, "cachedAt": datetime.now(UTC).isoformat()}
                outputs[node.node_id] = output
                finished_at = datetime.now(UTC)
                duration_ms = (finished_at - node_started_at).total_seconds() * 1000.0
                stream_events += 1
                metrics = {
                    "cacheEnabled": cache_enabled,
                    "cacheHit": cache_hit,
                    "streamEvents": stream_events,
                    "inputKeys": sorted(resolved_inputs.keys()),
                    "explain": self._build_explain_summary(output),
                }
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_completed", "status": "completed", "timestamp": finished_at.isoformat(), "metrics": metrics},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="completed",
                        inputs=resolved_inputs,
                        output=output,
                        metrics=metrics,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=finished_at.isoformat(),
                        durationMs=duration_ms,
                    )
                )
            except Exception as exc:
                workflow_error = str(exc)
                status = "failed"
                finished_at = datetime.now(UTC)
                duration_ms = (finished_at - node_started_at).total_seconds() * 1000.0
                stream_events += 1
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_failed", "status": "failed", "timestamp": finished_at.isoformat(), "error": workflow_error},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="failed",
                        inputs=resolved_inputs,
                        output=None,
                        metrics={"cacheEnabled": cache_enabled, "cacheHit": False, "streamEvents": stream_events},
                        error=workflow_error,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=finished_at.isoformat(),
                        durationMs=duration_ms,
                    )
                )
                break

        output_node_id = workflow.output_node_id or (order[-1] if order else None)
        self._emit_event(
            context,
            {
                "runId": run_id,
                "workflowId": workflow.workflow_id,
                "kind": "run_completed" if status == "completed" else "run_failed",
                "status": status,
                "timestamp": datetime.now(UTC).isoformat(),
                "error": workflow_error,
            },
        )
        return StrategyStudioWorkflowRunState(
            runId=run_id,
            workflowId=workflow.workflow_id,
            status=status,
            startedAt=started_at,
            finishedAt=datetime.now(UTC).isoformat(),
            outputNodeId=output_node_id,
            output=outputs.get(output_node_id) if output_node_id else None,
            nodeRuns=node_runs,
            validationIssues=issues,
            error=workflow_error,
        )

    def _emit_event(self, context: WorkflowExecutionContext, event: dict[str, Any]) -> None:
        if context.event_emitter is not None:
            context.event_emitter(event)

    def _is_cache_enabled(self, node: StrategyStudioWorkflowNode) -> bool:
        policy = node.config.get("cachePolicy")
        if isinstance(policy, Mapping):
            return _coerce_bool(policy.get("enabled"), default=False)
        return _coerce_bool(node.config.get("useCache"), default=False)

    def _build_cache_key(self, node: StrategyStudioWorkflowNode, inputs: Mapping[str, Any]) -> str | None:
        if not self._is_cache_enabled(node):
            return None
        payload = {
            "type": node.type,
            "config": node.config,
            "inputs": inputs,
        }
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        return f"{node.type}:{digest}"

    def _build_explain_summary(self, output: Any) -> dict[str, Any]:
        if isinstance(output, Mapping):
            signals = _extract_signal_rows(output)
            runtime_signals = _extract_runtime_signal_rows(output)
            data = output.get("data") if isinstance(output.get("data"), Mapping) else None
            latest_signal = (
                output.get("latestSignal")
                if isinstance(output.get("latestSignal"), Mapping)
                else (
                    output.get("data", {}).get("latestSignal")
                    if isinstance(output.get("data"), Mapping) and isinstance(output.get("data", {}).get("latestSignal"), Mapping)
                    else (signals[-1] if signals else None)
                )
            )
            summary = output.get("summary")
            decision = None
            guardrails: dict[str, Any] = {}
            if isinstance(data, Mapping):
                action = data.get("action")
                reason = data.get("reason")
                if action is not None or reason is not None:
                    decision = {
                        "action": action,
                        "reason": reason,
                        "symbol": data.get("symbol"),
                        "confidence": data.get("confidence"),
                        "entryPrice": data.get("entryPrice") or data.get("price"),
                        "timestamp": data.get("timestamp"),
                    }
                pre_entry_risk = data.get("preEntryRisk")
                guardrails = {
                    "preEntryRisk": dict(pre_entry_risk) if isinstance(pre_entry_risk, Mapping) else None,
                    "quantityMultiplier": data.get("quantityMultiplier"),
                    "effectiveQuantity": data.get("effectiveQuantity"),
                    "marketPrice": data.get("marketPrice"),
                }
            return {
                "shape": "object",
                "keys": sorted(str(key) for key in output.keys()),
                "signals": len(signals),
                "runtimeSignals": len(runtime_signals),
                "latestSignalAction": (
                    latest_signal.get("action")
                    if isinstance(latest_signal, Mapping)
                    else (decision or {}).get("action")
                ),
                "decision": decision,
                "summary": dict(summary) if isinstance(summary, Mapping) else None,
                "meta": dict(output.get("meta")) if isinstance(output.get("meta"), Mapping) else None,
                "stats": dict(output.get("stats")) if isinstance(output.get("stats"), Mapping) else None,
                "trace": dict(output.get("trace")) if isinstance(output.get("trace"), Mapping) else None,
                "guardrails": guardrails,
            }
        if isinstance(output, Sequence) and not isinstance(output, (str, bytes)):
            return {"shape": "array", "rows": len(output)}
        return {"shape": type(output).__name__}

    def _topological_order(self, workflow: StrategyStudioWorkflowDefinition) -> list[str] | None:
        indegree: dict[str, int] = {node.node_id: 0 for node in workflow.nodes}
        outgoing: dict[str, list[str]] = defaultdict(list)
        for edge in workflow.edges:
            if edge.from_node_id not in indegree or edge.to_node_id not in indegree:
                continue
            indegree[edge.to_node_id] += 1
            outgoing[edge.from_node_id].append(edge.to_node_id)
        queue: deque[str] = deque(node_id for node_id, count in indegree.items() if count == 0)
        ordered: list[str] = []
        while queue:
            node_id = queue.popleft()
            ordered.append(node_id)
            for target in outgoing.get(node_id, []):
                indegree[target] -= 1
                if indegree[target] == 0:
                    queue.append(target)
        if len(ordered) != len(indegree):
            return None
        return ordered

    async def _execute_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        runtime_bars = context.inputs.get(node.node_id) or context.inputs.get("bars")
        runtime_payload = runtime_bars if isinstance(runtime_bars, Mapping) else None
        runtime_payload_bars = runtime_payload.get("bars") if runtime_payload is not None else None
        bars = (
            runtime_payload_bars
            if isinstance(runtime_payload_bars, Sequence) and not isinstance(runtime_payload_bars, (str, bytes))
            else runtime_bars
            if isinstance(runtime_bars, Sequence) and not isinstance(runtime_bars, (str, bytes))
            else config.get("bars")
        )
        symbol = _normalize_symbol(
            (runtime_payload or {}).get("symbol")
            or context.variables.get("symbol")
            or context.inputs.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        timeframe = (
            str(
                (runtime_payload or {}).get("timeframe")
                or context.variables.get("timeframe")
                or context.inputs.get("timeframe")
                or config.get("timeframe")
                or context.workflow.execution_profile.timeframe
                or "5m"
            )
            .strip()
        )
        configured_lookback = max(_coerce_int(config.get("lookbackBars"), default=720), 50)
        required_lookback = self._required_lookback_for_node(context.workflow, node.node_id)
        lookback_bars = max(configured_lookback, required_lookback)
        if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
            normalized_bars = [dict(item) for item in bars if isinstance(item, Mapping)]
            if not normalized_bars:
                raise RuntimeError("Inline bars input is empty.")
            if len(normalized_bars) >= lookback_bars:
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": normalized_bars[-lookback_bars:],
                    "source": "inline",
                    "requestedBars": configured_lookback,
                    "effectiveBars": lookback_bars,
                    "minimumRequiredBars": required_lookback,
                }
        prefer_local_threshold = max(_coerce_int(config.get("preferLocalAboveBars"), default=600), 1)
        end = datetime.now(UTC)
        interval_seconds = _interval_seconds(timeframe)
        requested_window_seconds = self._resolve_history_window_seconds(
            workflow=context.workflow,
            node=node,
            symbol=symbol,
            timeframe=timeframe,
            lookback_bars=lookback_bars,
            interval_seconds=interval_seconds,
        )
        start = datetime.fromtimestamp(end.timestamp() - requested_window_seconds, UTC)

        # Small windows go through the market-data API; larger windows read local Parquet first.
        if lookback_bars < prefer_local_threshold:
            api_result = await self._load_bars_from_api(
                symbol=symbol,
                timeframe=timeframe,
                start=start,
                end=end,
            )
            if len(api_result) >= required_lookback:
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": api_result[-lookback_bars:],
                    "source": "market_data_service",
                    "requestedBars": configured_lookback,
                    "effectiveBars": lookback_bars,
                    "minimumRequiredBars": required_lookback,
                }

        local_result = await self._load_bars_from_local_cache(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
        if len(local_result) >= required_lookback:
            return {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": local_result[-lookback_bars:],
                "source": "local_parquet",
                "requestedBars": configured_lookback,
                "effectiveBars": lookback_bars,
                "minimumRequiredBars": required_lookback,
            }

        if context.market_data_client is None:
            raise RuntimeError("Market data client is not configured and local parquet data was insufficient.")
        api_result = await self._load_required_bars_from_api(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            required_lookback=required_lookback,
            interval_seconds=interval_seconds,
            source="ib",
        )
        if len(api_result) < required_lookback:
            raise RuntimeError(
                f"Market bars are insufficient for workflow execution: required {required_lookback}, got {len(api_result)}."
            )
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "bars": api_result[-lookback_bars:],
            "source": "market_data_service",
            "requestedBars": configured_lookback,
            "effectiveBars": lookback_bars,
            "minimumRequiredBars": required_lookback,
        }

    def _build_market_bars_output(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        bars = [dict(item) for item in payload.get("bars", []) if isinstance(item, Mapping)]
        return {
            "type": "market_bars",
            "data": {
                "symbol": payload.get("symbol"),
                "timeframe": payload.get("timeframe"),
                "bars": bars,
            },
            "meta": {
                "source": payload.get("source"),
                "requestedBars": payload.get("requestedBars"),
                "effectiveBars": payload.get("effectiveBars"),
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(bars)},
            "bars": bars,
            "symbol": payload.get("symbol"),
            "timeframe": payload.get("timeframe"),
            "source": payload.get("source"),
        }

    async def _execute_input_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        payload = await self._execute_market_bars(node, inputs, context)
        return self._build_market_bars_output(payload)

    def _resolve_history_window_seconds(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        node: StrategyStudioWorkflowNode,
        symbol: str | None,
        timeframe: str,
        lookback_bars: int,
        interval_seconds: int,
    ) -> int:
        config = dict(node.config)
        explicit_window = _duration_seconds(
            config.get("historyLookback") or config.get("duration")
        )
        if explicit_window:
            return max(
                explicit_window,
                _history_window_seconds_for_bars(lookback_bars, interval_seconds),
            )
        for target in workflow.execution_profile.subscription_targets:
            if target.stream != "bars":
                continue
            if symbol and str(target.symbol).strip().upper() != symbol:
                continue
            target_timeframe = str(target.timeframe or "").strip()
            if target_timeframe and target_timeframe != timeframe:
                continue
            target_window = _duration_seconds(target.history_lookback)
            if target_window:
                return max(
                    target_window,
                    _history_window_seconds_for_bars(lookback_bars, interval_seconds),
                )
        workflow_window = _duration_seconds(workflow.execution_profile.duration)
        if workflow_window:
            return max(
                workflow_window,
                _history_window_seconds_for_bars(lookback_bars, interval_seconds),
            )
        return _history_window_seconds_for_bars(lookback_bars, interval_seconds)

    async def _execute_source_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        payload = await self._execute_market_bars(node, inputs, context)
        return self._build_market_bars_output(payload)

    async def _execute_market_quote(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("quote") or config.get("quote") or {}
        if not isinstance(snapshot, Mapping):
            snapshot = {}
        symbol = _normalize_symbol(
            snapshot.get("symbol")
            or context.variables.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        last_price = _coerce_float(snapshot.get("last") or snapshot.get("price") or snapshot.get("markPrice")) or 0.0
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": symbol,
                "price": last_price,
                "bid": _coerce_float(snapshot.get("bid")) or last_price,
                "ask": _coerce_float(snapshot.get("ask")) or last_price,
                "timestamp": _timestamp_to_iso(snapshot.get("timestamp")) or datetime.now(UTC).isoformat(),
            },
            "meta": {"snapshotType": "quote"},
            "trace": {},
            "artifacts": {},
            "stats": {"fields": 4},
        }

    async def _execute_option_chain(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("optionChain") or config.get("optionChain") or {}
        contracts = snapshot.get("contracts") if isinstance(snapshot, Mapping) else None
        rows = [dict(item) for item in contracts if isinstance(item, Mapping)] if isinstance(contracts, Sequence) and not isinstance(contracts, (str, bytes)) else []
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": _normalize_symbol(
                    (snapshot.get("symbol") if isinstance(snapshot, Mapping) else None)
                    or context.variables.get("symbol")
                    or config.get("symbol")
                    or context.workflow.execution_profile.symbol
                ),
                "contracts": rows,
            },
            "meta": {"snapshotType": "option_chain"},
            "trace": {},
            "artifacts": {},
            "stats": {"contracts": len(rows)},
        }

    async def _execute_realtime_subscription(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("realtime") or config.get("snapshot") or {}
        if not isinstance(snapshot, Mapping):
            snapshot = {}
        symbol = _normalize_symbol(
            snapshot.get("symbol")
            or context.variables.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        price = _coerce_float(snapshot.get("price") or snapshot.get("last") or snapshot.get("markPrice")) or 0.0
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": symbol,
                "price": price,
                "timestamp": _timestamp_to_iso(snapshot.get("timestamp")) or datetime.now(UTC).isoformat(),
                "stream": str(config.get("stream") or "market_realtime"),
            },
            "meta": {"snapshotType": "realtime"},
            "trace": {"runtimeMode": context.workflow.execution_profile.mode},
            "artifacts": {},
            "stats": {"streaming": False},
        }

    async def _execute_news_fetch(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        raw_items = context.inputs.get(node.node_id) or context.inputs.get("news") or config.get("items") or []
        items = [dict(item) for item in raw_items if isinstance(item, Mapping)] if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)) else []
        return {
            "type": "content_bundle",
            "data": {
                "items": items,
                "symbol": _normalize_symbol(context.variables.get("symbol") or config.get("symbol") or context.workflow.execution_profile.symbol),
            },
            "meta": {"contentType": "news"},
            "trace": {},
            "artifacts": {},
            "stats": {"items": len(items)},
        }

    async def _execute_news_sentiment(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        content = inputs.get("content")
        items = []
        if isinstance(content, Mapping):
            raw_items = content.get("data", {}).get("items") if isinstance(content.get("data"), Mapping) else content.get("items")
            if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
                items = [dict(item) for item in raw_items if isinstance(item, Mapping)]
        positive_tokens = {"beat", "bullish", "surge", "growth", "upgrade", "strong"}
        negative_tokens = {"miss", "bearish", "drop", "downgrade", "weak", "selloff"}
        score = 0
        for item in items:
            text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
            score += sum(1 for token in positive_tokens if token in text)
            score -= sum(1 for token in negative_tokens if token in text)
        sentiment = "positive" if score > 0 else ("negative" if score < 0 else "neutral")
        return {
            "type": "analysis_result",
            "data": {"sentiment": sentiment, "score": score, "items": len(items)},
            "meta": {"model": "rules"},
            "trace": {"reasons": [f"news_items={len(items)}", f"score={score}"]},
            "artifacts": {},
            "stats": {"items": len(items)},
        }

    async def _execute_market_regime(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        bars_payload = inputs.get("bars")
        rows = self._extract_bars_rows(bars_payload)
        closes = [_coerce_float(item.get("close")) for item in rows]
        valid_closes = [item for item in closes if item is not None]
        trend = 0.0
        if len(valid_closes) >= 20:
            trend = float(valid_closes[-1]) - float(valid_closes[-20])
        content = inputs.get("content")
        sentiment_score = 0
        if isinstance(content, Mapping):
            data = content.get("data")
            if isinstance(data, Mapping):
                sentiment_score = _coerce_int(data.get("score"), default=0)
        regime = "bullish" if trend > 0 and sentiment_score >= 0 else ("bearish" if trend < 0 and sentiment_score <= 0 else "neutral")
        return {
            "type": "analysis_result",
            "data": {"regime": regime, "trendDelta": trend, "sentimentScore": sentiment_score},
            "meta": {"source": "bars+content"},
            "trace": {"reasons": [f"trend_delta={trend}", f"sentiment_score={sentiment_score}"]},
            "artifacts": {},
            "stats": {"bars": len(rows)},
        }

    async def _execute_indicator_pack(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        bars_payload = inputs.get("bars")
        rows = self._extract_bars_rows(bars_payload)
        if not rows:
            raise RuntimeError("Indicator pack requires market_bars input.")
        closes = [_coerce_float(bar.get("close")) for bar in rows]
        highs = [_coerce_float(bar.get("high")) for bar in rows]
        lows = [_coerce_float(bar.get("low")) for bar in rows]
        timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in rows]
        hma_len = max(_coerce_int(node.config.get("hmaLen"), default=30), 1)
        rsi_len = max(_coerce_int(node.config.get("rsiLen"), default=14), 1)
        adx_len = max(_coerce_int(node.config.get("adxLen"), default=14), 1)
        adx_smooth = max(_coerce_int(node.config.get("adxSmooth"), default=14), 1)
        hma = _hma_series(closes, hma_len)
        rsi = _rsi_series(closes, rsi_len)
        atr = _atr_series(highs, lows, closes, 14, timestamps=timestamps)
        plus_di, minus_di, adx = _adx_series(highs, lows, closes, adx_len, adx_smooth)
        latest_index = len(rows) - 1
        latest = {
            "symbol": rows[-1].get("symbol"),
            "hma": hma[latest_index],
            "rsi": rsi[latest_index],
            "atr": atr[latest_index],
            "plusDi": plus_di[latest_index],
            "minusDi": minus_di[latest_index],
            "adx": adx[latest_index],
            "close": closes[latest_index],
            "open": _coerce_float(rows[latest_index].get("open")),
            "high": highs[latest_index],
            "low": lows[latest_index],
            "volume": _coerce_float(rows[latest_index].get("volume")),
            "timestamp": (
                _timestamp_to_iso(rows[latest_index].get("time"))
                or _timestamp_to_iso(rows[latest_index].get("timestamp"))
                or _timestamp_to_iso(rows[latest_index].get("end"))
            ),
            "timeframe": rows[-1].get("timeframe") or rows[-1].get("interval"),
        }
        return {
            "type": "feature_set",
            "data": {"latest": latest, "rows": len(rows), "symbol": rows[-1].get("symbol")},
            "meta": {"featureNames": sorted(latest.keys())},
            "trace": {},
            "artifacts": {"bars": rows},
            "stats": {"rows": len(rows)},
        }

    async def _execute_symbol_ranker(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        analysis = inputs.get("analysis")
        latest = {}
        if isinstance(features, Mapping):
            data = features.get("data")
            if isinstance(data, Mapping):
                latest = dict(data.get("latest") or {})
        regime_bonus = 0.0
        if isinstance(analysis, Mapping):
            data = analysis.get("data")
            if isinstance(data, Mapping):
                regime_bonus = 1.0 if data.get("regime") == "bullish" else (-1.0 if data.get("regime") == "bearish" else 0.0)
        score = (_coerce_float(latest.get("rsi")) or 50.0) + regime_bonus * 10.0 + (_coerce_float(latest.get("adx")) or 0.0)
        symbol = latest.get("symbol") or node.config.get("symbol") or "UNKNOWN"
        return {
            "type": "selection_result",
            "data": {"candidates": [{"symbol": symbol, "score": score, "reason": "feature+analysis ranker"}]},
            "meta": {},
            "trace": {},
            "artifacts": {},
            "stats": {"candidates": 1},
        }

    async def _execute_signal_rule_engine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        bars = self._extract_bars_rows(features)
        latest = self._extract_feature_latest(features)
        signal_type = str(
            node.config.get("strategyType") or node.config.get("strategy") or ""
        ).strip().lower()
        direction = str(node.config.get("direction") or "long_short").strip().lower()
        close = _coerce_float(latest.get("close"))
        hma = _coerce_float(latest.get("hma"))
        rsi = _coerce_float(latest.get("rsi"))
        adx = _coerce_float(latest.get("adx"))
        atr = _coerce_float(latest.get("atr"))
        latest = {
            **dict(latest),
            "symbol": latest.get("symbol")
            or context.variables.get("symbol")
            or context.workflow.execution_profile.symbol,
        }

        action = "HOLD"
        confidence = 0.4
        reason = "signal_rule_engine"
        trace: dict[str, Any] = {
            "rule": signal_type or "generic_signal_rule_engine",
            "checks": [],
            "reasons": [],
            "inputs": {
                "close": close,
                "hma": hma,
                "rsi": rsi,
                "adx": adx,
                "atr": atr,
                "direction": direction,
            },
        }

        if signal_type == "trendtracker_2_pro":
            decision = self._evaluate_trendtracker_rule(
                node=node,
                bars=bars,
                latest=latest,
                context=context,
            )
            action = decision["action"]
            confidence = decision["confidence"]
            reason = decision["reason"]
            latest = {**latest, **decision["latest"]}
            trace = dict(decision.get("trace") or trace)
        elif signal_type == "mnq_5m_buy_the_dip_mean_reversion":
            atr_threshold = (atr or 0.0) * 0.15
            trigger = (
                close is not None
                and hma is not None
                and rsi is not None
                and rsi <= 35.0
                and close <= (hma - atr_threshold)
            )
            trace["checks"] = [
                {"name": "close_present", "passed": close is not None, "value": close},
                {"name": "hma_present", "passed": hma is not None, "value": hma},
                {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
                {"name": "rsi_oversold", "passed": rsi is not None and rsi <= 35.0, "value": rsi, "threshold": 35.0},
                {
                    "name": "close_below_hma_minus_atr_buffer",
                    "passed": close is not None and hma is not None and close <= (hma - atr_threshold),
                    "value": close,
                    "threshold": hma - atr_threshold if hma is not None else None,
                    "atrThreshold": atr_threshold,
                },
            ]
            if close is not None and hma is not None and rsi is not None:
                if rsi <= 35.0 and close <= (hma - atr_threshold):
                    action = "BUY"
                    confidence = 0.72
                    reason = "buy_the_dip_mean_reversion_setup"
            if not trigger:
                trace["reasons"] = [
                    str(item["name"])
                    for item in trace["checks"]
                    if not bool(item.get("passed"))
                ]
        elif signal_type == "combined_rsi_pivot_reversal":
            decision = self._evaluate_combined_rsi_pivot_reversal_rule(
                node=node,
                bars=bars,
                latest=latest,
            )
            action = decision["action"]
            confidence = decision["confidence"]
            reason = decision["reason"]
            latest = {**latest, **decision["latest"]}
            trace = dict(decision.get("trace") or trace)
        elif signal_type == "stock_swing_trend_breakout_research":
            trigger = (
                close is not None
                and hma is not None
                and rsi is not None
                and close > hma
                and rsi >= 55.0
                and (adx is None or adx >= 18.0)
            )
            trace["checks"] = [
                {"name": "close_present", "passed": close is not None, "value": close},
                {"name": "hma_present", "passed": hma is not None, "value": hma},
                {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
                {"name": "close_above_hma", "passed": close is not None and hma is not None and close > hma, "value": close, "threshold": hma},
                {"name": "rsi_breakout", "passed": rsi is not None and rsi >= 55.0, "value": rsi, "threshold": 55.0},
                {"name": "adx_strength", "passed": adx is None or adx >= 18.0, "value": adx, "threshold": 18.0},
            ]
            if close is not None and hma is not None and rsi is not None:
                if close > hma and rsi >= 55.0 and (adx is None or adx >= 18.0):
                    action = "BUY"
                    confidence = 0.69
                    reason = "stock_swing_breakout_setup"
            if not trigger:
                trace["reasons"] = [
                    str(item["name"])
                    for item in trace["checks"]
                    if not bool(item.get("passed"))
                ]
        else:
            trace["checks"] = [
                {"name": "close_present", "passed": close is not None, "value": close},
                {"name": "hma_present", "passed": hma is not None, "value": hma},
                {"name": "rsi_present", "passed": rsi is not None, "value": rsi},
                {"name": "long_condition", "passed": close is not None and hma is not None and rsi is not None and close >= hma and rsi >= 50.0, "close": close, "hma": hma, "rsi": rsi},
                {"name": "short_condition", "passed": close is not None and hma is not None and rsi is not None and close < hma and rsi < 50.0, "close": close, "hma": hma, "rsi": rsi},
            ]
            if close is not None and hma is not None and rsi is not None:
                if close >= hma and rsi >= 50.0:
                    action = "BUY"
                    confidence = 0.72
                elif close < hma and rsi < 50.0:
                    action = "SELL"
                    confidence = 0.68
            if action == "HOLD":
                trace["reasons"] = [
                    str(item["name"])
                    for item in trace["checks"]
                    if not bool(item.get("passed"))
                ]

        if direction == "long_only" and action == "SELL":
            action = "HOLD"
            reason = "direction_filter_blocked_short"
            confidence = 0.25
            trace.setdefault("reasons", []).append("direction_filter_blocked_short")
            trace["directionFilter"] = {"direction": direction, "blockedAction": "SELL"}
        elif direction == "short_only" and action == "BUY":
            action = "HOLD"
            reason = "direction_filter_blocked_long"
            confidence = 0.25
            trace.setdefault("reasons", []).append("direction_filter_blocked_long")
            trace["directionFilter"] = {"direction": direction, "blockedAction": "BUY"}
        return self._decision_result(
            action=action,
            confidence=confidence,
            latest=latest,
            reason=reason,
            trace=trace,
        )

    def _evaluate_combined_rsi_pivot_reversal_rule(
        self,
        *,
        node: StrategyStudioWorkflowNode,
        bars: Sequence[Mapping[str, Any]],
        latest: Mapping[str, Any],
    ) -> dict[str, Any]:
        if len(bars) < 8:
            return {
                "action": "HOLD",
                "confidence": 0.25,
                "reason": "rsi_pivot_reversal_insufficient_bars",
                "latest": dict(latest),
                "trace": {
                    "rule": "combined_rsi_pivot_reversal",
                    "reasons": ["insufficient_bars"],
                    "bars": len(bars),
                    "requiredBars": 8,
                },
            }

        closes = [_coerce_float(bar.get("close")) for bar in bars]
        highs = [_coerce_float(bar.get("high")) for bar in bars]
        lows = [_coerce_float(bar.get("low")) for bar in bars]
        timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]
        rsi_values = _rsi_series(closes, max(_coerce_int(node.config.get("rsiLen"), default=14), 1))
        left_bars = 3
        right_bars = 3
        pivot_index = len(bars) - 1 - right_bars
        latest_index = len(bars) - 1
        if pivot_index < left_bars or pivot_index <= 0:
            return {
                "action": "HOLD",
                "confidence": 0.25,
                "reason": "rsi_pivot_reversal_waiting_for_confirmation",
                "latest": dict(latest),
                "trace": {
                    "rule": "combined_rsi_pivot_reversal",
                    "reasons": ["waiting_for_confirmation"],
                    "bars": len(bars),
                    "pivotIndex": pivot_index,
                    "leftBars": left_bars,
                    "rightBars": right_bars,
                },
            }

        pivot_high = highs[pivot_index]
        pivot_low = lows[pivot_index]
        pivot_rsi = rsi_values[pivot_index]
        latest_close = closes[latest_index]
        previous_close = closes[latest_index - 1] if latest_index > 0 else None
        if None in {pivot_high, pivot_low, pivot_rsi, latest_close}:
            return {
                "action": "HOLD",
                "confidence": 0.25,
                "reason": "rsi_pivot_reversal_missing_values",
                "latest": dict(latest),
                "trace": {
                    "rule": "combined_rsi_pivot_reversal",
                    "reasons": ["missing_values"],
                    "pivotHigh": pivot_high,
                    "pivotLow": pivot_low,
                    "pivotRsi": pivot_rsi,
                    "latestClose": latest_close,
                },
            }

        low_window = [lows[i] for i in range(pivot_index - left_bars, pivot_index + right_bars + 1)]
        high_window = [highs[i] for i in range(pivot_index - left_bars, pivot_index + right_bars + 1)]
        has_confirmed_pivot_low = all(value is not None and pivot_low <= value for value in low_window)
        has_confirmed_pivot_high = all(value is not None and pivot_high >= value for value in high_window)

        long_trigger = (
            has_confirmed_pivot_low
            and float(pivot_rsi) <= 30.0
            and float(latest_close) > float(pivot_high)
            and (previous_close is None or float(previous_close) <= float(pivot_high))
        )
        short_trigger = (
            has_confirmed_pivot_high
            and float(pivot_rsi) >= 70.0
            and float(latest_close) < float(pivot_low)
            and (previous_close is None or float(previous_close) >= float(pivot_low))
        )

        merged_latest = dict(latest)
        merged_latest["close"] = latest_close
        merged_latest["timestamp"] = (
            _timestamp_to_iso(bars[latest_index].get("time"))
            or _timestamp_to_iso(bars[latest_index].get("timestamp"))
            or merged_latest.get("timestamp")
        )
        if long_trigger:
            return {
                "action": "BUY",
                "confidence": 0.82,
                "reason": "rsi_pivot_reversal_long_confirmed",
                "latest": merged_latest,
                "trace": {
                    "rule": "combined_rsi_pivot_reversal",
                    "reasons": [],
                    "checks": [
                        {"name": "confirmed_pivot_low", "passed": has_confirmed_pivot_low},
                        {"name": "pivot_rsi_oversold", "passed": float(pivot_rsi) <= 30.0, "value": pivot_rsi, "threshold": 30.0},
                        {"name": "breakout_above_pivot_high", "passed": float(latest_close) > float(pivot_high), "value": latest_close, "threshold": pivot_high},
                        {"name": "previous_close_not_already_above_pivot_high", "passed": previous_close is None or float(previous_close) <= float(pivot_high), "value": previous_close, "threshold": pivot_high},
                    ],
                },
            }
        if short_trigger:
            return {
                "action": "SELL",
                "confidence": 0.82,
                "reason": "rsi_pivot_reversal_short_confirmed",
                "latest": merged_latest,
                "trace": {
                    "rule": "combined_rsi_pivot_reversal",
                    "reasons": [],
                    "checks": [
                        {"name": "confirmed_pivot_high", "passed": has_confirmed_pivot_high},
                        {"name": "pivot_rsi_overbought", "passed": float(pivot_rsi) >= 70.0, "value": pivot_rsi, "threshold": 70.0},
                        {"name": "breakdown_below_pivot_low", "passed": float(latest_close) < float(pivot_low), "value": latest_close, "threshold": pivot_low},
                        {"name": "previous_close_not_already_below_pivot_low", "passed": previous_close is None or float(previous_close) >= float(pivot_low), "value": previous_close, "threshold": pivot_low},
                    ],
                },
            }
        long_checks = [
            {"name": "confirmed_pivot_low", "passed": has_confirmed_pivot_low},
            {"name": "pivot_rsi_oversold", "passed": float(pivot_rsi) <= 30.0, "value": pivot_rsi, "threshold": 30.0},
            {"name": "breakout_above_pivot_high", "passed": float(latest_close) > float(pivot_high), "value": latest_close, "threshold": pivot_high},
            {"name": "previous_close_not_already_above_pivot_high", "passed": previous_close is None or float(previous_close) <= float(pivot_high), "value": previous_close, "threshold": pivot_high},
        ]
        short_checks = [
            {"name": "confirmed_pivot_high", "passed": has_confirmed_pivot_high},
            {"name": "pivot_rsi_overbought", "passed": float(pivot_rsi) >= 70.0, "value": pivot_rsi, "threshold": 70.0},
            {"name": "breakdown_below_pivot_low", "passed": float(latest_close) < float(pivot_low), "value": latest_close, "threshold": pivot_low},
            {"name": "previous_close_not_already_below_pivot_low", "passed": previous_close is None or float(previous_close) >= float(pivot_low), "value": previous_close, "threshold": pivot_low},
        ]
        return {
            "action": "HOLD",
            "confidence": 0.3,
            "reason": "rsi_pivot_reversal_no_confirmed_breakout",
            "latest": merged_latest,
            "trace": {
                "rule": "combined_rsi_pivot_reversal",
                "reasons": [
                    "long:" + str(item["name"])
                    for item in long_checks
                    if not bool(item.get("passed"))
                ]
                + [
                    "short:" + str(item["name"])
                    for item in short_checks
                    if not bool(item.get("passed"))
                ],
                "pivot": {
                    "index": pivot_index,
                    "high": pivot_high,
                    "low": pivot_low,
                    "rsi": pivot_rsi,
                    "confirmedLow": has_confirmed_pivot_low,
                    "confirmedHigh": has_confirmed_pivot_high,
                },
                "latest": {
                    "close": latest_close,
                    "previousClose": previous_close,
                },
                "checks": {
                    "long": long_checks,
                    "short": short_checks,
                },
            },
        }

    def _evaluate_trendtracker_rule(
        self,
        *,
        node: StrategyStudioWorkflowNode,
        bars: Sequence[Mapping[str, Any]],
        latest: Mapping[str, Any],
        context: WorkflowExecutionContext | None = None,
    ) -> dict[str, Any]:
        if len(bars) < 80:
            return {
                "action": "HOLD",
                "confidence": 0.25,
                "reason": "trendtracker_insufficient_bars",
                "latest": dict(latest),
                "trace": {
                    "rule": "trendtracker_2_pro",
                    "reasons": ["insufficient_bars"],
                    "bars": len(bars),
                    "requiredBars": 80,
                },
            }

        closes = [_coerce_float(bar.get("close")) for bar in bars]
        highs = [_coerce_float(bar.get("high")) for bar in bars]
        lows = [_coerce_float(bar.get("low")) for bar in bars]
        hma_len = max(_coerce_int(node.config.get("hmaLen"), default=55), 1)
        rsi_len = max(_coerce_int(node.config.get("rsiLen"), default=14), 1)
        adx_len = max(_coerce_int(node.config.get("adxLen"), default=14), 1)
        adx_smooth = max(_coerce_int(node.config.get("adxSmooth"), default=14), 1)
        slope_lookback = 4
        slope_filter_cfg = dict(node.config.get("slopeFilter") or {})
        auto_window = max(
            _coerce_int(slope_filter_cfg.get("autoWindowBars"), default=600),
            50,
        )
        slope_percentile = _coerce_float(slope_filter_cfg.get("percentile")) or 75.0
        cap_floor = _coerce_float(slope_filter_cfg.get("capFloor")) or 6.0
        cap_multiplier = _coerce_float(slope_filter_cfg.get("capMultiplier")) or 1.8
        min_stars = max(
            _coerce_int(
                dict(node.config.get("signalPolicy") or {}).get("minStars"),
                default=4,
            ),
            1,
        )
        hma_values = _hma_series(closes, hma_len)
        rsi_values = _rsi_series(closes, rsi_len)
        atr_values = _atr_series(highs, lows, closes, 14, timestamps=timestamps)
        _, _, adx_values = _adx_series(highs, lows, closes, adx_len, adx_smooth)

        accepted_signals: list[tuple[int, str]] = []
        latest_diagnostics: dict[str, Any] = {}
        latest_candidate_side: str | None = None
        last_bar = bars[-1]

        for index in range(len(bars)):
            close = closes[index]
            hma_value = hma_values[index]
            rsi_value = rsi_values[index]
            adx_value = adx_values[index]
            atr_value = atr_values[index]
            if None in {close, hma_value, rsi_value, adx_value}:
                continue
            if index < slope_lookback or hma_values[index - slope_lookback] is None:
                continue

            raw_slope = float(hma_value) - float(hma_values[index - slope_lookback])
            hma_slope_pct = 0.0
            if atr_value not in (None, 0):
                hma_slope_pct = (raw_slope / float(atr_value)) * 100.0

            history: list[float] = []
            history_start = max(0, index - auto_window + 1)
            for offset in range(history_start, index + 1):
                if offset < slope_lookback or hma_values[offset] is None or hma_values[offset - slope_lookback] is None:
                    continue
                atr_hist = atr_values[offset]
                if atr_hist in (None, 0):
                    continue
                hist_slope = float(hma_values[offset]) - float(hma_values[offset - slope_lookback])
                history.append(abs((hist_slope / float(atr_hist)) * 100.0))
            auto_threshold = _percentile_linear(history, slope_percentile) if history else cap_floor
            median_abs_slope = _percentile_linear(history, 50.0) if history else 0.0
            slope_threshold = min(auto_threshold, max(cap_floor, median_abs_slope * cap_multiplier))

            long_stars = 0
            short_stars = 0
            if hma_slope_pct > 0:
                long_stars += 1
            if hma_slope_pct < 0:
                short_stars += 1
            if float(close) >= float(hma_value):
                long_stars += 1
            if float(close) <= float(hma_value):
                short_stars += 1
            if hma_slope_pct > slope_threshold:
                long_stars += 1
            if hma_slope_pct < -slope_threshold:
                short_stars += 1
            if float(rsi_value) >= 50.0:
                long_stars += 1
            if float(rsi_value) <= 50.0:
                short_stars += 1
            if float(adx_value) >= 15.0:
                long_stars += 1
                short_stars += 1

            if index == len(bars) - 1:
                latest_diagnostics = {
                    "close": close,
                    "hma": hma_value,
                    "rsi": rsi_value,
                    "adx": adx_value,
                    "atr": atr_value,
                    "hmaSlopePct": hma_slope_pct,
                    "slopeThreshold": slope_threshold,
                    "longStars": long_stars,
                    "shortStars": short_stars,
                    "minStars": min_stars,
                }

            candidate_side: str | None = None
            if long_stars >= min_stars and long_stars >= short_stars + 1:
                candidate_side = "BUY"
            elif short_stars >= min_stars and short_stars >= long_stars + 1:
                candidate_side = "SELL"
            if candidate_side is None:
                continue
            if index == len(bars) - 1:
                latest_candidate_side = candidate_side

            if accepted_signals:
                last_index, last_side = accepted_signals[-1]
                if index == len(bars) - 1:
                    latest_diagnostics["barsSinceLastSignal"] = index - last_index
                    latest_diagnostics["lastSignalSide"] = last_side

            accepted_signals.append((index, candidate_side))

        merged_latest = dict(latest)
        merged_latest["close"] = closes[-1]
        merged_latest["timestamp"] = (
            _timestamp_to_iso(last_bar.get("time"))
            or _timestamp_to_iso(last_bar.get("timestamp"))
            or merged_latest.get("timestamp")
        )
        realtime_decision = self._evaluate_realtime_trendtracker_candidate(
            context=context,
            latest_candidate_side=latest_candidate_side,
            latest_timestamp=merged_latest.get("timestamp"),
            latest_diagnostics=latest_diagnostics,
        )
        if realtime_decision is not None:
            if realtime_decision["allowed"]:
                return {
                    "action": latest_candidate_side,
                    "confidence": 0.79,
                    "reason": f"trendtracker_{str(latest_candidate_side).lower()}_qualified",
                    "latest": merged_latest,
                    "trace": {
                        "rule": "trendtracker_2_pro",
                        "reasons": [],
                        "latest": latest_diagnostics,
                        "acceptedSignals": [
                            {"index": index, "side": accepted_side}
                            for index, accepted_side in accepted_signals[-5:]
                        ],
                        "runtimeSignalState": realtime_decision.get("state"),
                    },
                }
            latest_diagnostics["spacingBlock"] = realtime_decision["reason"]
        if not accepted_signals or accepted_signals[-1][0] != len(bars) - 1:
            reasons: list[str] = []
            if latest_diagnostics:
                if int(latest_diagnostics.get("longStars") or 0) < min_stars and int(latest_diagnostics.get("shortStars") or 0) < min_stars:
                    reasons.append("stars_below_minimum")
                if latest_diagnostics.get("spacingBlock"):
                    reasons.append(str(latest_diagnostics["spacingBlock"]))
                if not reasons:
                    reasons.append("latest_bar_not_accepted")
            else:
                reasons.append("latest_bar_missing_indicators")
            return {
                "action": "HOLD",
                "confidence": 0.32,
                "reason": "trendtracker_spacing_or_threshold_blocked",
                "latest": merged_latest,
                "trace": {
                    "rule": "trendtracker_2_pro",
                    "reasons": reasons,
                    "latest": latest_diagnostics,
                    "acceptedSignals": [
                        {"index": index, "side": side}
                        for index, side in accepted_signals[-5:]
                    ],
                },
            }

        side = accepted_signals[-1][1]
        return {
            "action": side,
            "confidence": 0.79,
            "reason": f"trendtracker_{side.lower()}_qualified",
            "latest": merged_latest,
            "trace": {
                "rule": "trendtracker_2_pro",
                "reasons": [],
                "latest": latest_diagnostics,
                "acceptedSignals": [
                    {"index": index, "side": accepted_side}
                    for index, accepted_side in accepted_signals[-5:]
                ],
            },
        }

    def _evaluate_realtime_trendtracker_candidate(
        self,
        *,
        context: WorkflowExecutionContext | None,
        latest_candidate_side: str | None,
        latest_timestamp: Any,
        latest_diagnostics: dict[str, Any],
    ) -> dict[str, Any] | None:
        if context is None:
            return None
        runtime_mode = str(
            context.variables.get("runtimeMode")
            or context.workflow.execution_profile.mode
            or ""
        ).strip().lower()
        if runtime_mode == "backtest":
            return None
        state_payload = context.variables.get("__runtimeSignalState__")
        if not isinstance(state_payload, Mapping):
            return None
        if latest_candidate_side is None:
            return None

        latest_dt = _parse_timestamp(latest_timestamp)
        latest_day = latest_dt.astimezone(_US_EASTERN).date().isoformat() if latest_dt is not None else ""
        latest_symbol = _normalize_symbol(
            latest_diagnostics.get("symbol")
            or context.variables.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        runtime_signals: list[dict[str, Any]] = []
        raw_signals = state_payload.get("signals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            for raw_signal in raw_signals:
                if not isinstance(raw_signal, Mapping):
                    continue
                side = str(raw_signal.get("side") or raw_signal.get("action") or "").strip().upper()
                timestamp = _parse_timestamp(raw_signal.get("timestamp") or raw_signal.get("ts"))
                symbol = _normalize_symbol(raw_signal.get("symbol"))
                if side not in {"BUY", "SELL"} or timestamp is None:
                    continue
                if latest_symbol and symbol and symbol != latest_symbol:
                    continue
                runtime_signals.append(
                    {
                        "side": side,
                        "timestamp": timestamp,
                        "symbol": symbol,
                    }
                )
        runtime_signals.sort(key=lambda item: item["timestamp"])
        signals_today = [
            item
            for item in runtime_signals
            if latest_day and item["timestamp"].astimezone(_US_EASTERN).date().isoformat() == latest_day
        ]
        runtime_state: dict[str, Any] = {"signalsToday": len(signals_today)}
        if runtime_signals:
            last_signal = runtime_signals[-1]
            runtime_state["lastSignalSide"] = last_signal["side"]
            runtime_state["lastSignalTimestamp"] = last_signal["timestamp"].isoformat()
            latest_diagnostics["lastSignalSide"] = last_signal["side"]
        return {"allowed": True, "reason": "runtime_signal_state_allowed", "state": runtime_state}

    @staticmethod
    def _bars_since_timestamp(
        bars: Sequence[Mapping[str, Any]],
        timestamp: datetime,
    ) -> int | None:
        target = timestamp.astimezone(UTC)
        for index in range(len(bars) - 1, -1, -1):
            bar_time = _parse_timestamp(bars[index].get("time") or bars[index].get("timestamp"))
            if bar_time is None:
                continue
            if bar_time.astimezone(UTC) <= target:
                return len(bars) - 1 - index
        return None

    async def _execute_coded_signal(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        source_code = str(
            node.config.get("sourceCode")
            or node.config.get("code")
            or ""
        ).strip()
        if not source_code:
            raise RuntimeError("Coded Signal 节点缺少 sourceCode 配置。")
        entry_function = str(node.config.get("entryFunction") or "generate_signal").strip() or "generate_signal"
        latest = self._extract_feature_latest(inputs.get("features"))
        helpers = {
            "decision_result": self._decision_result,
            "coerce_float": _coerce_float,
            "is_us_equity_option_session": _is_us_equity_option_session,
            "latest": latest,
        }
        safe_globals: dict[str, Any] = {
            "__builtins__": {
                "abs": abs,
                "min": min,
                "max": max,
                "sum": sum,
                "len": len,
                "range": range,
                "enumerate": enumerate,
                "sorted": sorted,
                "round": round,
                "str": str,
                "int": int,
                "float": float,
                "bool": bool,
                "dict": dict,
                "list": list,
                "set": set,
                "tuple": tuple,
                "isinstance": isinstance,
            }
        }
        local_scope: dict[str, Any] = {}
        try:
            exec(source_code, safe_globals, local_scope)
        except Exception as exc:
            raise RuntimeError(f"Coded Signal 代码执行失败: {exc}") from exc
        safe_globals.update(local_scope)
        signal_fn = local_scope.get(entry_function) or safe_globals.get(entry_function)
        if not callable(signal_fn):
            raise RuntimeError(f"Coded Signal 未定义入口函数 `{entry_function}`。")
        try:
            result = signal_fn(inputs, dict(node.config), helpers)
        except Exception as exc:
            raise RuntimeError(f"Coded Signal 运行失败: {exc}") from exc
        if not isinstance(result, Mapping):
            raise RuntimeError("Coded Signal 必须返回 dict。")
        if isinstance(result.get("data"), Mapping) and isinstance(result.get("type"), str):
            return dict(result)
        action = str(result.get("action") or "HOLD").upper()
        confidence = _coerce_float(result.get("confidence")) or (0.0 if action == "HOLD" else 0.5)
        reason = str(result.get("reason") or "coded_signal")
        wrapped = self._decision_result(action=action, confidence=confidence, latest=latest, reason=reason)
        if isinstance(wrapped.get("data"), Mapping):
            wrapped["data"] = {
                **dict(wrapped["data"]),
                **{key: value for key, value in result.items() if key not in {"type", "data"}},
            }
        return wrapped

    async def _execute_ee_signal_engine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        analysis = inputs.get("analysis")
        latest = self._extract_feature_latest(features)
        base = await self._execute_signal_rule_engine(node, {"features": features}, _)
        decision = dict(base["data"]) if isinstance(base.get("data"), Mapping) else {}
        if isinstance(analysis, Mapping):
            analysis_data = analysis.get("data")
            if isinstance(analysis_data, Mapping):
                sentiment = str(analysis_data.get("sentiment") or analysis_data.get("regime") or "neutral")
                if sentiment in {"positive", "bullish"} and decision.get("action") == "BUY":
                    decision["confidence"] = min(0.95, (_coerce_float(decision.get("confidence")) or 0.7) + 0.1)
                if sentiment in {"negative", "bearish"} and decision.get("action") == "BUY":
                    decision["action"] = "HOLD"
                    decision["reason"] = "ee_signal_engine vetoed buy due to negative analysis"
        return {
            "type": "decision_result",
            "data": decision or self._decision_result(action="HOLD", confidence=0.3, latest=latest, reason="ee_signal_engine")["data"],
            "meta": {"engine": "ee"},
            "trace": {},
            "artifacts": {},
            "stats": {"signals": 1},
        }

    async def _execute_signal_guardrails(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        market = inputs.get("market")
        account = inputs.get("account")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Signal guardrails requires decision_result input.")
        data = dict(decision_data)
        market_price = None
        market_snapshot = _unwrap_node_output_data(market)
        if isinstance(market_snapshot, Mapping):
            market_price = _coerce_float(market_snapshot.get("price"))
        account_positions = []
        account_snapshot = _unwrap_node_output_data(account)
        if isinstance(account_snapshot, Mapping):
            raw_positions = account_snapshot.get("positions")
            if isinstance(raw_positions, Sequence) and not isinstance(raw_positions, (str, bytes)):
                account_positions = [dict(item) for item in raw_positions if isinstance(item, Mapping)]
        active_positions = [item for item in account_positions if _is_active_account_position(item)]
        if market_price is not None:
            data["marketPrice"] = market_price
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"guardrailsApplied": True},
            "trace": {},
            "artifacts": {},
            "stats": {
                "positions": len(active_positions),
                "rawPositions": len(account_positions),
                "activePositions": len(active_positions),
            },
        }

    async def _execute_trend_guardrails(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Trend guardrails requires decision_result input.")
        signal_data = dict(decision_data)
        input_trace = (
            dict(decision.get("trace"))
            if isinstance(decision, Mapping) and isinstance(decision.get("trace"), Mapping)
            else {}
        )
        result = evaluate_pre_entry_trend_risk(
            decision={
                "type": "decision_result",
                "data": dict(signal_data),
            },
            signal={
                "symbol": signal_data.get("symbol"),
                "side": signal_data.get("action"),
                "intendedQty": signal_data.get("quantity") or signal_data.get("targetQuantity") or 1.0,
                "timestamp": signal_data.get("timestamp"),
            },
            features=inputs.get("features"),
            trend_features=inputs.get("trendFeatures"),
            market=inputs.get("market"),
            execution=inputs.get("execution"),
            context=inputs.get("context") or inputs.get("account"),
            config=node.config,
        )
        data = dict(signal_data)
        data["preEntryRisk"] = result.to_payload()
        if result.decision == "block":
            data["action"] = "HOLD"
            data["reason"] = "trend_guardrails blocked entry"
        elif result.decision == "degrade":
            actions = result.actions
            configured_multiplier = _coerce_float(actions.get("max_position_multiplier"))
            multiplier = configured_multiplier if configured_multiplier is not None else 0.5
            data["quantityMultiplier"] = multiplier
            data["effectiveQuantity"] = result.effective_qty
            if actions.get("require_limit_order"):
                data["executionTarget"] = "limit"
            max_slippage = _coerce_float(actions.get("cancel_if_slippage_gt_ticks"))
            if max_slippage is not None:
                data["maxSlippageTicks"] = max_slippage
            ttl_seconds = _coerce_float(actions.get("ttl_seconds"))
            if ttl_seconds is not None:
                data["ttlSeconds"] = ttl_seconds
            data["reason"] = "trend_guardrails degraded entry"
        else:
            data["reason"] = data.get("reason") or "trend_guardrails allowed entry"
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"guardrailsApplied": True, "preEntryDecision": result.decision},
            "trace": {
                "reasons": result.reasons,
                "guardrailReasons": result.reasons,
                "inputRuleTrace": input_trace,
            },
            "artifacts": {},
            "stats": {
                "score": result.score,
                "allow": 1 if result.decision == "allow" else 0,
                "degrade": 1 if result.decision == "degrade" else 0,
                "block": 1 if result.decision == "block" else 0,
            },
        }

    async def _execute_volatility_range_gate(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Volatility range gate requires decision_result input.")
        data = dict(decision_data)
        action = str(data.get("action") or data.get("side") or "HOLD").upper()
        config = dict(node.config or {})
        if action not in {"BUY", "SELL", "LONG", "SHORT"} or not _coerce_bool(config.get("enabled"), default=True):
            return {
                "type": "decision_result",
                "data": data,
                "meta": {"volatilityRangeGateApplied": False},
                "trace": {},
                "artifacts": {},
                "stats": {"allow": 1, "block": 0},
            }

        raw_bars = inputs.get("bars")
        if isinstance(raw_bars, Mapping):
            raw_data = raw_bars.get("data")
            if isinstance(raw_data, Mapping):
                raw_bars = raw_data.get("bars") or raw_data.get("rows") or raw_data
            else:
                raw_bars = raw_bars.get("bars") or raw_bars.get("rows")
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            raise RuntimeError("Volatility range gate requires bars input.")
        bars = [dict(item) for item in raw_bars if isinstance(item, Mapping)]

        atr_len = max(_coerce_int(config.get("atrLen"), default=14), 1)
        range_lookback = max(_coerce_int(config.get("rangeLookback"), default=12), 2)
        min_atr_points = _coerce_float(config.get("minAtrPoints"))
        min_range_points = _coerce_float(config.get("minRangePoints"))
        min_range_atr = _coerce_float(config.get("minRangeAtr"))
        min_body_atr_ratio = _coerce_float(config.get("minBodyAtrRatio"))
        min_directional_efficiency = _coerce_float(config.get("minDirectionalEfficiency"))

        diagnostics: dict[str, Any] = {
            "atrLen": atr_len,
            "rangeLookback": range_lookback,
            "thresholds": {
                "minAtrPoints": min_atr_points,
                "minRangePoints": min_range_points,
                "minRangeAtr": min_range_atr,
                "minBodyAtrRatio": min_body_atr_ratio,
                "minDirectionalEfficiency": min_directional_efficiency,
            },
        }
        reasons: list[str] = []

        signal_time = _parse_timestamp(data.get("timestamp"))
        index = len(bars) - 1
        if signal_time is not None:
            matched_index = None
            for cursor, bar in enumerate(bars):
                bar_time = _parse_timestamp(bar.get("time") or bar.get("timestamp") or bar.get("end"))
                if bar_time is not None and bar_time <= signal_time:
                    matched_index = cursor
            if matched_index is not None:
                index = matched_index
        if index < 0 or index + 1 < max(atr_len, range_lookback):
            reasons.append("insufficient_bars")
        else:
            highs = [_coerce_float(bar.get("high")) for bar in bars]
            lows = [_coerce_float(bar.get("low")) for bar in bars]
            opens = [_coerce_float(bar.get("open")) for bar in bars]
            closes = [_coerce_float(bar.get("close")) for bar in bars]
            timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]
            atr_values = _atr_series(highs, lows, closes, atr_len, timestamps=timestamps)
            atr = atr_values[index] if index < len(atr_values) else None
            start = max(0, index - range_lookback + 1)
            window = bars[start : index + 1]
            window_highs = [_coerce_float(bar.get("high")) for bar in window]
            window_lows = [_coerce_float(bar.get("low")) for bar in window]
            window_opens = [_coerce_float(bar.get("open")) for bar in window]
            window_closes = [_coerce_float(bar.get("close")) for bar in window]
            valid_highs = [value for value in window_highs if value is not None]
            valid_lows = [value for value in window_lows if value is not None]
            valid_bodies = [
                abs(float(close) - float(open_))
                for open_, close in zip(window_opens, window_closes, strict=False)
                if open_ is not None and close is not None
            ]
            range_points = (max(valid_highs) - min(valid_lows)) if valid_highs and valid_lows else None
            avg_body = (sum(valid_bodies) / len(valid_bodies)) if valid_bodies else None
            first_close = next((value for value in window_closes if value is not None), None)
            last_close = next((value for value in reversed(window_closes) if value is not None), None)
            body_atr_ratio = (avg_body / float(atr)) if avg_body is not None and atr not in (None, 0) else None
            range_atr = (range_points / float(atr)) if range_points is not None and atr not in (None, 0) else None
            directional_efficiency = (
                abs(float(last_close) - float(first_close)) / float(range_points)
                if first_close is not None and last_close is not None and range_points not in (None, 0)
                else None
            )
            diagnostics.update(
                {
                    "barIndex": index,
                    "atr": atr,
                    "rangePoints": range_points,
                    "rangeAtr": range_atr,
                    "avgBody": avg_body,
                    "bodyAtrRatio": body_atr_ratio,
                    "directionalEfficiency": directional_efficiency,
                }
            )
            if atr is None:
                reasons.append("atr_unavailable")
            if min_atr_points is not None and (atr is None or atr < min_atr_points):
                reasons.append("atr_below_min")
            if min_range_points is not None and (range_points is None or range_points < min_range_points):
                reasons.append("range_below_min")
            if min_range_atr is not None and (range_atr is None or range_atr < min_range_atr):
                reasons.append("range_atr_below_min")
            if min_body_atr_ratio is not None and (body_atr_ratio is None or body_atr_ratio < min_body_atr_ratio):
                reasons.append("body_atr_ratio_below_min")
            if (
                min_directional_efficiency is not None
                and (directional_efficiency is None or directional_efficiency < min_directional_efficiency)
            ):
                reasons.append("directional_efficiency_below_min")

        data["volatilityRangeGate"] = {
            "decision": "block" if reasons else "allow",
            "reasons": reasons,
            "diagnostics": diagnostics,
        }
        if reasons:
            upstream_pre_entry = data.get("preEntryRisk")
            data["action"] = "HOLD"
            data["side"] = "HOLD"
            data["reason"] = "volatility_range_gate blocked entry"
            data["preEntryRisk"] = {
                "decision": "block",
                "source": "risk.volatility_range_gate",
                "reason": "low_volatility_compression",
                "reasons": reasons,
                "diagnostics": diagnostics,
                **({"upstream": dict(upstream_pre_entry)} if isinstance(upstream_pre_entry, Mapping) else {}),
            }
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"volatilityRangeGateApplied": True, "preEntryDecision": "block" if reasons else "allow"},
            "trace": {"volatilityRangeGateReasons": reasons, "diagnostics": diagnostics},
            "artifacts": {},
            "stats": {"allow": 0 if reasons else 1, "block": 1 if reasons else 0},
        }

    async def _execute_trade_signal_batch(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        data = _unwrap_node_output_data(decision)
        if not isinstance(decision, Mapping) and not isinstance(data, Mapping):
            raise RuntimeError("Trade signal batch requires decision_result input.")
        if not isinstance(data, Mapping):
            raise RuntimeError("Trade signal batch requires decision_result.data.")
        action = str(data.get("action") or "HOLD").upper()
        timestamp = _timestamp_to_iso(data.get("timestamp")) or datetime.now(UTC).isoformat()
        decision_trace = (
            dict(decision.get("trace"))
            if isinstance(decision, Mapping) and isinstance(decision.get("trace"), Mapping)
            else {}
        )
        decision_meta = (
            dict(decision.get("meta"))
            if isinstance(decision, Mapping) and isinstance(decision.get("meta"), Mapping)
            else {}
        )
        signal = {
            "symbol": data.get("symbol"),
            "action": action,
            "timestamp": timestamp,
            "entryPrice": data.get("entryPrice") or data.get("price"),
            "reason": data.get("reason"),
            "confidence": data.get("confidence"),
        }
        for key in (
            "contract",
            "direction",
            "secType",
            "underlyingSymbol",
            "executionTarget",
            "metadata",
            "limitPrice",
            "effectiveQuantity",
            "quantityMultiplier",
            "maxSlippageTicks",
            "ttlSeconds",
            "preEntryRisk",
        ):
            if key in data:
                signal[key] = data.get(key)
        signals = [] if action == "HOLD" else [signal]
        runtime_signals = list(signals)
        latest_signal = signals[-1] if signals else None
        summary = {
            "symbol": data.get("symbol"),
            "action": action,
            "reason": data.get("reason"),
            "confidence": data.get("confidence"),
            "entryPrice": data.get("entryPrice") or data.get("price"),
            "timestamp": timestamp,
            "signals": len(signals),
        }
        if decision_trace:
            summary["ruleTrace"] = decision_trace
        if decision_meta:
            summary["decisionMeta"] = decision_meta
        if isinstance(data.get("preEntryRisk"), Mapping):
            summary["preEntryRisk"] = dict(data["preEntryRisk"])
        return {
            "type": "trade_signal_batch",
            "data": {"signals": signals, "runtimeSignals": runtime_signals, "latestSignal": latest_signal},
            "meta": {"count": len(signals)},
            "trace": decision_trace,
            "artifacts": {},
            "stats": {"signals": len(signals)},
            "signals": signals,
            "runtimeSignals": runtime_signals,
            "latestSignal": latest_signal,
            "summary": summary,
        }

    async def _execute_account_positions(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        raw_positions = context.inputs.get(node.node_id) or context.inputs.get("positions") or config.get("positions") or []
        positions = [dict(item) for item in raw_positions if isinstance(item, Mapping)] if isinstance(raw_positions, Sequence) and not isinstance(raw_positions, (str, bytes)) else []
        return {
            "type": "market_snapshot",
            "data": {"positions": positions, "accountId": config.get("accountId")},
            "meta": {"snapshotType": "account_positions"},
            "trace": {},
            "artifacts": {},
            "stats": {"positions": len(positions)},
        }

    def _extract_bars_rows(self, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            return [dict(item) for item in payload if isinstance(item, Mapping)]
        if isinstance(payload, Mapping):
            data = payload.get("data")
            if isinstance(data, Mapping):
                bars = data.get("bars")
                if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
                    return [dict(item) for item in bars if isinstance(item, Mapping)]
                rows = data.get("rows")
                if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                    return [dict(item) for item in rows if isinstance(item, Mapping)]
            artifacts = payload.get("artifacts")
            if isinstance(artifacts, Mapping):
                bars = artifacts.get("bars")
                if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
                    return [dict(item) for item in bars if isinstance(item, Mapping)]
            rows = payload.get("bars")
            if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                return [dict(item) for item in rows if isinstance(item, Mapping)]
        return []

    def _extract_feature_latest(self, payload: Any) -> dict[str, Any]:
        if isinstance(payload, Mapping):
            latest = payload.get("latest")
            if isinstance(latest, Mapping):
                merged = dict(latest)
                symbol = payload.get("symbol")
                if symbol is not None and merged.get("symbol") is None:
                    merged["symbol"] = symbol
                return merged
            data = payload.get("data")
            if isinstance(data, Mapping):
                latest = data.get("latest")
                if isinstance(latest, Mapping):
                    merged = dict(latest)
                    symbol = data.get("symbol")
                    if symbol is None:
                        symbol = payload.get("symbol")
                    if symbol is not None and merged.get("symbol") is None:
                        merged["symbol"] = symbol
                    return merged
        return {}

    def _decision_result(
        self,
        *,
        action: str,
        confidence: float,
        latest: Mapping[str, Any],
        reason: str,
        timestamp: Any | None = None,
        trace: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_timestamp = (
            _timestamp_to_iso(timestamp)
            or _timestamp_to_iso(latest.get("timestamp"))
            or _timestamp_to_iso(latest.get("time"))
            or _timestamp_to_iso(latest.get("end"))
            or datetime.now(UTC).isoformat()
        )
        return {
            "type": "decision_result",
            "data": {
                "symbol": latest.get("symbol"),
                "action": action,
                "confidence": confidence,
                "price": latest.get("close"),
                "entryPrice": latest.get("close"),
                "timestamp": resolved_timestamp,
                "reason": reason,
            },
            "meta": {"engine": "rules"},
            "trace": dict(trace or {}),
            "artifacts": {},
            "stats": {"signals": 0 if action == "HOLD" else 1},
        }

    async def _load_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
        source: str | None = "cache",
    ) -> list[dict[str, Any]]:
        if self._market_data_client is None:
            return []
        response = await self._market_data_client.fetch_historical(
            symbol=symbol or "",
            timeframe=timeframe,
            start=start,
            end=end,
            source=source,
            schedule_backfill=False,
        )
        return _bars_to_dicts(response.items)

    async def _load_required_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
        required_lookback: int,
        interval_seconds: int,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        window_seconds = max(
            int((end - start).total_seconds()),
            _history_window_seconds_for_bars(required_lookback, interval_seconds),
        )
        merged = await self._load_bars_from_api(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            source=source,
        )
        if len(merged) >= required_lookback:
            return merged

        cursor_end = end
        interval_delta = timedelta(seconds=max(interval_seconds, 1))
        max_pages = max(12, min(48, int(required_lookback / 20) + 8))
        empty_pages = 0
        for _ in range(max_pages):
            timestamps = [_bar_timestamp(item) for item in merged]
            earliest = min((item for item in timestamps if item is not None), default=None)
            if earliest is not None:
                cursor_end = earliest - interval_delta
            else:
                cursor_end = cursor_end - timedelta(seconds=window_seconds)
            cursor_start = cursor_end - timedelta(seconds=window_seconds)
            if cursor_start >= cursor_end:
                break
            previous = await self._load_bars_from_api(
                symbol=symbol,
                timeframe=timeframe,
                start=cursor_start,
                end=cursor_end,
                source=source,
            )
            if previous:
                before_count = len(merged)
                merged = _merge_bars_by_timestamp(previous, merged)
                if len(merged) >= required_lookback:
                    return merged
                if len(merged) == before_count:
                    empty_pages += 1
                else:
                    empty_pages = 0
            else:
                empty_pages += 1
                cursor_end = cursor_start
            if empty_pages >= 10:
                break
        return merged

    async def _load_bars_from_local_cache(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        if not symbol:
            return []
        provider = self._get_local_bar_provider()
        if provider is None:
            return []
        try:
            rows = await provider.fetch_bars(symbol, timeframe, start=start, end=end)
        except (DataUnavailableError, ImportError):
            return []
        normalized: list[dict[str, Any]] = []
        for row in rows:
            timestamp = row.get("timestamp")
            normalized.append(
                {
                    "symbol": row.get("symbol", symbol),
                    "timestamp": timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
                    "time": timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
                    "open": row.get("open"),
                    "high": row.get("high"),
                    "low": row.get("low"),
                    "close": row.get("close"),
                    "volume": row.get("volume"),
                }
            )
        return normalized

    def _get_local_bar_provider(self) -> HistoricalDataProvider | None:
        if self._local_bar_provider is not None:
            return self._local_bar_provider
        base_path = os.environ.get("MARKET_DATA_PERSISTENCE_BASE_PATH", "data/market-data").strip() or "data/market-data"
        bars_subdir = os.environ.get("MARKET_DATA_PERSISTENCE_BARS_SUBDIR", "").strip()
        if bars_subdir:
            base_path = os.path.join(base_path, bars_subdir)
        try:
            self._local_bar_provider = HistoricalDataProvider(base_path=base_path)
        except ImportError:
            self._local_bar_provider = None
        return self._local_bar_provider

    def _required_lookback_for_node(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        node_id: str,
    ) -> int:
        outgoing_by_source: dict[str, list[str]] = defaultdict(list)
        for edge in workflow.edges:
            outgoing_by_source[edge.from_node_id].append(edge.to_node_id)
        nodes_by_id = {node.node_id: node for node in workflow.nodes}

        def _required_for_target(target_id: str, visited: set[str]) -> int:
            if target_id in visited:
                return 0
            visited = {*visited, target_id}
            target = nodes_by_id.get(target_id)
            if target is None:
                return 0
            required = 0
            if target.type == "feature.indicator_pack":
                config = dict(target.config)
                hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
                rsi_len = max(_coerce_int(config.get("rsiLen"), default=14), 1)
                adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
                adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
                ema_periods = [
                    _coerce_int(item, default=0)
                    for item in config.get("emaPeriods", [])
                    if item is not None
                ]
                required = max(
                    required,
                    hma_len * 3,
                    rsi_len + 20,
                    adx_len + adx_smooth + 20,
                    max(ema_periods, default=0),
                )
            if target.type == "decision.signal_rule_engine":
                config = dict(target.config)
                signal_type = str(
                    config.get("strategyType") or config.get("strategy") or ""
                ).strip().lower()
                if signal_type == "trendtracker_2_pro":
                    required = max(required, 80)
            if target.type == "strategy.trend_tracker":
                config = dict(target.config)
                auto_len = max(_coerce_int(config.get("autoLen"), default=600), 10)
                hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
                slope_lookback = max(_coerce_int(config.get("slopeLookback"), default=4), 1)
                adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
                adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
                atr_len_trade = max(_coerce_int(config.get("atrLenTrade"), default=14), 1)
                required = max(
                    required,
                    auto_len + 20,
                    hma_len + slope_lookback + 20,
                    adx_len + adx_smooth + 20,
                    atr_len_trade + 20,
                )
            for child_id in outgoing_by_source.get(target_id, []):
                required = max(required, _required_for_target(child_id, visited))
            return required

        required = 0
        for target_id in outgoing_by_source.get(node_id, []):
            required = max(required, _required_for_target(target_id, {node_id}))
        return required

    async def _execute_trend_tracker(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        raw_bars = inputs.get("bars")
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            raise RuntimeError("TrendTracker node requires `bars` input.")
        bars = [dict(item) for item in raw_bars if isinstance(item, Mapping)]
        if not bars:
            raise RuntimeError("TrendTracker received empty bars input.")
        config = dict(node.config)
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        highs = [_coerce_float(bar.get("high")) for bar in bars]
        lows = [_coerce_float(bar.get("low")) for bar in bars]
        volumes = [_coerce_float(bar.get("volume")) or 0.0 for bar in bars]
        timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]

        hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
        rsi_len = max(_coerce_int(config.get("rsiLen"), default=14), 1)
        rsi_mid = _coerce_float(config.get("rsiMid")) or 50.0
        min_bars_confirm = max(_coerce_int(config.get("minBarsConfirm"), default=1), 1)
        use_adx_filter = _coerce_bool(config.get("useAdxFilter"), default=True)
        adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
        adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
        adx_thresh = _coerce_float(config.get("adxThresh")) or 15.0
        use_atr_norm_slope = _coerce_bool(config.get("useAtrNormSlope"), default=True)
        slope_lookback = max(_coerce_int(config.get("slopeLookback"), default=4), 1)
        atr_len_slope = max(_coerce_int(config.get("atrLenSlope"), default=14), 1)
        auto_slope_thresh = _coerce_bool(config.get("autoSlopeThresh"), default=True)
        auto_len = max(_coerce_int(config.get("autoLen"), default=600), 10)
        auto_pct = _coerce_float(config.get("autoPct")) or 75.0
        cap_mult = _coerce_float(config.get("capMult")) or 1.8
        cap_floor = _coerce_float(config.get("capFloor")) or 6.0
        strong_slope_pct = _coerce_float(config.get("strongSlopePct")) or 10.0
        trend_hyst_pct = _coerce_float(config.get("trendHystPct")) or 2.0
        atr_len_trade = max(_coerce_int(config.get("atrLenTrade"), default=14), 1)
        tp1_mult = _coerce_float(config.get("tp1Mult")) or 0.8
        tp2_mult = _coerce_float(config.get("tp2Mult")) or 1.6
        tp3_mult = _coerce_float(config.get("tp3Mult")) or 2.4
        sl_mult = _coerce_float(config.get("slMult")) or 0.6

        minimum_bars = max(auto_len + 5, hma_len + slope_lookback + 5, adx_len + adx_smooth + 5, atr_len_trade + 5)
        if len(bars) < minimum_bars:
            raise RuntimeError(f"TrendTracker requires at least {minimum_bars} bars, received {len(bars)}.")

        hma = _hma_series(closes, hma_len)
        rsi = _rsi_series(closes, rsi_len)
        atr_slope = _atr_series(highs, lows, closes, atr_len_slope, timestamps=timestamps)
        atr_trade = _atr_series(highs, lows, closes, atr_len_trade, timestamps=timestamps)
        _, _, adx = _adx_series(highs, lows, closes, adx_len, adx_smooth)

        vol_base: list[float | None] = []
        for index in range(len(volumes)):
            if index + 1 < 20:
                vol_base.append(None)
            else:
                window = volumes[index - 19 : index + 1]
                vol_base.append(sum(window) / 20.0)

        trend = 0
        up_count = 0
        dn_count = 0
        signals: list[dict[str, Any]] = []
        previous_long_ready = False
        previous_short_ready = False

        for index, bar in enumerate(bars):
            close = closes[index]
            high = highs[index]
            low = lows[index]
            hma_value = hma[index]
            rsi_value = rsi[index]
            adx_value = adx[index]
            atr_s = atr_slope[index]
            atr_t = atr_trade[index]
            timestamp = _timestamp_to_iso(bar.get("time")) or _timestamp_to_iso(bar.get("timestamp")) or f"bar-{index}"
            if None in {close, high, low, hma_value, rsi_value}:
                continue
            adx_ok = (not use_adx_filter) or (adx_value is not None and adx_value >= adx_thresh)
            raw_slope = None
            if index >= slope_lookback and hma[index - slope_lookback] is not None:
                raw_slope = float(hma_value) - float(hma[index - slope_lookback])
            hma_slope_pct = 0.0
            if raw_slope is not None:
                if use_atr_norm_slope and atr_s not in (None, 0):
                    hma_slope_pct = (raw_slope / float(atr_s)) * 100.0
                elif index > 0 and hma[index - 1] not in (None, 0):
                    hma_slope_pct = ((float(hma_value) - float(hma[index - 1])) / float(hma[index - 1])) * 100.0
            abs_slope = abs(hma_slope_pct)
            history = []
            for offset in range(max(0, index - auto_len + 1), index + 1):
                if hma[offset] is None:
                    continue
                historical_raw = None
                if offset >= slope_lookback and hma[offset - slope_lookback] is not None:
                    historical_raw = float(hma[offset]) - float(hma[offset - slope_lookback])
                if historical_raw is None:
                    continue
                atr_hist = atr_slope[offset]
                if use_atr_norm_slope and atr_hist not in (None, 0):
                    history.append(abs((historical_raw / float(atr_hist)) * 100.0))
                elif offset > 0 and hma[offset - 1] not in (None, 0):
                    history.append(abs(((float(hma[offset]) - float(hma[offset - 1])) / float(hma[offset - 1])) * 100.0))
            auto_t = _percentile_linear(history, auto_pct) if len(history) >= auto_len else None
            med_abs_slope = _percentile_linear(history, 50.0) if len(history) >= auto_len else None
            cap_value = max(cap_floor, (med_abs_slope or 0.0) * cap_mult)
            slope_thresh_eff_raw = auto_t if auto_slope_thresh and auto_t is not None else cap_floor
            slope_thresh_eff = min(slope_thresh_eff_raw, cap_value)
            want_up = (hma_slope_pct > slope_thresh_eff) and (close >= hma_value) and (rsi_value >= rsi_mid) and adx_ok
            want_down = (hma_slope_pct < -slope_thresh_eff) and (close <= hma_value) and (rsi_value <= rsi_mid) and adx_ok
            up_count = min(up_count + 1, 100000) if want_up else 0
            dn_count = min(dn_count + 1, 100000) if want_down else 0
            up_confirmed = up_count >= min_bars_confirm
            dn_confirmed = dn_count >= min_bars_confirm
            hyst_up_ok = hma_slope_pct > trend_hyst_pct
            hyst_dn_ok = hma_slope_pct < -trend_hyst_pct
            cand_up_strong = up_confirmed and (abs_slope >= strong_slope_pct) and (adx_value is not None and adx_value >= adx_thresh)
            cand_dn_strong = dn_confirmed and (abs_slope >= strong_slope_pct) and (adx_value is not None and adx_value >= adx_thresh)

            if trend <= 0:
                if up_confirmed and (trend == 0 or hyst_up_ok):
                    trend = 2 if cand_up_strong else 1
            else:
                if dn_confirmed and hyst_dn_ok:
                    trend = -2 if cand_dn_strong else -1
            if trend >= 0:
                if dn_confirmed and (trend == 0 or hyst_dn_ok):
                    trend = -2 if cand_dn_strong else -1
            else:
                if up_confirmed and hyst_up_ok:
                    trend = 2 if cand_up_strong else 1

            long_ready = up_confirmed and adx_ok and close >= hma_value and hma_slope_pct > slope_thresh_eff
            short_ready = dn_confirmed and adx_ok and close <= hma_value and hma_slope_pct < -slope_thresh_eff
            entry_long_signal = long_ready and not previous_long_ready
            entry_short_signal = short_ready and not previous_short_ready
            previous_long_ready = long_ready
            previous_short_ready = short_ready

            latest_signal_type = None
            if entry_long_signal:
                latest_signal_type = "BUY"
            elif entry_short_signal:
                latest_signal_type = "SELL"
            if latest_signal_type:
                stop_loss = None
                take_profits: list[float] = []
                if atr_t not in (None, 0) and close is not None:
                    stop_loss = close - (float(atr_t) * sl_mult) if latest_signal_type == "BUY" else close + (float(atr_t) * sl_mult)
                    if latest_signal_type == "BUY":
                        take_profits = [
                            close + (float(atr_t) * tp1_mult),
                            close + (float(atr_t) * tp2_mult),
                            close + (float(atr_t) * tp3_mult),
                        ]
                    else:
                        take_profits = [
                            close - (float(atr_t) * tp1_mult),
                            close - (float(atr_t) * tp2_mult),
                            close - (float(atr_t) * tp3_mult),
                        ]
                signals.append(
                    {
                        "timestamp": timestamp,
                        "symbol": _normalize_symbol(context.variables.get("symbol") or context.workflow.execution_profile.symbol),
                        "action": latest_signal_type,
                        "price": close,
                        "trend": trend,
                        "rsi": rsi_value,
                        "adx": adx_value,
                        "hma": hma_value,
                        "hmaSlopePct": hma_slope_pct,
                        "slopeThreshold": slope_thresh_eff,
                        "stopLoss": stop_loss,
                        "takeProfits": take_profits,
                        "volumeSpike": bool(vol_base[index] and volumes[index] >= float(vol_base[index]) * (_coerce_float(config.get("volSpikeMult")) or 1.5)),
                    }
                )

        event_timestamp = _timestamp_to_iso(context.variables.get("eventTimestamp"))
        latest_bar = bars[-1] if bars else {}
        latest_bar_timestamp = (
            _timestamp_to_iso(latest_bar.get("time"))
            or _timestamp_to_iso(latest_bar.get("timestamp"))
            if isinstance(latest_bar, Mapping)
            else None
        )
        runtime_signal_timestamps = {
            stamp
            for stamp in (event_timestamp, latest_bar_timestamp)
            if isinstance(stamp, str) and stamp.strip()
        }
        runtime_signals = [
            dict(signal)
            for signal in signals
            if _timestamp_to_iso(signal.get("timestamp")) in runtime_signal_timestamps
        ]
        latest_signal = runtime_signals[-1] if runtime_signals else None
        latest_historical_signal = signals[-1] if signals else None
        return {
            "symbol": _normalize_symbol(context.variables.get("symbol") or context.workflow.execution_profile.symbol),
            "timeframe": context.variables.get("timeframe") or context.workflow.execution_profile.timeframe,
            "signals": signals,
            "runtimeSignals": runtime_signals,
            "latestSignal": latest_signal,
            "latestHistoricalSignal": latest_historical_signal,
            "summary": {
                "bars": len(bars),
                "signals": len(signals),
                "runtimeSignals": len(runtime_signals),
                "trades": 0,
                "position": "flat",
                "entryPrice": None,
            },
            "trades": [],
        }

    async def _execute_trade_plan(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        strategy_payload = inputs.get("strategy")
        if not isinstance(strategy_payload, Mapping):
            raise RuntimeError("Trade plan node requires strategy input.")
        latest_signal = strategy_payload.get("latestSignal")
        if not isinstance(latest_signal, Mapping):
            data = strategy_payload.get("data")
            if isinstance(data, Mapping):
                latest_signal = data.get("latestSignal")
        if not isinstance(latest_signal, Mapping):
            signal_rows = _extract_runtime_signal_rows(strategy_payload)
            latest_signal = signal_rows[-1] if signal_rows else None
        if not isinstance(latest_signal, Mapping) and str(context.variables.get("runtimeMode") or "").strip().lower() == "backtest":
            latest_historical_signal = strategy_payload.get("latestHistoricalSignal")
            if isinstance(latest_historical_signal, Mapping):
                latest_signal = latest_historical_signal
            else:
                signal_rows = _extract_signal_rows(strategy_payload)
                latest_signal = signal_rows[-1] if signal_rows else None
        # #region debug-point C:trade-plan-signal-selection
        import json, urllib.request; _p='.dbg/studio-backtest-failure.env'; _u,_s='http://host.docker.internal:7777/event','studio-backtest-failure'; exec("try:\n with open(_p) as f: c=f.read(); _u=next((l.split('=',1)[1] for l in c.split('\\n') if l.startswith('DEBUG_SERVER_URL=')),_u).replace('127.0.0.1','host.docker.internal'); _s=next((l.split('=',1)[1] for l in c.split('\\n') if l.startswith('DEBUG_SESSION_ID=')),_s)\nexcept: pass\ntry:\n _req=urllib.request.Request(_u, data=json.dumps({'sessionId':_s,'runId':'pre-fix','hypothesisId':'C','location':'workflow_engine.py:_execute_trade_plan','msg':'[DEBUG] trade_plan selected signal state','data':{'runtimeMode':str(context.variables.get('runtimeMode') or ''),'hasLatestSignal':isinstance(strategy_payload.get('latestSignal'), Mapping),'runtimeSignals':len(_extract_runtime_signal_rows(strategy_payload)),'signals':len(_extract_signal_rows(strategy_payload)),'hasLatestHistoricalSignal':isinstance(strategy_payload.get('latestHistoricalSignal'), Mapping),'selectedAction':latest_signal.get('action') if isinstance(latest_signal, Mapping) else None}}).encode(), headers={'Content-Type':'application/json'}); urllib.request.urlopen(_req, timeout=1).read()\nexcept Exception:\n pass")
        # #endregion
        if not isinstance(latest_signal, Mapping):
            return {
                "status": "no_signal",
                "latestSignal": None,
                "summary": strategy_payload.get("summary"),
            }
        take_profits = latest_signal.get("takeProfits")
        return {
            "status": "ready",
            "latestSignal": {
                "symbol": latest_signal.get("symbol"),
                "action": latest_signal.get("action"),
                "entryPrice": latest_signal.get("price"),
                "stopLoss": latest_signal.get("stopLoss"),
                "takeProfit": take_profits[0] if isinstance(take_profits, Sequence) and take_profits else None,
                "takeProfits": list(take_profits) if isinstance(take_profits, Sequence) else [],
                "timestamp": latest_signal.get("timestamp"),
                "reason": "trend_tracker_workflow",
            },
            "summary": strategy_payload.get("summary"),
            "signals": strategy_payload.get("signals"),
        }

    async def _execute_subflow(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        workflow_id = str(node.config.get("workflowId") or "").strip()
        if not workflow_id:
            raise RuntimeError("Subflow node requires `workflowId` config.")
        if context.workflow_resolver is None:
            raise RuntimeError("Workflow resolver is not configured for subflow execution.")
        workflow_stack = context.variables.get("__workflow_stack__")
        normalized_stack = list(workflow_stack) if isinstance(workflow_stack, Sequence) and not isinstance(workflow_stack, (str, bytes)) else []
        if workflow_id in normalized_stack:
            raise RuntimeError(f"Subflow recursion is not allowed: `{workflow_id}` is already in the execution stack.")

        child_workflow = await context.workflow_resolver(workflow_id)
        input_mapping = node.config.get("inputMapping")
        child_inputs = self._map_subflow_inputs(inputs, input_mapping)
        child_run = await self.run(
            child_workflow,
            inputs=child_inputs,
            variables=dict(context.variables),
        )
        if context.run_recorder is not None:
            await context.run_recorder(child_run)
        if child_run.status != "completed":
            raise RuntimeError(
                f"Subflow `{workflow_id}` failed with status `{child_run.status}`: {child_run.error or 'unknown error'}"
            )
        output_path = str(node.config.get("outputPath") or "$").strip() or "$"
        return {
            "subflowWorkflowId": workflow_id,
            "subflowRunId": child_run.run_id,
            "subflowStatus": child_run.status,
            "result": _json_path_get(child_run.output, output_path),
        }

    def _map_subflow_inputs(
        self,
        inputs: dict[str, Any],
        input_mapping: Any,
    ) -> dict[str, Any]:
        if not isinstance(input_mapping, Mapping) or not input_mapping:
            return dict(inputs)
        mapped: dict[str, Any] = {}
        source_envelope = dict(inputs)
        for target_key, source_spec in input_mapping.items():
            if not isinstance(target_key, str) or not target_key.strip():
                continue
            if isinstance(source_spec, str):
                if source_spec.startswith("$"):
                    mapped[target_key] = _json_path_get(source_envelope, source_spec)
                else:
                    mapped[target_key] = inputs.get(source_spec)
                continue
            if not isinstance(source_spec, Mapping):
                continue
            source_key = source_spec.get("inputKey") or source_spec.get("fromInput")
            source_path = str(source_spec.get("path") or source_spec.get("fromPath") or "$").strip() or "$"
            source_payload = inputs.get(source_key) if isinstance(source_key, str) and source_key.strip() else source_envelope
            mapped[target_key] = _json_path_get(source_payload, source_path)
        return mapped
