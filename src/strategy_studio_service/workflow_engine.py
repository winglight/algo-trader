"""Workflow engine for Strategy Studio DAG execution."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
import os
from math import sqrt
from statistics import pstdev
from typing import Any, Awaitable, Callable, Mapping, Sequence

from src.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from src.market_data.storage import DataUnavailableError, HistoricalDataProvider

from .schemas import (
    StrategyStudioNodeDefinition,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowValidationIssue,
)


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


def _json_path_get(payload: Any, path: str) -> Any:
    normalized = (path or "$").strip()
    if normalized in {"", "$"}:
        return payload
    if not normalized.startswith("$."):
        raise ValueError(f"Unsupported JSON path: {path}")
    current = payload
    for token in normalized[2:].split("."):
        if isinstance(current, Mapping):
            current = current.get(token)
        else:
            return None
    return current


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
) -> list[float | None]:
    result: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) <= period:
        return result
    true_ranges: list[float] = []
    previous_close: float | None = None
    for high, low, close in zip(highs, lows, closes, strict=False):
        if high is None or low is None or close is None:
            true_ranges.append(0.0)
        elif previous_close is None:
            true_ranges.append(high - low)
            previous_close = close
        else:
            true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
            previous_close = close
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


WorkflowExecutor = Callable[[StrategyStudioWorkflowNode, dict[str, Any], WorkflowExecutionContext], Awaitable[Any]]


class StrategyStudioWorkflowEngine:
    def __init__(
        self,
        *,
        market_data_client: MarketDataServiceClient | None = None,
    ) -> None:
        self._market_data_client = market_data_client
        self._definitions: dict[str, StrategyStudioNodeDefinition] = {
            "input.market_bars": StrategyStudioNodeDefinition(
                nodeType="input.market_bars",
                title="Market Bars",
                category="input",
                description="读取内联 bars 或通过 market_data_service 拉取历史 K 线。",
                inputKeys=[],
                configSchema={"required": ["symbol", "timeframe"]},
                outputSchema={"type": "object", "required": ["symbol", "timeframe", "bars"]},
            ),
            "strategy.trend_tracker": StrategyStudioNodeDefinition(
                nodeType="strategy.trend_tracker",
                title="TrendTracker Strategy",
                category="strategy",
                description="执行 TrendTracker Pine Script 对应的趋势跟踪策略逻辑。",
                inputKeys=["bars"],
                configSchema={"required": ["hmaLen", "rsiLen", "autoLen"]},
                outputSchema={"type": "object", "required": ["signals", "summary"]},
            ),
            "signal.trade_plan": StrategyStudioNodeDefinition(
                nodeType="signal.trade_plan",
                title="Trade Plan",
                category="output",
                description="将策略运行结果整理为标准化交易计划。",
                inputKeys=["strategy"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["status", "latestSignal"]},
            ),
        }
        self._executors: dict[str, WorkflowExecutor] = {
            "input.market_bars": self._execute_market_bars,
            "strategy.trend_tracker": self._execute_trend_tracker,
            "signal.trade_plan": self._execute_trade_plan,
        }
        self._local_bar_provider: HistoricalDataProvider | None = None

    def list_node_definitions(self) -> list[StrategyStudioNodeDefinition]:
        return list(self._definitions.values())

    def validate(self, workflow: StrategyStudioWorkflowDefinition) -> list[StrategyStudioWorkflowValidationIssue]:
        issues: list[StrategyStudioWorkflowValidationIssue] = []
        nodes_by_id: dict[str, StrategyStudioWorkflowNode] = {}
        incoming: dict[str, list[str]] = defaultdict(list)
        outgoing: dict[str, list[str]] = defaultdict(list)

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
            required_inputs = set(definition.input_keys)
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

    async def run(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        inputs: Mapping[str, Any] | None = None,
        variables: Mapping[str, Any] | None = None,
    ) -> StrategyStudioWorkflowRunState:
        run_id = f"workflow-run-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"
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

        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs=dict(inputs or {}),
            variables=dict(variables or {}),
            market_data_client=self._market_data_client,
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
        for node_id in order:
            node = nodes_by_id[node_id]
            if not node.enabled:
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="skipped",
                        inputs={},
                        output=None,
                        startedAt=datetime.now(UTC).isoformat(),
                        finishedAt=datetime.now(UTC).isoformat(),
                    )
                )
                continue
            executor = self._executors[node.type]
            resolved_inputs: dict[str, Any] = {}
            for edge in edges_by_target.get(node.node_id, []):
                resolved_inputs[edge.to_input_key] = _json_path_get(outputs.get(edge.from_node_id), edge.from_path)
            node_started_at = datetime.now(UTC)
            try:
                output = await executor(node, resolved_inputs, context)
                outputs[node.node_id] = output
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="completed",
                        inputs=resolved_inputs,
                        output=output,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=datetime.now(UTC).isoformat(),
                        durationMs=(datetime.now(UTC) - node_started_at).total_seconds() * 1000.0,
                    )
                )
            except Exception as exc:
                workflow_error = str(exc)
                status = "failed"
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="failed",
                        inputs=resolved_inputs,
                        output=None,
                        error=workflow_error,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=datetime.now(UTC).isoformat(),
                        durationMs=(datetime.now(UTC) - node_started_at).total_seconds() * 1000.0,
                    )
                )
                break

        output_node_id = workflow.output_node_id or (order[-1] if order else None)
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
        bars = runtime_bars if isinstance(runtime_bars, Sequence) and not isinstance(runtime_bars, (str, bytes)) else config.get("bars")
        symbol = _normalize_symbol(
            context.variables.get("symbol")
            or context.inputs.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        timeframe = (
            str(
                context.variables.get("timeframe")
                or context.inputs.get("timeframe")
                or config.get("timeframe")
                or context.workflow.execution_profile.timeframe
                or "5m"
            )
            .strip()
        )
        if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
            normalized_bars = [dict(item) for item in bars if isinstance(item, Mapping)]
            if not normalized_bars:
                raise RuntimeError("Inline bars input is empty.")
            return {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": normalized_bars,
                "source": "inline",
            }
        configured_lookback = max(_coerce_int(config.get("lookbackBars"), default=720), 50)
        required_lookback = self._required_lookback_for_node(context.workflow, node.node_id)
        lookback_bars = max(configured_lookback, required_lookback)
        prefer_local_threshold = max(_coerce_int(config.get("preferLocalAboveBars"), default=600), 1)
        end = datetime.now(UTC)
        interval_seconds = _interval_seconds(timeframe)
        start = datetime.fromtimestamp(end.timestamp() - (lookback_bars * interval_seconds), UTC)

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
        api_result = await self._load_bars_from_api(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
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

    async def _load_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        if self._market_data_client is None:
            return []
        response = await self._market_data_client.fetch_historical(
            symbol=symbol or "",
            timeframe=timeframe,
            start=start,
            end=end,
        )
        return _bars_to_dicts(response.items)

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
        direct_targets = [edge.to_node_id for edge in workflow.edges if edge.from_node_id == node_id]
        nodes_by_id = {node.node_id: node for node in workflow.nodes}
        required = 0
        for target_id in direct_targets:
            target = nodes_by_id.get(target_id)
            if target is None:
                continue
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

        hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
        rsi_len = max(_coerce_int(config.get("rsiLen"), default=14), 1)
        rsi_mid = _coerce_float(config.get("rsiMid")) or 50.0
        min_bars_confirm = max(_coerce_int(config.get("minBarsConfirm"), default=1), 1)
        use_adx_filter = _coerce_bool(config.get("useAdxFilter"), default=True)
        adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
        adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
        adx_thresh = _coerce_float(config.get("adxThresh")) or 15.0
        use_basic_filter = _coerce_bool(config.get("useBasicFilter"), default=True)
        min_bars_between_sig = max(_coerce_int(config.get("minBarsBetweenSig"), default=8), 0)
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
        use_reentry = _coerce_bool(config.get("useReentry"), default=False)
        re_slope_mult = _coerce_float(config.get("reSlopeMult")) or 1.5
        min_bars_since_last_sig = max(_coerce_int(config.get("minBarsSinceLastSig"), default=1), 0)
        cooldown_bars = max(_coerce_int(config.get("cooldownBars"), default=24), 0)
        max_signals_day = max(_coerce_int(config.get("maxSignalsDay"), default=3), 1)
        rev_slope_mult = _coerce_float(config.get("revSlopeMult")) or 1.2
        rev_adx_min = _coerce_float(config.get("revAdxMin")) or 18.0
        rev_pct = _coerce_float(config.get("revPct")) or 60.0
        atr_len_trade = max(_coerce_int(config.get("atrLenTrade"), default=14), 1)
        tp1_mult = _coerce_float(config.get("tp1Mult")) or 0.8
        tp2_mult = _coerce_float(config.get("tp2Mult")) or 1.6
        tp3_mult = _coerce_float(config.get("tp3Mult")) or 2.4
        sl_mult = _coerce_float(config.get("slMult")) or 0.6
        enter_next_bar_after_close = _coerce_bool(config.get("enterNextBarAfterClose"), default=True)

        minimum_bars = max(auto_len + 5, hma_len + slope_lookback + 5, adx_len + adx_smooth + 5, atr_len_trade + 5)
        if len(bars) < minimum_bars:
            raise RuntimeError(f"TrendTracker requires at least {minimum_bars} bars, received {len(bars)}.")

        hma = _hma_series(closes, hma_len)
        rsi = _rsi_series(closes, rsi_len)
        atr_slope = _atr_series(highs, lows, closes, atr_len_slope)
        atr_trade = _atr_series(highs, lows, closes, atr_len_trade)
        _, _, adx = _adx_series(highs, lows, closes, adx_len, adx_smooth)

        vol_base: list[float | None] = []
        for index in range(len(volumes)):
            if index + 1 < 20:
                vol_base.append(None)
            else:
                window = volumes[index - 19 : index + 1]
                vol_base.append(sum(window) / 20.0)

        trend = 0
        armed = 0
        up_count = 0
        dn_count = 0
        pending_dir = 0
        pending_set_bar: int | None = None
        last_sig_bar: int | None = None
        sig_count_today = 0
        position = 0
        entry_price: float | None = None
        signals: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        last_day: str | None = None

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
            day_key = timestamp[:10]
            if last_day is None:
                last_day = day_key
            elif day_key != last_day:
                sig_count_today = 0
                last_day = day_key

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
            rev_t_raw = _percentile_linear(history, rev_pct) if len(history) >= auto_len else None
            rev_t = min(rev_t_raw if rev_t_raw is not None else cap_floor, cap_value)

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

            bars_since_sig = 100000 if last_sig_bar is None else index - last_sig_bar
            can_signal = (not use_basic_filter) or (bars_since_sig >= min_bars_between_sig)
            cooldown_ok = last_sig_bar is None or (index - last_sig_bar) >= cooldown_bars
            day_limit_ok = sig_count_today < max_signals_day
            reverse_ok = abs_slope >= (rev_t * rev_slope_mult) and (adx_value is not None and adx_value >= rev_adx_min)
            buy_signal = False
            sell_signal = False
            if can_signal and cooldown_ok and day_limit_ok:
                if trend > 0 and armed != 1:
                    allow_buy = armed != -1 or reverse_ok
                    if allow_buy:
                        buy_signal = True
                        armed = 1
                elif trend < 0 and armed != -1:
                    force_sell = trend <= -2 and (adx_value is not None and adx_value >= adx_thresh)
                    allow_sell = armed != 1 or reverse_ok or force_sell
                    if allow_sell:
                        sell_signal = True
                        armed = -1
                elif trend == 0:
                    armed = 0

            bars_since_sig_ok = last_sig_bar is None or (index - last_sig_bar) >= min_bars_since_last_sig
            previous_close = closes[index - 1] if index > 0 else None
            previous_hma = hma[index - 1] if index > 0 else None
            crossover = (
                use_reentry
                and previous_close is not None
                and previous_hma is not None
                and previous_close <= previous_hma
                and close > hma_value
            )
            crossunder = (
                use_reentry
                and previous_close is not None
                and previous_hma is not None
                and previous_close >= previous_hma
                and close < hma_value
            )
            re_buy = use_reentry and cooldown_ok and day_limit_ok and trend > 0 and bars_since_sig_ok and crossover and (hma_slope_pct > slope_thresh_eff * re_slope_mult)
            re_sell = use_reentry and cooldown_ok and day_limit_ok and trend < 0 and bars_since_sig_ok and crossunder and (hma_slope_pct < -slope_thresh_eff * re_slope_mult)
            entry_long_signal = buy_signal or re_buy
            entry_short_signal = sell_signal or re_sell
            if entry_long_signal or entry_short_signal:
                last_sig_bar = index
                sig_count_today += 1

            if position > 0 and entry_short_signal:
                trades.append(
                    {
                        "timestamp": timestamp,
                        "event": "close_long",
                        "price": close,
                    }
                )
                position = 0
                entry_price = None
                pending_dir = -1
                pending_set_bar = index
            if position < 0 and entry_long_signal:
                trades.append(
                    {
                        "timestamp": timestamp,
                        "event": "close_short",
                        "price": close,
                    }
                )
                position = 0
                entry_price = None
                pending_dir = 1
                pending_set_bar = index

            if position == 0:
                if pending_dir != 0:
                    if not enter_next_bar_after_close:
                        position = pending_dir
                        entry_price = close
                        trades.append(
                            {
                                "timestamp": timestamp,
                                "event": "enter_long" if pending_dir == 1 else "enter_short",
                                "price": close,
                            }
                        )
                        pending_dir = 0
                        pending_set_bar = None
                else:
                    if entry_long_signal:
                        position = 1
                        entry_price = close
                        trades.append({"timestamp": timestamp, "event": "enter_long", "price": close})
                    elif entry_short_signal:
                        position = -1
                        entry_price = close
                        trades.append({"timestamp": timestamp, "event": "enter_short", "price": close})

            if (
                enter_next_bar_after_close
                and pending_dir != 0
                and position == 0
                and pending_set_bar is not None
                and index > pending_set_bar
            ):
                position = pending_dir
                entry_price = close
                trades.append(
                    {
                        "timestamp": timestamp,
                        "event": "enter_long" if pending_dir == 1 else "enter_short",
                        "price": close,
                    }
                )
                pending_dir = 0
                pending_set_bar = None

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

        latest_signal = signals[-1] if signals else None
        return {
            "symbol": _normalize_symbol(context.variables.get("symbol") or context.workflow.execution_profile.symbol),
            "timeframe": context.variables.get("timeframe") or context.workflow.execution_profile.timeframe,
            "signals": signals,
            "latestSignal": latest_signal,
            "summary": {
                "bars": len(bars),
                "signals": len(signals),
                "trades": len(trades),
                "position": "long" if position > 0 else ("short" if position < 0 else "flat"),
                "entryPrice": entry_price,
            },
            "trades": trades,
        }

    async def _execute_trade_plan(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        strategy_payload = inputs.get("strategy")
        if not isinstance(strategy_payload, Mapping):
            raise RuntimeError("Trade plan node requires strategy input.")
        latest_signal = strategy_payload.get("latestSignal")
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
