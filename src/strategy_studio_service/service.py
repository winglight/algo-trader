"""Core orchestration logic for Strategy Studio."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import sqrt
from statistics import mean, pstdev
from typing import Any, Awaitable, Callable, Literal, Mapping, Sequence
from uuid import uuid4

import httpx
import yaml

from src.common.audit import AuditEventReporter
from src.common.schemas import (
    CodeInjectionSpec,
    DataSubscriptionSpec,
    DataSubscriptionTargetSpec,
    ExecutionWiringSpec,
    ExitEngineSpec,
    HistoricalStorageSpec,
    OrderSpec,
    RealtimeCacheRuleSpec,
    RealtimeCacheSpec,
    RiskManagementSpec,
    RiskRuleSpec,
    SimulationSpec,
    StageGraphEdgeSpec,
    StageGraphNodeSpec,
    StageGraphSpec,
    StrategySpecDocument,
    StrategySpecMetadata,
    build_subscription_item_id,
    compute_strategy_spec_hash,
)
from src.common.risk_ee_spec import (
    build_default_order_spec,
    build_minimal_risk_management_spec,
    build_percent_exit_engine_spec,
    build_strategy_exit_engine_spec,
    get_ee_rule_registry,
    get_ee_template_registry,
    get_risk_rule_registry,
    resolve_default_max_symbol_position,
    validate_strategy_spec_risk_ee,
)
from src.common.workflow_timeframes import (
    normalize_workflow_payload_timeframes,
    normalize_workflow_timeframe_token,
    select_smallest_workflow_timeframe,
)
from src.common.workflow_expressions import normalize_workflow_derived_feature_expressions
from src.common.strategy_semantics import (
    DSL_VERSION,
    SIGNAL_RULE_ENGINE_DSL_OPERATORS,
    SignalRuleEngineDslError,
    compile_signal_rule_engine_config,
)
from src.common.service_channels import SPEC_CHANNEL_DEFAULTS
from src.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from .market_data_query_client import StudioMarketDataQueryClient
from src.common.node_semantics_registry import (
    UNIMPLEMENTED_EE_SPEC_SETTINGS,
    UNIMPLEMENTED_ORDER_SPEC_SETTINGS,
    UNIMPLEMENTED_RISK_SPEC_SETTINGS,
    UNIMPLEMENTED_SIMULATION_SPEC_SETTINGS,
    UNIMPLEMENTED_STATUS,
)
from src.llm import LlmService

from .repository import (
    StrategyStudioBindingStore,
    StrategyStudioWorkflowDefinitionRepository,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowRunStore,
)
from .schemas import (
    STRATEGY_STUDIO_SPEC_TEMPLATE_ID,
    _NODE_OUTPUT_CONTRACT_BY_TYPE,
    StrategyStudioArtifactChartResponse,
    StrategyStudioArtifactPageResponse,
    StrategyStudioArtifactPreviewResponse,
    StrategyStudioBinding,
    StrategyStudioBlueprintResponse,
    StrategyStudioExecutionLogEntry,
    StrategyStudioWorkflowDetailResponse,
    StrategyStudioWorkflowListResponse,
    StrategyStudioNodeRegistryResponse,
    StrategyStudioNodeDebugRunRequest,
    StrategyStudioNodeRunState,
    StrategyStudioOptionsCapabilityResponse,
    StrategyStudioSignalPublishRequest,
    StrategyStudioSignalPublishResponse,
    StrategyStudioStageDescriptor,
    StrategyStudioStageJobRequest,
    StrategyStudioStageJobStatusResponse,
    StrategyStudioStageRunRequest,
    StrategyStudioStageRunResponse,
    StrategyStudioStrategyDraftResponse,
    StrategyStudioSpecNodeSummary,
    StrategyStudioSpecSubscriptionSummary,
    StrategyStudioSpecSummaryResponse,
    StrategyStudioRuntimeSpecCardSummary,
    StrategyStudioRuntimeSpecCardSummaries,
    StrategyStudioRuntimeBaselineResponse,
    StrategyStudioStrategySpecValidateRequest,
    StrategyStudioStrategySpecValidateResponse,
    StrategyStudioMountedRiskSummary,
    StrategyStudioNodeDefinition,
    StrategyStudioNodeRegistryItem,
    StrategyStudioSignalRuleEngineOperator,
    StrategyStudioSignalRuleEngineOperatorListResponse,
    StrategyStudioSignalRuleEngineSchemaResponse,
    StrategyStudioSignalRuleEngineValidateRequest,
    StrategyStudioSignalRuleEngineValidateResponse,
    StrategyStudioSubscriptionTarget,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowNodeConfigProjection,
    StrategyStudioWorkflowNodeConfigProjectionResponse,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowOutputContract,
    StrategyStudioWorkflowVersionListResponse,
    StrategyStudioWorkflowVersionSummary,
    StrategyStudioWorkflowBindingResolutionResponse,
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioEffectiveRuntimePreviewResponse,
    StrategyStudioEECalculationPreviewResponse,
    StrategyStudioEECalculationPreviewRequest,
    StrategyStudioRuntimeDefaultsApplyRequest,
    StrategyStudioRuntimeDefaultsApplyResponse,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioRiskEEValidateResponse,
    StrategyStudioSpecDeploymentListResponse,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioSpecMigrationResponse,
    StrategyStudioSpecTemplateApplyRequest,
    StrategyStudioSpecTemplateApplyResponse,
    StrategyStudioSpecTemplateListResponse,
    StrategyStudioWorkflowNodeRunListResponse,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowRunResponse,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowRunListResponse,
    StrategyStudioRuntimeSpecs,
    StrategyStudioWorkflowSummary,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowValidationIssue,
    StrategyStudioWorkflowValidateResponse,
    StrategyStudioLegacyWorkflowNode,
    StrategyStudioWorkflowContext,
    StrategyStudioWorkflowContextListResponse,
    StrategyStudioWorkflowContextResponse,
    default_workflow_definitions,
    normalize_strategy_studio_template_id,
    normalize_workflow_edge_from_path,
)
from .workflow_engine import StrategyStudioWorkflowEngine, _bar_timestamp, _infer_interval_seconds_from_timestamps
from .user_worker_queue import UserWorkerQueue
from .workflow_encryption import (
    WorkflowStorageCodec,
    UnconfiguredWorkflowStorageCodec,
)
from .workflow_encryption_migration import WorkflowEncryptionMigrationService

try:  # pragma: no cover - typing only at runtime
    from src.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover
    PubSubChannel = Any  # type: ignore[misc,assignment]

_STAGE_TO_LLM_MODULE = {
    "screener": "strategy_studio_screener",
    "technical": "strategy_studio_technical",
    "options": "strategy_studio_options",
    "signal": "strategy_studio_signal",
}

_STAGE_JOB_TOPIC = "strategy_studio.job"
_WORKFLOW_RUN_TOPIC = "strategy_studio.run"

_WORKFLOW_SUMMARY = [
    "Step 1: 在候选股票池中做选标，先准备结构化市场数据，再由 AI 输出候选标的。",
    "Step 2: 对候选标的计算技术指标，再由 AI 做技术面排序与 thesis。",
    "Step 3: 对目标标的准备期权与标的数据上下文，再由 AI 输出定价与风控。",
    "Step 4: 将最终定价结果整理为可执行的交易信号。",
]

_FLOW_FIELD_KEYS = (
    "roc_pct",
    "flow_premium",
    "iv_rank",
    "flow_direction",
    "relative_volume",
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
    return max(1, int(parsed))


def _workflow_version_payload(workflow: StrategyStudioWorkflowDefinition) -> dict[str, Any]:
    return {
        "executionProfile": workflow.execution_profile.model_dump(by_alias=True, mode="json"),
        "outputContract": workflow.output_contract.model_dump(by_alias=True, mode="json"),
        "workflowConfig": workflow.workflow_config.model_dump(by_alias=True, mode="json"),
        "universeSpec": workflow.universe_spec.model_dump(by_alias=True, mode="json"),
        "dataSubscriptionSpec": workflow.data_subscription_spec.model_dump(by_alias=True, mode="json"),
        "runtimeSpecs": workflow.runtime_specs.model_dump(by_alias=True, mode="json"),
        "simulationSpec": workflow.simulation_spec,
        "metricsSpec": workflow.metrics_spec,
        "tradePlan": workflow.trade_plan,
        "runtimeBindings": workflow.runtime_bindings,
        "nodes": [node.model_dump(by_alias=True, mode="json") for node in workflow.nodes],
        "edges": [edge.model_dump(by_alias=True, mode="json") for edge in workflow.edges],
        "outputNodeId": workflow.output_node_id,
        "layout": workflow.layout,
        "uiLayout": workflow.ui_layout,
        "settings": workflow.settings,
    }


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


def _dedupe_symbols(values: Sequence[Any]) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for value in values:
        symbol = _normalize_symbol(value)
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        items.append(symbol)
    return items


def _coerce_non_empty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _node_output_object_type(node_type: str) -> str:
    normalized = (node_type or "").strip().lower()
    registered_output_type = _NODE_OUTPUT_CONTRACT_BY_TYPE.get(normalized)
    if registered_output_type:
        return registered_output_type
    if normalized.startswith("input.market_"):
        return "DataBundle"
    if normalized.startswith("gate."):
        return "GateResult"
    if normalized.startswith("risk."):
        return "RiskScore"
    if normalized.startswith("execution.exit"):
        return "ExitSignal"
    if normalized.startswith("execution."):
        return "OrderIntent"
    if normalized.startswith("signal.") or normalized.startswith("strategy."):
        return "TradeSignal"
    return "GenericObject"


def _normalize_risk_rule_specs(value: Any, *, default_scope: str) -> list[RiskRuleSpec]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    items: list[RiskRuleSpec] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            continue
        rule_id = _coerce_non_empty_str(entry.get("ruleId") or entry.get("rule_id") or entry.get("id"))
        scope = _coerce_non_empty_str(entry.get("scope")) or default_scope
        if rule_id is None:
            rule_id = f"{default_scope}-{index + 1}"
        try:
            items.append(
                RiskRuleSpec(
                    ruleId=rule_id,
                    scope=scope,
                    symbol=_normalize_symbol(entry.get("symbol")),
                    config=dict(entry.get("config")) if isinstance(entry.get("config"), Mapping) else {},
                )
            )
        except Exception:
            continue
    return items


def _timeframe_minutes(value: str | None) -> float | None:
    if not value:
        return None
    normalized = str(value).strip().lower()
    if normalized.endswith("m"):
        return _coerce_float(normalized[:-1])
    if normalized.endswith("h"):
        hours = _coerce_float(normalized[:-1])
        return hours * 60 if hours is not None else None
    if normalized.endswith("d"):
        days = _coerce_float(normalized[:-1])
        return days * 24 * 60 if days is not None else None
    return None


def _holding_minutes_to_bars(minutes: float | None, timeframe: str | None) -> int | None:
    if minutes is None or minutes <= 0:
        return None
    timeframe_minutes = _timeframe_minutes(timeframe) or 5
    if timeframe_minutes <= 0:
        timeframe_minutes = 5
    return max(1, int(round(minutes / timeframe_minutes)))


def _normalize_exit_engine_settings(
    value: Mapping[str, Any],
    *,
    timeframe: str | None,
) -> dict[str, Any]:
    settings = dict(value)
    if settings.get("schemaVersion") != "ee.v2":
        return settings
    strategy_spec_raw = settings.get("strategyEESpec")
    if not isinstance(strategy_spec_raw, Mapping):
        return settings
    strategy_spec = dict(strategy_spec_raw)
    templates = strategy_spec.get("templates")
    layers = strategy_spec.get("layers")
    has_layers = isinstance(layers, Mapping) and any(
        isinstance(layers.get(layer), Sequence) and not isinstance(layers.get(layer), (str, bytes))
        and len(layers.get(layer) or []) > 0
        for layer in ("risk", "profit", "state")
    )
    if not has_layers and isinstance(templates, Sequence) and not isinstance(templates, (str, bytes)):
        risk_rules: list[dict[str, Any]] = []
        profit_rules: list[dict[str, Any]] = []
        state_rules: list[dict[str, Any]] = []
        for template in templates:
            if not isinstance(template, Mapping) or template.get("enabled") is False:
                continue
            template_id = str(template.get("templateId") or template.get("template_id") or template.get("type") or "").strip()
            template_type = str(template.get("type") or template_id).strip()
            params = template.get("params") if isinstance(template.get("params"), Mapping) else {}
            if template_id in {"fixed_stop_take_profit.default", "fixed_stop_take_profit"} or template_type == "fixed_stop_take_profit":
                stop_points = _coerce_float(params.get("stopLossPoints") or params.get("hardStopPoints")) or 10.0
                take_profit_points = _coerce_float(params.get("takeProfitPoints"))
                take_profit_rr = _coerce_float(params.get("takeProfitRR"))
                if take_profit_rr is None:
                    take_profit_rr = (take_profit_points / stop_points) if take_profit_points and stop_points else 2.0
                break_even_points = _coerce_float(params.get("moveStopToBreakevenAfterPoints"))
                break_even_rr = (break_even_points / stop_points) if break_even_points and stop_points else 1.0
                risk_rules.append(
                    {
                        "ruleId": "hard_stop.fixed_points",
                        "layer": "risk",
                        "type": "hardStop",
                        "enabled": True,
                        "params": {
                            "mode": "fixed_points",
                            "value": stop_points,
                            "unit": "points",
                            "orderType": "stop_market",
                            "triggerMode": "realtime_price",
                            "orderLink": "broker_side_oco_preferred",
                        },
                    }
                )
                max_holding_bars = _holding_minutes_to_bars(_coerce_float(params.get("timeExitMinutes")), timeframe)
                if max_holding_bars is not None:
                    risk_rules.append(
                        {
                            "ruleId": "time_stop.not_profitable",
                            "layer": "risk",
                            "type": "timeStop",
                            "enabled": True,
                            "params": {
                                "maxHoldingBars": max_holding_bars,
                                "onlyWhenNotProfitable": True,
                                "action": "exit_position",
                                "triggerMode": "bar_count",
                                "monitorTimeframe": timeframe,
                            },
                        }
                    )
                profit_rules.append(
                    {
                        "ruleId": "take_profit.rr",
                        "layer": "profit",
                        "type": "takeProfit",
                        "enabled": True,
                        "params": {
                            "mode": "risk_reward",
                            "rr": take_profit_rr,
                            "initialRiskPoints": stop_points,
                            "action": "exit_position",
                            "orderType": "limit",
                            "triggerMode": "realtime_price",
                            "orderLink": "broker_side_oco_preferred",
                        },
                    }
                )
                profit_rules.append(
                    {
                        "ruleId": "break_even.after_rr",
                        "layer": "profit",
                        "type": "breakEven",
                        "enabled": True,
                        "params": {
                            "activateAtRR": break_even_rr,
                            "offset": 0,
                            "unit": "points",
                            "onceOnly": True,
                            "triggerMode": "bar_close_confirmed",
                            "monitorTimeframe": timeframe,
                        },
                    }
                )
        strategy_spec["layers"] = {
            "risk": risk_rules,
            "profit": profit_rules,
            "state": state_rules,
        }
    strategy_spec.pop("schemaVersion", None)
    strategy_spec.pop("templates", None)
    strategy_spec.pop("activation", None)
    strategy_spec["runtime"] = {
        **(dict(strategy_spec.get("runtime")) if isinstance(strategy_spec.get("runtime"), Mapping) else {}),
        "timeframe": timeframe,
    }
    strategy_spec.setdefault(
        "arbitration",
        {
            "decisionPolicy": "highest_priority",
            "profitLayerMayOnlyTightenRisk": True,
            "oneCloseActionPerEvaluation": True,
        },
    )
    strategy_spec.setdefault("telemetry", settings.pop("telemetry", {"emitDecisionTrace": True, "emitStateSnapshot": True}))
    settings["strategyEESpec"] = strategy_spec
    settings.pop("telemetry", None)
    return settings


def _deep_apply_template_parameters(value: Any, parameters: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        result = value
        for key, parameter_value in parameters.items():
            placeholder = "{{" + str(key) + "}}"
            if result == placeholder:
                return parameter_value
            if placeholder in result:
                result = result.replace(placeholder, str(parameter_value))
        return result
    if isinstance(value, list):
        return [_deep_apply_template_parameters(item, parameters) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _deep_apply_template_parameters(item, parameters) for key, item in value.items()}
    return value


def _collect_changed_paths(left: Any, right: Any, *, prefix: str = "") -> list[str]:
    if type(left) is not type(right):
        return [prefix or "$"]
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        paths: list[str] = []
        keys = sorted({str(key) for key in left.keys()} | {str(key) for key in right.keys()})
        for key in keys:
            next_prefix = f"{prefix}.{key}" if prefix else key
            if key not in left or key not in right:
                paths.append(next_prefix)
                continue
            paths.extend(_collect_changed_paths(left[key], right[key], prefix=next_prefix))
        return paths
    if isinstance(left, Sequence) and isinstance(right, Sequence) and not isinstance(left, (str, bytes, bytearray)):
        if len(left) != len(right):
            return [prefix or "$"]
        paths: list[str] = []
        for index, (left_item, right_item) in enumerate(zip(left, right, strict=False)):
            next_prefix = f"{prefix}[{index}]" if prefix else f"[{index}]"
            paths.extend(_collect_changed_paths(left_item, right_item, prefix=next_prefix))
        return paths
    return [] if left == right else [prefix or "$"]


def _increment_semver_patch(version: str | None) -> str:
    token = str(version or "1.0.0").strip() or "1.0.0"
    parts = token.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return "1.0.1"
    major, minor, patch = [int(part) for part in parts]
    return f"{major}.{minor}.{patch + 1}"


def _default_scanner_scan_code(instrument: str) -> str:
    normalized = (instrument or "").strip().upper()
    if normalized == "STK" or normalized.startswith("ETF"):
        return "TOP_PERC_GAIN"
    return "TOP_PERC_GAIN"


def _normalize_scanner_filters(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        tag = _coerce_non_empty_str(entry.get("tag") or entry.get("name"))
        if tag is None:
            continue
        raw_value = entry.get("value") if "value" in entry else entry.get("tagValue")
        if raw_value is None:
            continue
        dedupe_key = (tag, str(raw_value).strip().lower())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        normalized.append({"tag": tag, "value": raw_value})
    return normalized


def _instrument_supports_equity_option_filters(instrument: str) -> bool:
    normalized = (instrument or "").strip().upper()
    return normalized == "STK" or normalized.startswith("ETF")


def _scan_code_implies_positive_momentum(scan_code: str | None) -> bool:
    normalized = (scan_code or "").strip().upper()
    return normalized in {
        "TOP_PERC_GAIN",
        "TOP_OPEN_PERC_GAIN",
        "TOP_AFTER_HOURS_PERC_GAIN",
        "SCAN_CHANGEPERC_DESC",
    }


def _bars_to_dicts(items: Sequence[MarketDataBarPayload]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _sma(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    window = values[-period:]
    return sum(window) / float(period)


def _ema_series(values: Sequence[float], period: int) -> list[float]:
    if period <= 0 or not values:
        return []
    multiplier = 2.0 / (period + 1.0)
    result: list[float] = []
    ema: float | None = None
    for value in values:
        if ema is None:
            ema = float(value)
        else:
            ema = (float(value) - ema) * multiplier + ema
        result.append(ema)
    return result


def _rsi(values: Sequence[float], period: int = 14) -> float | None:
    if period <= 0 or len(values) <= period:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[:-1], values[1:]):
        delta = float(current) - float(previous)
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _bollinger(values: Sequence[float], period: int = 20, std_dev: float = 2.0) -> dict[str, float | None]:
    if period <= 0 or len(values) < period:
        return {"basis": None, "upper": None, "lower": None, "position": None}
    window = list(values[-period:])
    basis = sum(window) / float(period)
    deviation = pstdev(window) if len(window) > 1 else 0.0
    upper = basis + (deviation * std_dev)
    lower = basis - (deviation * std_dev)
    last = float(values[-1])
    position = None
    if upper != lower:
        position = (last - lower) / (upper - lower)
    return {"basis": basis, "upper": upper, "lower": lower, "position": position}


def _atr(bars: Sequence[Mapping[str, Any]], period: int = 14) -> float | None:
    if period <= 0 or len(bars) <= period:
        return None
    interval_seconds = _infer_interval_seconds_from_timestamps(
        [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]
    )
    true_ranges: list[float] = []
    previous_close: float | None = None
    previous_timestamp: datetime | None = None
    for bar in bars:
        high = _coerce_float(bar.get("high"))
        low = _coerce_float(bar.get("low"))
        close = _coerce_float(bar.get("close"))
        timestamp = _bar_timestamp(bar)
        if high is None or low is None or close is None:
            continue
        if previous_close is None:
            tr = high - low
        else:
            gap_exceeds_interval = (
                interval_seconds is not None
                and interval_seconds > 0
                and interval_seconds < 86400
                and timestamp is not None
                and previous_timestamp is not None
                and (timestamp.astimezone(UTC) - previous_timestamp.astimezone(UTC)).total_seconds()
                > (interval_seconds * 2)
            )
            tr = (
                high - low
                if gap_exceeds_interval
                else max(high - low, abs(high - previous_close), abs(low - previous_close))
            )
        previous_close = close
        previous_timestamp = timestamp
        true_ranges.append(tr)
    if len(true_ranges) < period:
        return None
    return sum(true_ranges[-period:]) / float(period)


def _realized_volatility(values: Sequence[float], *, annualization: int = 252) -> float | None:
    if len(values) < 3:
        return None
    returns: list[float] = []
    for previous, current in zip(values[:-1], values[1:]):
        if previous <= 0 or current <= 0:
            continue
        returns.append((float(current) / float(previous)) - 1.0)
    if len(returns) < 2:
        return None
    deviation = pstdev(returns)
    return deviation * sqrt(float(annualization))


def _extract_candidate_symbols(payload: Any) -> list[str]:
    if not isinstance(payload, Mapping):
        return []
    direct_symbol = _normalize_symbol(payload.get("symbol"))
    if direct_symbol:
        return [direct_symbol]

    symbols: list[str] = []
    for key in ("candidates", "ranked_candidates", "opportunities"):
        raw_items = payload.get(key)
        if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
            continue
        for item in raw_items:
            if isinstance(item, Mapping):
                symbol = _normalize_symbol(item.get("symbol"))
                if symbol:
                    symbols.append(symbol)
    selected = payload.get("selected")
    if isinstance(selected, Mapping):
        symbol = _normalize_symbol(selected.get("symbol"))
        if symbol:
            symbols.append(symbol)
    return _dedupe_symbols(symbols)


def _extract_symbol_snapshot_map(config: Mapping[str, Any], *keys: str) -> dict[str, dict[str, Any]]:
    for key in keys:
        raw = config.get(key)
        if isinstance(raw, Mapping):
            result: dict[str, dict[str, Any]] = {}
            for symbol, payload in raw.items():
                normalized_symbol = _normalize_symbol(symbol)
                if normalized_symbol and isinstance(payload, Mapping):
                    result[normalized_symbol] = dict(payload)
            if result:
                return result
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            result = {}
            for entry in raw:
                if not isinstance(entry, Mapping):
                    continue
                symbol = _normalize_symbol(entry.get("symbol"))
                if not symbol:
                    continue
                result[symbol] = dict(entry)
            if result:
                return result
    return {}


def _option_snapshot_contracts(chain_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = chain_payload.get("contracts")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _option_mid_price(snapshot: Mapping[str, Any]) -> float | None:
    for key in ("markPrice", "midpoint", "last", "close"):
        value = _coerce_float(snapshot.get(key))
        if value is not None:
            return value
    bid = _coerce_float(snapshot.get("bid"))
    ask = _coerce_float(snapshot.get("ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    return bid or ask


@dataclass
class _StageJobState:
    job_id: str
    client_request_id: str | None
    context_id: str | None
    node_id: str | None
    action: str
    stage_id: str
    status: str
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    result: StrategyStudioStageRunResponse | None = None


class StrategyStudioService:
    def __init__(
        self,
        *,
        workflow_store: StrategyStudioWorkflowDefinitionStore | None = None,
        binding_store: StrategyStudioBindingStore | None = None,
        run_store: StrategyStudioWorkflowRunStore | None = None,
        signal_channel: str,
        stage_job_channel: str,
        workflow_run_channel: str = _WORKFLOW_RUN_TOPIC,
        market_data_service_url: str | None = None,
        market_data_request_timeout: float = 10.0,
        publisher: PubSubChannel | None = None,
        llm_service: LlmService | None = None,
        audit_reporter: AuditEventReporter | None = None,
        market_data_client: MarketDataServiceClient | None = None,
        market_data_query_client: StudioMarketDataQueryClient | None = None,
        bundle_signature_key_id: str = "studio-default",
        bundle_signature_secret: str = "strategy-studio-dev-signing-secret",
        coded_signal_execution_mode: str = "in_process",
        worker_pool_enabled: bool = False,
        worker_pool_container_count: int = 4,
        worker_pool_container_concurrency: int = 8,
        worker_pool_base_url_template: str = "http://cloud-strategy-studio-worker-{index}:8112",
        worker_pool_watchdog_url: str | None = None,
        worker_pool_watchdog_timeout: float = 120.0,
        user_worker_concurrency: int = 1,
        admin_user_worker_concurrency: int = 0,
        workflow_storage_codec: WorkflowStorageCodec | None = None,
    ) -> None:
        self._workflow_store = workflow_store
        self._binding_store = binding_store
        self._run_store = run_store
        self._signal_channel = signal_channel.strip() or "strategy_studio.trade_signals"
        self._stage_job_channel = stage_job_channel.strip() or _STAGE_JOB_TOPIC
        self._workflow_run_channel = workflow_run_channel.strip() or _WORKFLOW_RUN_TOPIC
        self._market_data_service_url = (
            market_data_service_url.strip().rstrip("/") if isinstance(market_data_service_url, str) else None
        )
        self._market_data_request_timeout = max(1.0, float(market_data_request_timeout))
        self._publisher = publisher
        self._llm_service = llm_service
        self._audit_reporter = audit_reporter
        self._market_data_client = market_data_client
        self._market_data_query_client = market_data_query_client
        self._coded_signal_execution_mode = (coded_signal_execution_mode or "in_process").strip().lower()
        self._stage_jobs: dict[str, _StageJobState] = {}
        self._stage_job_tasks: dict[str, asyncio.Task[None]] = {}
        self._workflow_run_tasks: dict[str, asyncio.Task[None]] = {}
        self._workflow_run_events: dict[str, list[dict[str, Any]]] = {}
        self._workflow_drafts: dict[str, StrategyStudioWorkflowDefinition] = {}
        self._user_worker_queue = UserWorkerQueue()
        self._user_workers_enabled = True
        self._worker_pool_enabled = bool(worker_pool_enabled)
        self._worker_pool_container_count = max(1, int(worker_pool_container_count or 4))
        self._worker_pool_container_concurrency = max(1, int(worker_pool_container_concurrency or 8))
        self._worker_pool_base_url_template = (
            str(worker_pool_base_url_template or "").strip()
            or "http://cloud-strategy-studio-worker-{index}:8112"
        )
        self._worker_pool_watchdog_url = (
            str(worker_pool_watchdog_url or "").strip().rstrip("/")
            if worker_pool_watchdog_url
            else None
        )
        self._worker_pool_watchdog_timeout = max(1.0, float(worker_pool_watchdog_timeout or 120.0))
        self._user_worker_concurrency = max(1, int(user_worker_concurrency or 1))
        self._admin_user_worker_concurrency = max(0, int(admin_user_worker_concurrency or 0))
        self._workflow_storage_codec = workflow_storage_codec or UnconfiguredWorkflowStorageCodec()
        self._worker_pool_active_counts: dict[int, int] = {}
        self._worker_pool_lock = asyncio.Lock()
        self._worker_pool_next_index = 1
        self._workflow_engine = StrategyStudioWorkflowEngine(
            market_data_client=market_data_client,
            market_data_query_client=market_data_query_client,
            workflow_resolver=self._load_workflow_definition_for_engine,
            run_recorder=self._record_nested_workflow_run,
            event_emitter=self._record_workflow_event,
            coded_signal_execution_mode=self._coded_signal_execution_mode,
        )

    def _workflow_context(self, context_id: str | None = None) -> StrategyStudioWorkflowContext:
        workflow: StrategyStudioWorkflowDefinition | None = None
        if self._workflow_store is not None:
            workflows = self._workflow_store.list_items()
            workflow = workflows[0] if workflows else None
        resolved_context_id = str(context_id or "workflow-context").strip() or "workflow-context"
        context = StrategyStudioWorkflowContext(
            contextId=resolved_context_id,
            ownerUserId="",
            tenantId="",
            workflowDefinitions=[workflow] if workflow is not None else [],
            selectedWorkflowId=workflow.workflow_id if workflow is not None else None,
        )
        if workflow is not None:
            context.name = workflow.name
            context.strategy_name = workflow.name
        return context

    def _workflow_contexts(self) -> list[StrategyStudioWorkflowContext]:
        return [self._workflow_context()]

    async def _save_workflow_context(self, context: StrategyStudioWorkflowContext) -> StrategyStudioWorkflowContextResponse:
        return StrategyStudioWorkflowContextResponse(context=context, updatedAt=self._workflow_store.updated_at if self._workflow_store is not None else None)

    async def workflow_encryption_storage_stats_async(self) -> dict[str, int]:
        repository = self._workflow_definition_repository()
        records = await repository.list_workflow_storage_records()
        definition_records = [item for item in records if item.get("record_kind") == "definition"]
        version_records = [item for item in records if item.get("record_kind") == "version"]
        return {
            "plaintextWorkflows": sum(1 for item in definition_records if str(item.get("storage_mode") or "plaintext") != "encrypted"),
            "encryptedWorkflows": sum(1 for item in definition_records if str(item.get("storage_mode") or "") == "encrypted"),
            "plaintextVersions": sum(1 for item in version_records if str(item.get("storage_mode") or "plaintext") != "encrypted"),
            "encryptedVersions": sum(1 for item in version_records if str(item.get("storage_mode") or "") == "encrypted"),
        }

    async def migrate_workflows_to_encrypted(
        self,
        *,
        policy_id: str,
        requested_by: str,
    ) -> dict[str, Any]:
        service = WorkflowEncryptionMigrationService(
            repository=self._workflow_definition_repository(),
            codec=self._workflow_storage_codec,
        )
        result = await service.migrate_all_to_encrypted(policy_id=policy_id, requested_by=requested_by)
        return self._workflow_encryption_migration_result_payload(result)

    async def migrate_workflows_to_plaintext(
        self,
        *,
        requested_by: str,
        confirm: str,
    ) -> dict[str, Any]:
        service = WorkflowEncryptionMigrationService(
            repository=self._workflow_definition_repository(),
            codec=self._workflow_storage_codec,
        )
        result = await service.migrate_all_to_plaintext(requested_by=requested_by, confirm=confirm)
        return self._workflow_encryption_migration_result_payload(result)

    def _workflow_definition_repository(self) -> StrategyStudioWorkflowDefinitionRepository:
        if self._workflow_store is None or not isinstance(self._workflow_store.repository, StrategyStudioWorkflowDefinitionRepository):
            raise RuntimeError("workflow definition repository is not configured")
        return self._workflow_store.repository

    def has_workflow(self, workflow_id: str) -> bool:
        try:
            self._find_workflow(workflow_id)
        except KeyError:
            return False
        return True

    async def workflow_owner_scope_async(self, workflow_id: str) -> tuple[str, str]:
        if self._workflow_store is None:
            return self.workflow_owner_scope(workflow_id)
        _workflow, owner_user_id, tenant_id, _updated_at = (
            await self._workflow_store.get_workflow_from_repository(workflow_id)
        )
        return owner_user_id, tenant_id

    def workflow_owner_scope(self, workflow_id: str) -> tuple[str, str]:
        if self._workflow_store is not None:
            self._workflow_store.get_workflow(workflow_id)
            return self._workflow_store.workflow_owner_scope(workflow_id)
        context, _ = self._find_workflow(workflow_id)
        return context.owner_user_id, context.tenant_id

    def count_workflows_for_owner(self, *, owner_user_id: str, tenant_id: str) -> int:
        if self._workflow_store is not None:
            return sum(
                1
                for workflow, record_owner_user_id, record_tenant_id, _updated_at in self._workflow_store.list_owner_records()
                if record_owner_user_id == owner_user_id
                and record_tenant_id == tenant_id
                and workflow.status != "archived"
            )
        return sum(
            1
            for context in self._workflow_contexts()
            for workflow in context.workflow_definitions
            if context.owner_user_id == owner_user_id
            and context.tenant_id == tenant_id
            and workflow.status != "archived"
        )

    @staticmethod
    def _workflow_encryption_migration_result_payload(result: Any) -> dict[str, Any]:
        return {
            "targetMode": result.target_mode,
            "requestedBy": result.requested_by,
            "migrated": result.migrated,
            "skipped": result.skipped,
            "failed": result.failed,
            "items": [
                {
                    "workflowId": item.workflow_id,
                    "version": item.version,
                    "status": item.status,
                    "storageMode": item.storage_mode,
                    "reason": item.reason,
                }
                for item in result.items
            ],
        }

    def update_market_data_client(
        self,
        market_data_client: MarketDataServiceClient | None,
    ) -> None:
        self._market_data_client = market_data_client
        setattr(self._workflow_engine, "_market_data_client", market_data_client)

    def update_market_data_query_client(
        self,
        market_data_query_client: StudioMarketDataQueryClient | None,
    ) -> None:
        self._market_data_query_client = market_data_query_client
        self._workflow_engine.update_market_data_query_client(
            market_data_query_client
        )

    def list_workflow_contexts(self) -> StrategyStudioWorkflowContextListResponse:
        raise RuntimeError("Strategy Studio context entities have been removed")

    def admin_resources_snapshot(self) -> dict[str, Any]:
        workflows = []
        if self._workflow_store is not None:
            workflows = [
                {
                    **workflow.model_dump(by_alias=True),
                    "ownerUserId": owner_user_id,
                    "tenantId": tenant_id,
                    "updatedAt": updated_at,
                }
                for workflow, owner_user_id, tenant_id, updated_at in self._workflow_store.list_owner_records()
            ]
        return {
            "contexts": [],
            "workflows": workflows,
            "presets": [],
        }

    async def migrate_guest_resources_to_admin(
        self,
        *,
        target_user_id: str,
        target_tenant_id: str,
    ) -> dict[str, Any]:
        raise RuntimeError("guest resource migration has been removed")

    def list_workflows(
        self,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        availability: str | None = None,
        query: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> StrategyStudioWorkflowListResponse:
        items: list[StrategyStudioWorkflowSummary] = []
        if self._workflow_store is not None:
            for workflow, workflow_owner_user_id, workflow_tenant_id, workflow_updated_at in self._workflow_store.list_owner_records():
                if owner_user_id and workflow_owner_user_id != owner_user_id:
                    continue
                if tenant_id and workflow_tenant_id != tenant_id:
                    continue
                binding = (
                    self._binding_store.get_binding(workflow.workflow_id)
                    if self._binding_store is not None
                    else StrategyStudioBinding()
                )
                items.append(
                    StrategyStudioWorkflowSummary(
                        workflowId=workflow.workflow_id,
                        name=workflow.name,
                        category=workflow.category,
                        description=workflow.description,
                        tags=workflow.tags,
                        status=workflow.status,
                        publishable=workflow.output_contract.publishable,
                        ownerUserId=workflow_owner_user_id,
                        tenantId=workflow_tenant_id,
                        boundStrategyId=binding.strategy_id,
                        boundStrategyName=binding.strategy_name,
                        online=bool(binding.online),
                        origin=workflow.origin,
                        metadata=workflow.metadata or {},
                        updatedAt=workflow_updated_at or self._workflow_store.updated_at,
                    )
                )
        items.sort(key=lambda item: item.workflow_id)
        items.sort(key=lambda item: item.updated_at or "", reverse=True)
        items = self._filter_workflow_summaries(
            items,
            availability=availability,
            query=query,
        )
        return self._workflow_list_response(items, page=page, page_size=page_size)

    async def list_workflows_async(
        self,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        availability: str | None = None,
        query: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> StrategyStudioWorkflowListResponse:
        if (
            self._workflow_store is not None
            and isinstance(self._workflow_store.repository, StrategyStudioWorkflowDefinitionRepository)
            and owner_user_id
            and tenant_id
        ):
            items, total, normalized_page, normalized_page_size = await self._workflow_store.repository.list_workflow_summaries(
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                availability=availability,
                query=query,
                page=page,
                page_size=page_size,
            )
            return StrategyStudioWorkflowListResponse(
                items=items,
                total=total,
                page=normalized_page,
                pageSize=normalized_page_size,
            )
        return self.list_workflows(
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            availability=availability,
            query=query,
            page=page,
            page_size=page_size,
        )

    @staticmethod
    def _filter_workflow_summaries(
        items: list[StrategyStudioWorkflowSummary],
        *,
        availability: str | None = None,
        query: str | None = None,
    ) -> list[StrategyStudioWorkflowSummary]:
        filtered = items
        normalized_availability = str(availability or "").strip().lower()
        if normalized_availability in {"available", "active"}:
            filtered = [item for item in filtered if item.status != "archived"]
        elif normalized_availability == "archived":
            filtered = [item for item in filtered if item.status == "archived"]
        normalized_query = str(query or "").strip().lower()
        if normalized_query:
            filtered = [item for item in filtered if normalized_query in item.name.lower()]
        return filtered

    @staticmethod
    def _workflow_list_response(
        items: list[StrategyStudioWorkflowSummary],
        *,
        page: int | None = None,
        page_size: int | None = None,
    ) -> StrategyStudioWorkflowListResponse:
        total = len(items)
        if page is None and page_size is None:
            return StrategyStudioWorkflowListResponse(items=items, total=total)
        normalized_page = max(int(page or 1), 1)
        normalized_page_size = min(max(int(page_size or 10), 1), 100)
        start = (normalized_page - 1) * normalized_page_size
        return StrategyStudioWorkflowListResponse(
            items=items[start:start + normalized_page_size],
            total=total,
            page=normalized_page,
            pageSize=normalized_page_size,
        )

    def get_workflow(self, workflow_id: str, *, include_runs: bool = False) -> StrategyStudioWorkflowDetailResponse:
        context, workflow = self._find_workflow(workflow_id)
        owner_user_id, tenant_id = (
            self._workflow_store.workflow_owner_scope(workflow.workflow_id)
            if self._workflow_store is not None
            else (context.owner_user_id, context.tenant_id)
        )
        binding = self._binding_store.get_binding(workflow.workflow_id) if self._binding_store is not None else context.binding
        workflow_runs = {}
        if include_runs:
            workflow_runs = self._run_store.list_runs(workflow.workflow_id) if self._run_store is not None else {
                run_id: run
                for run_id, run in context.workflow_runs.items()
                if run.workflow_id == workflow.workflow_id
            }
        return StrategyStudioWorkflowDetailResponse(
            workflow=workflow,
            ownerUserId=owner_user_id,
            tenantId=tenant_id,
            binding=binding,
            workflowRuns=workflow_runs,
            updatedAt=(self._workflow_store.updated_at if self._workflow_store is not None else (self._workflow_store.updated_at if self._workflow_store is not None else None)),
        )

    async def get_workflow_detail(self, workflow_id: str, *, include_runs: bool = False) -> StrategyStudioWorkflowDetailResponse:
        if self._workflow_store is not None:
            workflow, owner_user_id, tenant_id, updated_at = (
                await self._workflow_store.get_workflow_from_repository(workflow_id)
            )
            version_number, version_updated_at = await self._workflow_store.get_current_version_state(workflow_id)
            return StrategyStudioWorkflowDetailResponse(
                workflow=workflow,
                ownerUserId=owner_user_id,
                tenantId=tenant_id,
                binding=(
                    self._binding_store.get_binding(workflow_id)
                    if self._binding_store is not None
                    else StrategyStudioBinding()
                ),
                workflowRuns=(self._run_store.list_runs(workflow_id) if include_runs and self._run_store is not None else {}),
                updatedAt=version_updated_at or updated_at,
                versionNumber=version_number,
                activeVersionNumber=version_number,
                latestVersionNumber=version_number,
                isActiveVersion=True,
                isLatestVersion=True,
            )
        detail = self.get_workflow(workflow_id, include_runs=include_runs)
        return detail

    async def get_workflow_node_config_projection(
        self,
        workflow_id: str,
    ) -> StrategyStudioWorkflowNodeConfigProjectionResponse:
        """Build the node-config projection from the authoritative workflow store.

        Workflow list/detail endpoints already resolve database records
        asynchronously. Reading this projection from the process-local draft
        cache made one page load issue a contradictory 404 for a workflow that
        had just been listed.
        """
        if self._workflow_store is not None:
            workflow, _owner_user_id, _tenant_id, _updated_at = (
                await self._workflow_store.get_workflow_from_repository(workflow_id)
            )
        else:
            workflow = self._get_workflow_draft(workflow_id)
        return StrategyStudioWorkflowNodeConfigProjectionResponse(
            workflowId=workflow.workflow_id,
            nodes=[
                StrategyStudioWorkflowNodeConfigProjection(
                    nodeId=node.node_id,
                    config=dict(node.config),
                )
                for node in workflow.nodes
            ],
        )

    async def get_workflow_version_detail(
        self,
        workflow_id: str,
        version: int,
    ) -> StrategyStudioWorkflowDetailResponse:
        current_detail = await self.get_workflow_detail(workflow_id)
        if self._workflow_store is None:
            if version != 1:
                raise KeyError(workflow_id)
            return current_detail.model_copy(
                update={"version_number": 1, "is_latest_version": True}
            )
        workflow, updated_at = await self._workflow_store.get_workflow_version(workflow_id, version)
        current_version, _ = await self._workflow_store.get_current_version_state(workflow_id)
        return current_detail.model_copy(
            update={
                "workflow": workflow,
                "version_number": version,
                "active_version_number": current_version,
                "latest_version_number": current_version,
                "is_active_version": current_version == version,
                "is_latest_version": current_version == version,
                "updated_at": updated_at,
            }
        )

    async def activate_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> StrategyStudioWorkflowDetailResponse:
        if self._workflow_store is None:
            if version != 1:
                raise KeyError(workflow_id)
            return self.get_workflow(workflow_id).model_copy(
                update={
                    "version_number": 1,
                    "active_version_number": 1,
                    "latest_version_number": 1,
                    "is_active_version": True,
                    "is_latest_version": True,
                }
            )
        workflow, updated_at = await self._workflow_store.activate_workflow_version(workflow_id, version)
        # An unsaved draft belongs to the definition it was created from.  It
        # must not survive a version activation and be applied to another
        # historical version later in this process.
        self._workflow_drafts.pop(workflow_id, None)
        current_detail = self.get_workflow(workflow_id)
        self._emit_audit_event(
            "strategy_studio.workflow_version.activated",
            strategy_id=workflow_id,
            params={"workflow_id": workflow_id, "version": version},
        )
        return current_detail.model_copy(
            update={
                "workflow": workflow,
                "version_number": version,
                "active_version_number": version,
                "latest_version_number": version,
                "is_active_version": True,
                "is_latest_version": True,
                "updated_at": updated_at,
            }
        )

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int = 1,
        page_size: int = 10,
    ) -> StrategyStudioWorkflowVersionListResponse:
        if self._workflow_store is not None:
            await self._workflow_store.get_workflow_from_repository(workflow_id)
        else:
            self._find_workflow(workflow_id)
        if self._workflow_store is None:
            return StrategyStudioWorkflowVersionListResponse(workflowId=workflow_id, page=page, pageSize=page_size, total=0, items=[])
        items, total = await self._workflow_store.list_workflow_versions(
            workflow_id,
            page=page,
            page_size=page_size,
        )
        current_version, _ = await self._workflow_store.get_current_version_state(workflow_id)
        normalized_items = [
            StrategyStudioWorkflowVersionSummary.model_validate(
                {
                    **item,
                    "workflowId": workflow_id,
                    "isActiveVersion": current_version == item.get("version"),
                    "isLatestVersion": current_version == item.get("version"),
                }
            )
            for item in items
        ]
        normalized_items.sort(key=lambda item: (not item.is_active_version, -item.version))
        return StrategyStudioWorkflowVersionListResponse(
            workflowId=workflow_id,
            page=page,
            pageSize=page_size,
            total=total,
            items=normalized_items,
        )

    def get_workflow_binding(self, workflow_id: str) -> StrategyStudioWorkflowDetailResponse:
        return self.get_workflow(workflow_id)

    @staticmethod
    def _workflow_runtime_symbols(workflow: StrategyStudioWorkflowDefinition) -> list[str]:
        symbols = [str(item).strip().upper() for item in workflow.universe_spec.symbols if str(item).strip()]
        if workflow.execution_profile.symbol:
            symbols.insert(0, str(workflow.execution_profile.symbol).strip().upper())
        deduped: list[str] = []
        for symbol in symbols:
            if symbol and symbol not in deduped:
                deduped.append(symbol)
        return deduped

    @staticmethod
    def _workflow_runtime_timeframe(workflow: StrategyStudioWorkflowDefinition) -> str | None:
        return (
            str(workflow.execution_profile.timeframe).strip()
            if workflow.execution_profile.timeframe
            else str(workflow.universe_spec.primary_timeframe).strip()
            if workflow.universe_spec.primary_timeframe
            else None
        )

    @staticmethod
    def _workflow_asset_class(workflow: StrategyStudioWorkflowDefinition) -> str | None:
        metadata_instrument = workflow.metadata.get("instrument") if isinstance(workflow.metadata, Mapping) else None
        return workflow.universe_spec.instrument_type or metadata_instrument

    def _migrate_workflow_runtime_specs(
        self,
        workflow: StrategyStudioWorkflowDefinition,
    ) -> tuple[StrategyStudioWorkflowDefinition, list[str], list[str], bool]:
        migrated = workflow.model_copy(deep=True)
        changed_paths: list[str] = []
        warnings: list[str] = []
        requires_review = False
        symbols = self._workflow_runtime_symbols(migrated)
        timeframe = self._workflow_runtime_timeframe(migrated)
        asset_class = self._workflow_asset_class(migrated)
        strategy_id = str(migrated.metadata.get("strategyId") or migrated.workflow_id) if isinstance(migrated.metadata, Mapping) else migrated.workflow_id

        risk_spec = dict(migrated.runtime_specs.risk_spec or {})
        if risk_spec.get("schemaVersion") != "risk.v2":
            next_risk = build_minimal_risk_management_spec(
                workflow_id=migrated.workflow_id,
                strategy_id=strategy_id,
                symbols=symbols,
                asset_class=asset_class,
            )
            if str(risk_spec.get("type") or "").strip() == "NON_OPTION_RISK_SPEC":
                rules = next_risk["rules"]
                if risk_spec.get("maxRiskPerTrade") is not None:
                    rules["order"].append(
                        {
                            "ruleId": "max_risk_per_trade.legacy",
                            "type": "max_risk_per_trade",
                            "enabled": True,
                            "params": {"maxRiskPerTrade": risk_spec.get("maxRiskPerTrade")},
                        }
                    )
                if risk_spec.get("maxOpenPositions") is not None:
                    for rule in rules["position"]:
                        if str(rule.get("type") or "") == "max_symbol_position":
                            rule["params"]["maxSymbolPosition"] = risk_spec.get("maxOpenPositions")
                            break
                if risk_spec.get("maxDailyLoss") is not None:
                    rules["account"].append(
                        {
                            "ruleId": "daily_max_loss.legacy",
                            "type": "daily_max_loss",
                            "enabled": True,
                            "params": {"maxDailyLoss": risk_spec.get("maxDailyLoss")},
                        }
                    )
                if risk_spec.get("maxTradesPerDay") is not None:
                    rules["preEntry"][0]["params"]["maxTradesPerDay"] = risk_spec.get("maxTradesPerDay")
                warnings.append("Converted legacy NON_OPTION_RISK_SPEC to RiskManagementSpecV2.")
            else:
                warnings.append("Generated Minimal Guardrails riskSpec for SPEC V2 migration.")
                requires_review = True
                if migrated.status == "active":
                    warnings.append("Active workflow migrated with minimal riskSpec; review before saving or deploying.")
            migrated.runtime_specs.risk_spec = next_risk
            changed_paths.append("runtimeSpecs.riskSpec")

        ee_spec = dict(migrated.runtime_specs.ee_spec or {})
        if ee_spec.get("schemaVersion") != "ee.v2":
            templates = ee_spec.get("templates") if isinstance(ee_spec.get("templates"), list) else []
            first_template = templates[0] if templates and isinstance(templates[0], Mapping) else {}
            if (
                str(ee_spec.get("type") or "").strip() == "NON_OPTION_EE_SPEC"
                and str(first_template.get("templateId") or "").strip() == "FIXED_STOP_TAKE_PROFIT"
            ):
                params = first_template.get("params") if isinstance(first_template.get("params"), Mapping) else {}
                next_ee = build_percent_exit_engine_spec(
                    workflow_id=migrated.workflow_id,
                    strategy_id=strategy_id,
                    symbols=symbols,
                    timeframe=timeframe,
                    stop_loss_pct=_coerce_float(params.get("stopLossPct")) or 0.005,
                    take_profit_pct=_coerce_float(params.get("takeProfitPct")) or 0.01,
                )
                warnings.append("Converted legacy FIXED_STOP_TAKE_PROFIT EE spec to strategy-level ExitEngineSpecV2.")
                requires_review = True
            else:
                raise ValueError(
                    "Cannot migrate an unsupported Exit Engine spec automatically. "
                    "Provide an explicit ee.v2 strategyEESpec with supported rules."
                )
            migrated.runtime_specs.ee_spec = next_ee.model_dump(by_alias=True, exclude_none=True, mode="json")
            changed_paths.append("runtimeSpecs.eeSpec")

        if not migrated.runtime_specs.order_spec:
            migrated.runtime_specs.order_spec = build_default_order_spec()
            changed_paths.append("runtimeSpecs.orderSpec")
            warnings.append("Generated draft-safe orderSpec with live orders disabled.")

        if not migrated.simulation_spec:
            migrated.simulation_spec = {"schemaVersion": "simulation.v2", "enabled": False}
            changed_paths.append("simulationSpec")

        migrated.metadata = {
            **(migrated.metadata or {}),
            "strategy_studio_spec_migration": "risk_ee_v2",
            "riskEeMigrationRequiresReview": requires_review,
        }
        return self._normalize_workflow_definition(migrated), changed_paths, warnings, requires_review

    def get_context(self, context_id: str | None = None) -> StrategyStudioWorkflowContextResponse:
        context = self._hydrate_context_strategy_spec(self._workflow_context(context_id))
        return StrategyStudioWorkflowContextResponse(
            context=context,
            updated_at=(self._workflow_store.updated_at if self._workflow_store is not None else None),
        )

    async def ensure_default_trendtracker_workflow(
        self,
        *,
        owner_user_id: str,
        tenant_id: str,
    ) -> tuple[StrategyStudioWorkflowDetailResponse, bool]:
        normalized_user_id = str(owner_user_id or "").strip()
        normalized_tenant_id = str(tenant_id or "").strip()
        if not normalized_user_id or not normalized_tenant_id:
            raise ValueError("owner_user_id and tenant_id are required")
        if normalized_user_id == "guest":
            normalized_user_id = "user_admin"
        if normalized_tenant_id == "public-cloud":
            normalized_tenant_id = "tenant_admin"

        source_workflow = next(
            (
                workflow
                for workflow in default_workflow_definitions()
                if workflow.name == "TrendTracker Strategy Workflow"
            ),
            None,
        )
        if source_workflow is None:
            raise RuntimeError("TrendTracker Strategy Workflow default is not available")
        workflow_records = self._workflow_store.list_owner_records() if self._workflow_store is not None else []
        stored_source_workflow = next(
            (
                candidate
                for candidate, _owner_user_id, _tenant_id, _updated_at in workflow_records
                if candidate.name == "TrendTracker Strategy Workflow"
                and dict(candidate.metadata or {}).get("provisionedDefault") != "trendtracker"
            ),
            None,
        )
        if stored_source_workflow is not None:
            source_workflow = stored_source_workflow

        for candidate, candidate_owner_user_id, candidate_tenant_id, _updated_at in workflow_records:
            metadata = dict(candidate.metadata or {})
            if candidate_owner_user_id != normalized_user_id or candidate_tenant_id != normalized_tenant_id:
                continue
            if (
                metadata.get("provisionedDefault") == "trendtracker"
                or metadata.get("sourceWorkflowId") == source_workflow.workflow_id
                or candidate.name == source_workflow.name
            ):
                return await self.get_workflow_detail(candidate.workflow_id), False

        scope_hash = hashlib.sha1(f"{normalized_tenant_id}:{normalized_user_id}".encode("utf-8")).hexdigest()[:12]
        workflow = source_workflow.model_copy(deep=True)
        workflow.workflow_id = f"wf-default-trendtracker-{scope_hash}"
        workflow.metadata = {
            **dict(source_workflow.metadata or {}),
            "provisionedDefault": "trendtracker",
            "sourceWorkflowId": source_workflow.workflow_id,
            "sourceWorkflowName": source_workflow.name,
            "ownerUserId": normalized_user_id,
            "tenantId": normalized_tenant_id,
        }
        workflow.origin.source_type = "imported"
        detail = await self.save_workflow(
            workflow,
            owner_user_id=normalized_user_id,
            tenant_id=normalized_tenant_id,
            change_note="Provision default TrendTracker workflow",
        )
        self._emit_audit_event(
            "strategy_studio.workflow.default_provisioned",
            strategy_id=workflow.workflow_id,
            params={
                "workflow_id": workflow.workflow_id,
                "owner_user_id": normalized_user_id,
                "tenant_id": normalized_tenant_id,
                "source_workflow_id": source_workflow.workflow_id,
            },
        )
        return detail, True

    async def create_workflow(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        category: str | None = None,
        clone_from_workflow_id: str | None = None,
        owner_user_id: str = "user_admin",
        tenant_id: str = "tenant_admin",
    ) -> StrategyStudioWorkflowDetailResponse:
        template_workflow: StrategyStudioWorkflowDefinition | None = None
        if self._workflow_store is not None:
            if template_workflow is None:
                for candidate, candidate_owner_user_id, candidate_tenant_id, _updated_at in self._workflow_store.list_owner_records():
                    if candidate_owner_user_id == owner_user_id and candidate_tenant_id == tenant_id:
                        template_workflow = candidate
                        break
        base_workflow = (
            template_workflow.model_copy(deep=True)
            if template_workflow is not None
            else StrategyStudioWorkflowDefinition(
                workflowId=f"workflow-{uuid4().hex[:10]}",
                name=name.strip() if isinstance(name, str) and name.strip() else "Untitled Workflow",
            )
        )
        if clone_from_workflow_id:
            _, cloned_workflow = self._find_workflow(clone_from_workflow_id)
            base_workflow = cloned_workflow.model_copy(deep=True)
            base_workflow.workflow_id = f"{base_workflow.workflow_id}-{uuid4().hex[:6]}"
        else:
            base_workflow.workflow_id = f"wf-{uuid4().hex[:10]}"
            base_workflow.nodes = []
            base_workflow.edges = []
            base_workflow.output_node_id = None
            base_workflow.output_contract = StrategyStudioWorkflowOutputContract()
            base_workflow.runtime_specs = StrategyStudioRuntimeSpecs()
            base_workflow.simulation_spec = {}
            base_workflow.layout = {}
            base_workflow.settings = {}
            base_workflow.ui_layout = {}
            base_workflow.origin.source_type = "manual"
        if isinstance(name, str) and name.strip():
            base_workflow.name = name.strip()
        if description is not None:
            base_workflow.description = description.strip() or None
        if isinstance(category, str) and category.strip():
            base_workflow.category = category.strip()
        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(
                base_workflow,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
            )
        self._emit_audit_event(
            "strategy_studio.workflow.created",
            strategy_id=base_workflow.workflow_id,
            params={"workflow_id": base_workflow.workflow_id, "owner_user_id": owner_user_id, "tenant_id": tenant_id},
        )
        return await self.get_workflow_detail(base_workflow.workflow_id)

    @staticmethod
    def _parse_workflow_source_payload(source_text: str) -> Mapping[str, Any]:
        text = str(source_text or "").strip()
        if not text:
            return {"workflowId": f"wf-{uuid4().hex[:10]}", "name": "Untitled Workflow"}

        parse_errors: list[str] = []
        parsers: list[tuple[str, Callable[[str], Any]]]
        if text.startswith(("{", "[")):
            parsers = [("JSON", json.loads), ("YAML", yaml.safe_load)]
        else:
            parsers = [("YAML", yaml.safe_load), ("JSON", json.loads)]

        parsed: Any = None
        for label, parser in parsers:
            try:
                parsed = parser(text)
                break
            except Exception as exc:
                parse_errors.append(f"{label}: {exc}")
        else:
            raise ValueError("Workflow source must be valid JSON or YAML. " + "; ".join(parse_errors))

        if not isinstance(parsed, Mapping):
            raise ValueError("Workflow source must be an object.")
        workflow_payload = parsed.get("workflow") if isinstance(parsed.get("workflow"), Mapping) else parsed
        if not isinstance(workflow_payload, Mapping):
            raise ValueError("workflow must be an object when provided.")
        return workflow_payload

    @classmethod
    def _parse_workflow_source_text(cls, source_text: str) -> StrategyStudioWorkflowDefinition:
        return StrategyStudioWorkflowDefinition.model_validate(dict(cls._parse_workflow_source_payload(source_text)))

    @staticmethod
    def _extract_workflow_source_patch(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
        for key in ("patch", "workflowPatch", "workflow_patch"):
            value = payload.get(key)
            if isinstance(value, Mapping):
                return value
        if isinstance(payload.get("workflow"), Mapping):
            return None
        patch_keys = {
            "nodes",
            "edges",
            "outputNodeId",
            "outputContract",
            "runtimeSpecs",
            "simulationSpec",
            "executionProfile",
            "workflowConfig",
            "universeSpec",
            "dataSubscriptionSpec",
            "metadata",
        }
        return payload if any(key in payload for key in patch_keys) else None

    @classmethod
    def _merge_workflow_source_patch_value(cls, current: Any, patch: Any) -> Any:
        if isinstance(current, Mapping) and isinstance(patch, Mapping):
            merged = copy.deepcopy(dict(current))
            for key, value in patch.items():
                if key == "_delete":
                    continue
                merged[key] = cls._merge_workflow_source_patch_value(merged.get(key), value)
            return merged
        return copy.deepcopy(patch)

    @classmethod
    def _merge_workflow_source_patch_items(
        cls,
        current_items: Any,
        patch_items: Any,
        *,
        identity_keys: tuple[str, ...],
    ) -> list[Any]:
        current = copy.deepcopy(current_items) if isinstance(current_items, list) else []

        def identity(item: Any) -> tuple[str, ...] | None:
            if not isinstance(item, Mapping):
                return None
            values = tuple(str(item.get(key) or "") for key in identity_keys)
            return values if all(values) else None

        positions = {item_id: index for index, item in enumerate(current) if (item_id := identity(item)) is not None}
        deleted: set[int] = set()
        for item_patch in patch_items if isinstance(patch_items, list) else []:
            item_id = identity(item_patch)
            if item_id is None:
                current.append(copy.deepcopy(item_patch))
                continue
            position = positions.get(item_id)
            if bool(item_patch.get("_delete")):
                if position is not None:
                    deleted.add(position)
                continue
            if position is None:
                positions[item_id] = len(current)
                current.append(cls._merge_workflow_source_patch_value({}, item_patch))
            else:
                current[position] = cls._merge_workflow_source_patch_value(current[position], item_patch)
        return [item for index, item in enumerate(current) if index not in deleted]

    @classmethod
    def _apply_workflow_source_patch(
        cls,
        workflow: StrategyStudioWorkflowDefinition,
        patch: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDefinition:
        payload = workflow.model_dump(by_alias=True, mode="json")
        for key, value in patch.items():
            if key in {"workflowId", "workflow_id", "_delete"}:
                continue
            if key == "nodes":
                payload[key] = cls._merge_workflow_source_patch_items(
                    payload.get(key), value, identity_keys=("nodeId",)
                )
            elif key == "edges":
                payload[key] = cls._merge_workflow_source_patch_items(
                    payload.get(key), value, identity_keys=("fromNodeId", "toNodeId", "toInputKey")
                )
            else:
                payload[key] = cls._merge_workflow_source_patch_value(payload.get(key), value)
        return StrategyStudioWorkflowDefinition.model_validate(payload)

    async def create_workflow_from_source(
        self,
        *,
        source_text: str,
        name: str | None = None,
        description: str | None = None,
        category: str | None = None,
        owner_user_id: str = "user_admin",
        tenant_id: str = "tenant_admin",
        change_note: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
        if not str(source_text or "").strip():
            return await self.create_workflow(
                name=name,
                description=description,
                category=category,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
            )
        payload = self._parse_workflow_source_payload(source_text)
        patch = self._extract_workflow_source_patch(payload)
        workflow = StrategyStudioWorkflowDefinition.model_validate(dict(patch or payload))
        workflow.workflow_id = f"wf-{uuid4().hex[:10]}"
        if isinstance(name, str) and name.strip():
            workflow.name = name.strip()
        if description is not None:
            workflow.description = description.strip() or None
        if isinstance(category, str) and category.strip():
            workflow.category = category.strip()
        workflow.origin.source_type = "imported"
        if not workflow.runtime_specs.risk_spec:
            workflow.runtime_specs.risk_spec = self._build_runtime_default_risk_spec(workflow, "minimal_guardrails")
        if not workflow.runtime_specs.ee_spec:
            workflow.runtime_specs.ee_spec = self._build_runtime_default_ee_spec(workflow, "intraday_trend_atr_trailing")
        if not workflow.runtime_specs.order_spec:
            workflow.runtime_specs.order_spec = build_default_order_spec()
        if not workflow.simulation_spec:
            workflow.simulation_spec = {"schemaVersion": "simulation.v2", "enabled": False}
        return await self.save_workflow(
            workflow,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            change_note=change_note or "Create workflow from manual source",
        )

    async def save_workflow_source(
        self,
        workflow_id: str,
        *,
        source_text: str,
        change_note: str | None = None,
    ) -> StrategyStudioWorkflowValidateResponse:
        payload = self._parse_workflow_source_payload(source_text)
        patch = self._extract_workflow_source_patch(payload)
        if isinstance(patch, Mapping):
            workflow = self._apply_workflow_source_patch(self._get_workflow_draft(workflow_id), patch)
        else:
            workflow = StrategyStudioWorkflowDefinition.model_validate(dict(payload))
        if workflow.workflow_id != workflow_id:
            raise ValueError(f"workflowId must stay aligned with the selected workflow: {workflow_id}")
        return self._validate_and_store_workflow_draft(workflow_id, workflow)

    def apply_workflow_spec_editor_draft(
        self,
        workflow_id: str,
        kind: str,
        draft: Mapping[str, Any],
    ) -> StrategyStudioWorkflowValidateResponse:
        workflow = self._get_workflow_draft(workflow_id)
        next_workflow = workflow.model_copy(deep=True)
        if kind == "simulation":
            next_workflow.simulation_spec = dict(draft)
        elif kind in {"risk", "ee", "order"}:
            runtime_specs = next_workflow.runtime_specs.model_copy(deep=True)
            if kind == "risk":
                runtime_specs.risk_spec = self._normalize_workflow_risk_position_limits(next_workflow, draft)
            elif kind == "ee":
                runtime_specs.ee_spec = dict(draft)
            else:
                runtime_specs.order_spec = dict(draft)
            next_workflow.runtime_specs = runtime_specs
        else:
            raise ValueError(f"Unsupported spec editor kind: {kind}")
        return self._validate_and_store_workflow_draft(workflow_id, next_workflow)

    async def get_workflow_spec_editor_draft(
        self,
        workflow_id: str,
        kind: str,
    ) -> dict[str, Any]:
        # Version activation changes the persisted definition.  Never resolve
        # a spec-editor read from the process-local unsaved-draft cache: in a
        # multi-worker deployment that cache can contain a different active
        # version and make one version appear to overwrite another.
        if self._workflow_store is not None:
            workflow, _owner_user_id, _tenant_id, _updated_at = (
                await self._workflow_store.get_workflow_from_repository(workflow_id)
            )
        else:
            workflow = self._get_workflow_draft(workflow_id)
        if kind == "risk":
            spec = self._normalize_workflow_risk_position_limits(workflow, workflow.runtime_specs.risk_spec or {})
            return {key: spec[key] for key in ("schemaVersion", "riskSpecId", "mode", "rules") if key in spec}
        if kind == "ee":
            spec = dict(workflow.runtime_specs.ee_spec or {})
            return {key: spec[key] for key in ("schemaVersion", "eeSpecId", "mode", "strategyEESpec") if key in spec}
        if kind == "order":
            spec = dict(workflow.runtime_specs.order_spec or {})
            return {
                key: spec[key]
                for key in ("id", "type", "defaults", "entry", "exit", "riskGuards", "capabilities", "exitProtection")
                if key in spec
            }
        if kind == "simulation":
            spec = dict(workflow.simulation_spec or {})
            return {
                key: spec[key]
                for key in ("enabled", "templateId", "defaultProfileId", "mode", "enforcementMode", "profiles")
                if key in spec
            }
        raise ValueError(f"Unsupported spec editor kind: {kind}")

    @staticmethod
    def _normalize_workflow_risk_position_limits(
        workflow: StrategyStudioWorkflowDefinition,
        risk_spec: Mapping[str, Any],
    ) -> dict[str, Any]:
        spec = dict(risk_spec)
        rules = dict(spec.get("rules") or {}) if isinstance(spec.get("rules"), Mapping) else {}
        pre_entry_rules = list(rules.get("preEntry") or []) if isinstance(rules.get("preEntry"), list) else []
        has_market_close_rule = any(
            isinstance(rule, Mapping)
            and str(rule.get("type") or rule.get("ruleType") or rule.get("ruleId") or "").strip() == "market_close_protection"
            for rule in pre_entry_rules
        )
        if not has_market_close_rule:
            pre_entry_rules.append(
                {
                    "ruleId": "market_close_protection.default",
                    "type": "market_close_protection",
                    "enabled": False,
                    "params": {
                        "sessions": [],
                        "timezone": "",
                        "marketCloseTime": "",
                        "marketReopenTime": "",
                        "noEntryBeforeCloseMinutes": 60,
                        "forceCloseBeforeCloseMinutes": 30,
                        "forceClosePosition": True,
                    },
                }
            )
        rules["preEntry"] = pre_entry_rules
        position_rules = list(rules.get("position") or []) if isinstance(rules.get("position"), list) else []
        normalized_position_rules: list[Any] = []
        symbol_limit_rule: dict[str, Any] | None = None
        for rule in position_rules:
            if not isinstance(rule, Mapping):
                normalized_position_rules.append(rule)
                continue
            rule_type = str(rule.get("type") or rule.get("ruleType") or "").strip()
            if rule_type == "max_open_positions":
                continue
            next_rule = dict(rule)
            if rule_type == "max_symbol_position" and symbol_limit_rule is None:
                symbol_limit_rule = next_rule
            normalized_position_rules.append(next_rule)
        default_limit = resolve_default_max_symbol_position(
            asset_class=workflow.universe_spec.instrument_type or workflow.workflow_config.asset_family,
            symbols=list(workflow.universe_spec.symbols or []),
        )
        if symbol_limit_rule is None:
            normalized_position_rules.append(
                {
                    "ruleId": "max_symbol_position.default",
                    "type": "max_symbol_position",
                    "enabled": True,
                    "params": {"maxSymbolPosition": default_limit},
                }
            )
        else:
            params = dict(symbol_limit_rule.get("params") or {}) if isinstance(symbol_limit_rule.get("params"), Mapping) else {}
            if params.get("maxSymbolPosition") is None:
                params["maxSymbolPosition"] = default_limit
            symbol_limit_rule["params"] = params
        rules["position"] = normalized_position_rules
        spec["rules"] = rules
        return spec

    def apply_workflow_node_config_patch(
        self,
        workflow_id: str,
        node_id: str,
        *,
        operation: str,
        path: Sequence[str | int],
        key: str | int | None = None,
        value: Any = None,
    ) -> StrategyStudioWorkflowValidateResponse:
        workflow = self._get_workflow_draft(workflow_id)
        next_workflow = workflow.model_copy(deep=True)
        target_node = next((node for node in next_workflow.nodes if node.node_id == node_id), None)
        if target_node is None:
            raise KeyError(node_id)
        parsed_value = self._parse_config_scalar(value)
        config = dict(target_node.config or {})
        if operation == "set":
            target_node.config = self._set_path_value(config, path, parsed_value)
        elif operation == "add":
            add_path = [*path, key] if key is not None else list(path)
            target_node.config = self._set_path_value(config, add_path, parsed_value)
        elif operation == "delete":
            target_node.config = self._delete_path_value(config, path)
        else:
            raise ValueError(f"Unsupported node config operation: {operation}")
        self._sync_market_bars_node_subscription_id(target_node, operation=operation, path=path)
        return self._validate_and_store_workflow_draft(workflow_id, next_workflow, allow_validation_errors=True)

    @staticmethod
    def _sync_market_bars_node_subscription_id(
        node: StrategyStudioWorkflowNode,
        *,
        operation: str,
        path: Sequence[str | int],
    ) -> None:
        """Keep a market-bars node's derived subscription identifier canonical.

        ``subscriptionId`` is derived from the node's symbol and timeframe, so a
        direct config edit must not leave it pointing at the previous stream.
        This runs at the write boundary rather than relying on the Studio client.
        """
        if operation not in {"set", "add"} or node.type not in {"source.market_bars", "input.market_bars"}:
            return
        root_key = str(path[0]) if path else None
        if path and root_key not in {"symbol", "timeframe"}:
            return
        config = node.config
        if not isinstance(config, dict):
            return
        symbol = str(config.get("symbol") or "").strip()
        timeframe = str(config.get("timeframe") or "").strip()
        if symbol and timeframe:
            config["subscriptionId"] = build_subscription_item_id("bars", symbol, timeframe)

    def apply_workflow_designer_patch(
        self,
        workflow_id: str,
        *,
        operation: str,
        node_id: str | None = None,
        node_type: str | None = None,
        position: Mapping[str, float] | None = None,
        positions: Mapping[str, Mapping[str, float]] | None = None,
        from_node_id: str | None = None,
        to_node_id: str | None = None,
        to_input_key: str | None = None,
        from_path: str | None = None,
        edge_index: int | None = None,
    ) -> StrategyStudioWorkflowValidateResponse:
        next_workflow = self._get_workflow_draft(workflow_id)
        if operation == "add_node":
            if not node_type:
                raise ValueError("nodeType is required.")
            definition = self._workflow_engine.get_node_definition(node_type)
            existing_ids = {node.node_id for node in next_workflow.nodes}
            next_node_id = self._build_designer_node_id(node_type, existing_ids)
            required_keys = [
                str(item)
                for item in (definition.config_schema.get("required") or [])
                if isinstance(item, str) and item != "nodeId"
            ]
            next_workflow.nodes.append(
                StrategyStudioWorkflowNode(
                    nodeId=next_node_id,
                    type=definition.node_type,
                    title=definition.title,
                    description=definition.description,
                    enabled=True,
                    config={key: "" for key in required_keys},
                )
            )
            if position is not None:
                self._set_workflow_node_positions(next_workflow, {next_node_id: position})
        elif operation == "delete_node":
            if not node_id:
                raise ValueError("nodeId is required.")
            remaining_nodes = [node for node in next_workflow.nodes if node.node_id != node_id]
            if len(remaining_nodes) == len(next_workflow.nodes):
                raise KeyError(node_id)
            next_workflow.nodes = remaining_nodes
            next_workflow.edges = [
                edge for edge in next_workflow.edges if edge.from_node_id != node_id and edge.to_node_id != node_id
            ]
            if next_workflow.output_node_id == node_id:
                next_workflow.output_node_id = remaining_nodes[-1].node_id if remaining_nodes else None
            self._delete_workflow_node_position(next_workflow, node_id)
        elif operation == "set_node_positions":
            self._set_workflow_node_positions(next_workflow, positions or ({node_id: position} if node_id and position else {}))
        elif operation == "add_edge":
            if not from_node_id or not to_node_id or not to_input_key:
                raise ValueError("fromNodeId, toNodeId and toInputKey are required.")
            if not any(node.node_id == from_node_id for node in next_workflow.nodes):
                raise KeyError(from_node_id)
            if not any(node.node_id == to_node_id for node in next_workflow.nodes):
                raise KeyError(to_node_id)
            duplicate = any(
                edge.from_node_id == from_node_id and edge.to_node_id == to_node_id and edge.to_input_key == to_input_key
                for edge in next_workflow.edges
            )
            if not duplicate:
                next_workflow.edges.append(
                    StrategyStudioWorkflowEdge(
                        fromNodeId=from_node_id,
                        toNodeId=to_node_id,
                        toInputKey=to_input_key,
                        fromPath=from_path or "$",
                    )
                )
        elif operation == "delete_edge":
            if edge_index is None:
                raise ValueError("edgeIndex is required.")
            if edge_index < 0 or edge_index >= len(next_workflow.edges):
                raise KeyError(str(edge_index))
            next_workflow.edges = [edge for index, edge in enumerate(next_workflow.edges) if index != edge_index]
        else:
            raise ValueError(f"Unsupported designer operation: {operation}")
        return self._validate_and_store_workflow_draft(workflow_id, next_workflow, allow_validation_errors=True)

    @staticmethod
    def _build_designer_node_id(node_type: str, existing_ids: set[str]) -> str:
        base = re.sub(r"[^a-z0-9]+", "_", node_type.lower()).strip("_") or "node"
        candidate = base
        index = 2
        while candidate in existing_ids:
            candidate = f"{base}_{index}"
            index += 1
        return candidate

    @staticmethod
    def _set_workflow_node_positions(
        workflow: StrategyStudioWorkflowDefinition,
        positions: Mapping[str, Mapping[str, float]],
    ) -> None:
        if not positions:
            return
        layout = dict(workflow.layout or {})
        current = dict(layout.get("nodePositions") or layout.get("nodes") or {})
        for node_id, position in positions.items():
            x = float(position.get("x", 0))
            y = float(position.get("y", 0))
            current[str(node_id)] = {"x": x, "y": y}
        layout["nodePositions"] = current
        layout["nodes"] = current
        workflow.layout = layout
        workflow.ui_layout = dict(layout)

    @staticmethod
    def _delete_workflow_node_position(workflow: StrategyStudioWorkflowDefinition, node_id: str) -> None:
        layout = dict(workflow.layout or {})
        current = dict(layout.get("nodePositions") or layout.get("nodes") or {})
        current.pop(node_id, None)
        layout["nodePositions"] = current
        layout["nodes"] = current
        workflow.layout = layout
        workflow.ui_layout = dict(layout)

    def _get_workflow_draft(self, workflow_id: str) -> StrategyStudioWorkflowDefinition:
        draft = self._workflow_drafts.get(workflow_id)
        if draft is not None:
            return draft.model_copy(deep=True)
        _, workflow = self._find_workflow(workflow_id)
        self._workflow_drafts[workflow_id] = workflow.model_copy(deep=True)
        return workflow.model_copy(deep=True)

    def _validate_and_store_workflow_draft(
        self,
        workflow_id: str,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        allow_validation_errors: bool = False,
    ) -> StrategyStudioWorkflowValidateResponse:
        workflow.workflow_id = workflow_id
        response = self.validate_workflow(StrategyStudioWorkflowValidateRequest(workflow=workflow, workflowId=workflow_id))
        if allow_validation_errors or (response.ok and not any(item.severity == "error" for item in response.issues)):
            self._workflow_drafts[workflow_id] = response.normalized_workflow.model_copy(deep=True)
        return response

    @staticmethod
    def _parse_config_scalar(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text == "":
            return ""
        lowered = text.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        if lowered == "null":
            return None
        try:
            if text.startswith(("{", "[")):
                return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON config value: {exc}") from exc
        try:
            return int(text) if re.fullmatch(r"[-+]?\d+", text) else float(text)
        except ValueError:
            return value

    @staticmethod
    def _set_path_value(config: Mapping[str, Any], path: Sequence[str | int], value: Any) -> dict[str, Any]:
        if not path:
            if not isinstance(value, Mapping):
                raise ValueError("Root config value must be an object.")
            return dict(value)
        root: Any = dict(config)
        current = root
        for raw_segment in path[:-1]:
            segment: str | int = int(raw_segment) if isinstance(current, list) else str(raw_segment)
            if isinstance(current, list):
                while len(current) <= int(segment):
                    current.append({})
                if not isinstance(current[int(segment)], (dict, list)):
                    current[int(segment)] = {}
                current = current[int(segment)]
            else:
                current = current.setdefault(segment, {})
                if not isinstance(current, (dict, list)):
                    raise ValueError(f"Config path segment is not editable: {segment}")
        leaf = path[-1]
        if isinstance(current, list):
            index = int(leaf)
            while len(current) <= index:
                current.append(None)
            current[index] = value
        else:
            current[str(leaf)] = value
        return root

    @staticmethod
    def _delete_path_value(config: Mapping[str, Any], path: Sequence[str | int]) -> dict[str, Any]:
        if not path:
            return {}
        root: Any = dict(config)
        current = root
        for raw_segment in path[:-1]:
            segment: str | int = int(raw_segment) if isinstance(current, list) else str(raw_segment)
            current = current[int(segment)] if isinstance(current, list) else current.get(segment)
            if not isinstance(current, (dict, list)):
                raise ValueError("Config path does not exist.")
        leaf = path[-1]
        if isinstance(current, list):
            del current[int(leaf)]
        elif isinstance(current, dict):
            current.pop(str(leaf), None)
        return root

    async def create_context(
        self,
        *,
        name: str | None = None,
        strategy_name: str | None = None,
    ) -> StrategyStudioWorkflowContextResponse:
        raise RuntimeError("Strategy Studio context entities have been removed")

    async def select_context(self, context_id: str) -> StrategyStudioWorkflowContextResponse:
        raise RuntimeError("Strategy Studio context entities have been removed")

    async def save_context(
        self,
        context: StrategyStudioWorkflowContext,
    ) -> StrategyStudioWorkflowContextResponse:
        raise RuntimeError("Strategy Studio context entities have been removed")

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        owner_user_id: str = "user_admin",
        tenant_id: str = "tenant_admin",
        change_note: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
        timeframe_issues = self._workflow_timeframe_consistency_issues(workflow)
        blocking_timeframe_issues = [item for item in timeframe_issues if item.severity == "error"]
        if blocking_timeframe_issues:
            message = "; ".join(f"{item.path}: {item.message}" for item in blocking_timeframe_issues)
            raise ValueError(f"workflow validation failed: {message}")
        workflow = self._normalize_workflow_definition(workflow)
        issues = self._workflow_engine.validate(workflow)
        blocking_issues = [item for item in issues if item.severity == "error"]
        if blocking_issues:
            message = "; ".join(item.message for item in blocking_issues)
            raise ValueError(f"workflow validation failed: {message}")
        existing_workflow: StrategyStudioWorkflowDefinition | None = None
        try:
            _, existing_workflow = self._find_workflow(workflow.workflow_id)
        except KeyError:
            existing_workflow = None
        record_version = existing_workflow is None or _workflow_version_payload(existing_workflow) != _workflow_version_payload(workflow)
        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(
                workflow,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                record_version=record_version,
                change_note=change_note,
            )
        self._emit_audit_event(
            "strategy_studio.workflow.saved",
            strategy_id=workflow.workflow_id,
            params={"workflow_id": workflow.workflow_id, "owner_user_id": owner_user_id, "tenant_id": tenant_id},
        )
        return await self.get_workflow_detail(workflow.workflow_id)

    async def save_workflow_draft(
        self,
        workflow_id: str,
        *,
        owner_user_id: str = "user_admin",
        tenant_id: str = "tenant_admin",
        change_note: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
        workflow = self._get_workflow_draft(workflow_id)
        response = await self.save_workflow(
            workflow,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            change_note=change_note,
        )
        self._workflow_drafts.pop(workflow_id, None)
        return response

    async def update_workflow_metadata(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        owner_user_id: str,
        tenant_id: str,
    ) -> StrategyStudioWorkflowDetailResponse:
        existing = self._find_workflow(workflow.workflow_id)[1]
        updated = existing.model_copy(deep=True)
        updated.name = workflow.name
        updated.category = workflow.category
        updated.description = workflow.description
        updated.tags = list(workflow.tags)
        updated.status = workflow.status
        updated.entry_workflow = workflow.entry_workflow
        updated.execution_profile = workflow.execution_profile.model_copy(deep=True)
        updated.workflow_config = workflow.workflow_config.model_copy(deep=True) if workflow.workflow_config is not None else None
        updated.universe_spec = workflow.universe_spec.model_copy(deep=True) if workflow.universe_spec is not None else None
        updated.data_subscription_spec = (
            workflow.data_subscription_spec.model_copy(deep=True)
            if workflow.data_subscription_spec is not None
            else None
        )
        updated.metadata = dict(workflow.metadata or {})
        updated.simulation_spec = dict(workflow.simulation_spec or {})

        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(
                updated,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                record_version=False,
            )

        self._emit_audit_event(
            "strategy_studio.workflow.metadata_saved",
            strategy_id=updated.workflow_id,
            params={"workflow_id": updated.workflow_id},
        )
        return await self.get_workflow_detail(updated.workflow_id)

    async def archive_workflow(
        self,
        workflow_id: str,
        *,
        owner_user_id: str,
        tenant_id: str,
    ) -> StrategyStudioWorkflowDetailResponse:
        workflow = self._find_workflow(workflow_id)[1]
        archived = workflow.model_copy(deep=True)
        archived.status = "archived"
        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(
                archived,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                record_version=False,
            )
        self._emit_audit_event(
            "strategy_studio.workflow.archived",
            strategy_id=workflow_id,
            params={"workflow_id": workflow_id},
        )
        return await self.get_workflow_detail(workflow_id)

    async def update_workflow_runtime_baseline(
        self,
        workflow_id: str,
        runtime_baseline: Mapping[str, Any],
    ) -> StrategyStudioWorkflowDetailResponse:
        workflow = self._find_workflow(workflow_id)[1]
        baseline_payload = dict(runtime_baseline)
        if not isinstance(baseline_payload.get("baseline"), Mapping):
            raise ValueError("runtime baseline payload must include baseline metrics")
        updated = workflow.model_copy(deep=True)
        updated.metadata = {
            **dict(updated.metadata or {}),
            "runtimeBaseline": baseline_payload,
            "runtimeBaselineUpdatedAt": datetime.now(UTC).isoformat(),
        }
        if self._workflow_store is not None:
            owner_user_id, tenant_id = self._workflow_store.workflow_owner_scope(updated.workflow_id)
            await self._workflow_store.save_workflow(
                updated,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                record_version=False,
            )
        self._emit_audit_event(
            "strategy_studio.workflow.runtime_baseline_saved",
            strategy_id=updated.workflow_id,
            params={
                "workflow_id": updated.workflow_id,
                "source_type": baseline_payload.get("sourceType"),
                "source_id": baseline_payload.get("sourceId"),
            },
        )
        return await self.get_workflow_detail(updated.workflow_id)

    async def get_workflow_runtime_baseline(
        self,
        *,
        workflow_id: str,
        context_id: str | None = None,
        version: int | None = None,
    ) -> StrategyStudioRuntimeBaselineResponse:
        if version is not None:
            detail = await self.get_workflow_version_detail(workflow_id, version)
            workflow = detail.workflow
            workflow_version = detail.version_number
        else:
            detail = await self.get_workflow_detail(workflow_id)
            workflow = detail.workflow
            workflow_version = detail.version_number
        metadata = workflow.metadata if isinstance(workflow.metadata, Mapping) else {}
        runtime_baseline = metadata.get("runtimeBaseline")
        return StrategyStudioRuntimeBaselineResponse(
            workflowId=workflow.workflow_id,
            workflowVersion=workflow_version,
            runtimeBaseline=dict(runtime_baseline) if isinstance(runtime_baseline, Mapping) else None,
        )

    async def delete_context(self, context_id: str) -> bool:
        raise RuntimeError("Strategy Studio context entities have been removed")

    async def delete_workflow(self, workflow_id: str) -> bool:
        if self._workflow_store is not None:
            try:
                self._workflow_store.get_workflow(workflow_id)
            except KeyError:
                return False
        workflow_known = self._workflow_store is not None
        if not workflow_known:
            return False
        if self._binding_store is not None:
            await self._binding_store.delete_binding(workflow_id)
        if self._run_store is not None:
            await self._run_store.delete_workflow_runs(workflow_id)
        deleted = False
        if self._workflow_store is not None:
            removed = await self._workflow_store.delete_workflow(workflow_id)
            deleted = deleted or removed
        if deleted:
            self._emit_audit_event(
                "strategy_studio.workflow.deleted",
                strategy_id=workflow_id,
                params={"workflow_id": workflow_id},
            )
        return deleted

    async def update_binding(
        self,
        context_id: str,
        binding: StrategyStudioBinding,
    ) -> StrategyStudioWorkflowContextResponse:
        context = self._workflow_context(context_id)
        workflow = self._resolve_workflow_definition(context=context, workflow_id=None, inline_workflow=None)
        self._ensure_workflow_binding_symbol(workflow)
        binding = binding.model_copy(
            update={
                "template_id": (
                    normalize_strategy_studio_template_id(binding.template_id)
                    or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
                )
            }
        )
        if self._binding_store is not None:
            await self._binding_store.save_binding(workflow.workflow_id, binding)
        context.binding = binding
        saved = await self._save_workflow_context(
            self._hydrate_context_strategy_spec(context)
        )
        self._emit_audit_event(
            "strategy_studio.binding.updated",
            strategy_id=context.context_id,
            params={
                "context_id": context.context_id,
                "bound_strategy_id": binding.strategy_id,
                "online": binding.online,
            },
        )
        return saved

    async def update_workflow_binding(
        self,
        workflow_id: str,
        binding: StrategyStudioBinding,
    ) -> StrategyStudioWorkflowDetailResponse:
        context, workflow = self._find_workflow(workflow_id)
        self._ensure_workflow_binding_symbol(workflow)
        binding = binding.model_copy(
            update={
                "template_id": (
                    normalize_strategy_studio_template_id(binding.template_id)
                    or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
                )
            }
        )
        if self._binding_store is not None:
            await self._binding_store.save_binding(workflow.workflow_id, binding)
        self._emit_audit_event(
            "strategy_studio.binding.updated",
            strategy_id=workflow.workflow_id,
            params={
                "workflow_id": workflow.workflow_id,
                "context_id": context.context_id,
                "bound_strategy_id": binding.strategy_id,
                "online": binding.online,
            },
        )
        return self.get_workflow(workflow.workflow_id)

    def get_blueprint(self) -> StrategyStudioBlueprintResponse:
        return StrategyStudioBlueprintResponse(
            sourcePromptSummary=list(_WORKFLOW_SUMMARY),
            stages=[
                StrategyStudioStageDescriptor(
                    id="screener",
                    title="选标的",
                    objective="先准备股票与期权流量上下文，再由 AI 输出候选标的。",
                    llmModule="strategy_studio_screener",
                    auditStage="strategy_studio.screener",
                    inputs=["IB/market 数据", "候选池", "期权流量快照", "节点配置"],
                    outputs=["候选标的列表", "筛选理由与排序"],
                    timeframeRule="筛选观察窗口要和后续技术面与持仓周期一致。",
                ),
                StrategyStudioStageDescriptor(
                    id="technical",
                    title="技术面分析",
                    objective="先计算技术指标，再由 AI 对候选标的做技术面排序。",
                    llmModule="strategy_studio_technical",
                    auditStage="strategy_studio.technical",
                    inputs=["历史 K 线", "MA/RSI/MACD/Bollinger/ATR", "前序候选结果"],
                    outputs=["排序结果", "技术 thesis 与关键价位"],
                    timeframeRule="分析周期、执行周期和计划持仓天数需要对齐。",
                ),
                StrategyStudioStageDescriptor(
                    id="options",
                    title="定价",
                    objective="先准备标的与期权上下文，再由 AI 输出 entry、TP、SL。",
                    llmModule="strategy_studio_options",
                    auditStage="strategy_studio.options",
                    inputs=["期权链/Greeks/OI/Volume", "标的波动与关键价位", "前序技术结论"],
                    outputs=["定价结果", "entry / target / stop / rationale"],
                    timeframeRule="定价用到的 DTE、分析周期和计划持仓周期必须一致。",
                ),
                StrategyStudioStageDescriptor(
                    id="signal",
                    title="交易信号",
                    objective="将前序分析结果整理成标准化交易信号。",
                    llmModule="strategy_studio_signal",
                    auditStage="strategy_studio.signal",
                    inputs=["最终定价结果", "绑定策略", "数量与模式配置"],
                    outputs=["标准化交易信号", "发布前预览"],
                    timeframeRule="信号只表达 setup，不直接越过 strategy_service 触达 orders。",
                ),
            ],
        )

    def get_node_registry(self) -> StrategyStudioNodeRegistryResponse:
        return StrategyStudioNodeRegistryResponse(
            items=[
                self._to_node_registry_item(definition)
                for definition in self._workflow_engine.list_node_definitions()
            ]
        )

    def get_signal_rule_engine_operators(self) -> StrategyStudioSignalRuleEngineOperatorListResponse:
        unary = {"rising", "falling", "is_true", "is_false"}
        categories = {
            "gt": "comparison",
            "gte": "comparison",
            "lt": "comparison",
            "lte": "comparison",
            "eq": "comparison",
            "neq": "comparison",
            "crosses_above": "cross",
            "crosses_below": "cross",
            "rising": "series",
            "falling": "series",
            "is_true": "boolean",
            "is_false": "boolean",
        }
        descriptions = {
            "gt": "left > right",
            "gte": "left >= right",
            "lt": "left < right",
            "lte": "left <= right",
            "eq": "left == right",
            "neq": "left != right",
            "crosses_above": "left crosses above right using lookback",
            "crosses_below": "left crosses below right using lookback",
            "rising": "left rises versus lookback",
            "falling": "left falls versus lookback",
            "is_true": "left is truthy",
            "is_false": "left is falsey",
        }
        return StrategyStudioSignalRuleEngineOperatorListResponse(
            version=DSL_VERSION,
            items=[
                StrategyStudioSignalRuleEngineOperator(
                    operator=operator,
                    arity="unary" if operator in unary else "binary",
                    category=categories[operator],
                    description=descriptions[operator],
                )
                for operator in sorted(SIGNAL_RULE_ENGINE_DSL_OPERATORS)
            ],
        )

    def get_signal_rule_engine_schema(self) -> StrategyStudioSignalRuleEngineSchemaResponse:
        operator_values = sorted(SIGNAL_RULE_ENGINE_DSL_OPERATORS)
        operand_schema = {
            "oneOf": [
                {
                    "type": "object",
                    "required": ["type", "ref"],
                    "properties": {"type": {"const": "feature"}, "ref": {"type": "string", "minLength": 1}},
                },
                {
                    "type": "object",
                    "required": ["type", "field"],
                    "properties": {"type": {"const": "bar"}, "field": {"type": "string", "minLength": 1}},
                },
                {
                    "type": "object",
                    "required": ["type", "value"],
                    "properties": {"type": {"const": "constant"}, "value": {}},
                },
                {
                    "type": "object",
                    "required": ["type", "ref"],
                    "properties": {"type": {"const": "parameter"}, "ref": {"type": "string", "minLength": 1}},
                },
            ]
        }
        rule_schema = {
            "type": "object",
            "required": ["id", "left", "operator"],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "enabled": {"type": "boolean", "default": True},
                "required": {"type": "boolean", "default": True},
                "side": {"type": "string", "enum": ["long", "short", "both"]},
                "left": operand_schema,
                "operator": {"type": "string", "enum": operator_values},
                "right": operand_schema,
                "lookback": {"type": "integer", "minimum": 1, "default": 1},
                "window": {"type": "integer", "minimum": 1},
                "weight": {"type": "number", "default": 1},
                "reason": {"type": "string"},
            },
        }
        config_schema = {
            "type": "object",
            "required": ["version", "entryRules"],
            "properties": {
                "version": {"type": "string", "const": DSL_VERSION},
                "strategyType": {"type": "string", "description": "Metadata only; ignored by execution."},
                "direction": {"type": "string", "enum": ["long_only", "short_only", "long_short"], "default": "long_short"},
                "combine": {"type": "string", "enum": ["all", "any"], "default": "all"},
                "entryRules": {"type": "array", "items": rule_schema, "minItems": 1},
                "exitRules": {"type": "array", "items": rule_schema},
                "cooldown": {"type": ["object", "null"]},
                "metadata": {"type": "object"},
            },
        }
        return StrategyStudioSignalRuleEngineSchemaResponse(
            version=DSL_VERSION,
            configSchema=config_schema,
            ruleSchema=rule_schema,
            operandSchema=operand_schema,
            operators=operator_values,
        )

    def validate_signal_rule_engine_config(
        self,
        request: StrategyStudioSignalRuleEngineValidateRequest,
    ) -> StrategyStudioSignalRuleEngineValidateResponse:
        available_bar_fields = request.available_bar_fields or [
            "open",
            "high",
            "low",
            "close",
            "volume",
            "timestamp",
            "time",
            "end",
            "start",
        ]
        try:
            compiled = compile_signal_rule_engine_config(
                request.config,
                available_features=set(request.available_features),
                available_bar_fields=set(available_bar_fields),
                node_id=request.node_id,
            )
        except SignalRuleEngineDslError as exc:
            return StrategyStudioSignalRuleEngineValidateResponse(
                ok=False,
                version=str(request.config.get("version") or "") or None,
                issues=[
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=exc.path,
                        message=str(exc),
                        code=exc.code,
                        nodeId=exc.node_id,
                        ruleId=exc.rule_id,
                    )
                ],
            )
        return StrategyStudioSignalRuleEngineValidateResponse(
            ok=True,
            version=DSL_VERSION,
            entryRuleCount=len(compiled.entry_rules),
            exitRuleCount=len(compiled.exit_rules),
        )

    @staticmethod
    def _to_node_registry_item(definition: StrategyStudioNodeDefinition) -> StrategyStudioNodeRegistryItem:
        config_schema = StrategyStudioService._slim_node_config_schema(definition.config_schema)
        config_ui_schema = StrategyStudioService._slim_node_config_ui_schema(definition.ui_schema)
        input_contracts: dict[str, dict[str, Any]] = {}
        for key, contract in definition.input_contracts.items():
            slim_contract: dict[str, Any] = {}
            if contract.get("allowMultiple") is True:
                slim_contract["allowMultiple"] = True
            max_connections = contract.get("maxConnections")
            if isinstance(max_connections, int | float) and max_connections > 1:
                slim_contract["maxConnections"] = max_connections
            if slim_contract:
                input_contracts[key] = slim_contract
        primary_from_path = definition.output_contract.get("primaryFromPath")
        output_contract = (
            {
                "objectType": definition.output_contract.get("objectType"),
                "primaryFromPath": primary_from_path,
            }
            if isinstance(primary_from_path, str) and primary_from_path.strip()
            else {"objectType": definition.output_contract.get("objectType")}
        )
        return StrategyStudioNodeRegistryItem(
            nodeType=definition.node_type,
            title=definition.title,
            category=definition.category,
            description=definition.description,
            status=definition.status,
            inputKeys=definition.input_keys,
            optionalInputKeys=definition.optional_input_keys,
            configSchema=config_schema,
            configUiSchema=config_ui_schema,
            inputContracts=input_contracts,
            outputContract=output_contract,
        )

    @staticmethod
    def _slim_node_config_schema(schema: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = {
            "type",
            "required",
            "properties",
            "items",
            "enum",
            "const",
            "default",
            "minimum",
            "maximum",
            "minLength",
            "maxLength",
            "oneOf",
            "anyOf",
        }

        def slim(value: Any) -> Any:
            if isinstance(value, dict):
                result: dict[str, Any] = {}
                for key, item in value.items():
                    if key not in allowed_keys:
                        continue
                    if key == "required" and isinstance(item, list):
                        result[key] = [entry for entry in item if isinstance(entry, str) and entry.strip()]
                    elif key == "properties" and isinstance(item, dict):
                        result[key] = {
                            str(prop_key): slim(prop_schema)
                            for prop_key, prop_schema in item.items()
                            if isinstance(prop_key, str) and isinstance(prop_schema, dict)
                        }
                    elif key in {"items", "oneOf", "anyOf"}:
                        result[key] = slim(item)
                    elif key in {"enum"} and isinstance(item, list):
                        result[key] = [
                            entry
                            for entry in item
                            if isinstance(entry, str | int | float | bool) or entry is None
                        ]
                    elif key == "const":
                        if isinstance(item, str | int | float | bool) or item is None:
                            result[key] = item
                    elif isinstance(item, str | int | float | bool) or item is None:
                        result[key] = item
                return result
            if isinstance(value, list):
                return [slim(item) for item in value if isinstance(item, dict)]
            return value

        slimmed = slim(schema)
        if not isinstance(slimmed, dict):
            return {"required": []}
        slimmed.setdefault("required", [])
        return slimmed

    @staticmethod
    def _slim_node_config_ui_schema(ui_schema: dict[str, Any]) -> dict[str, Any]:
        fields = ui_schema.get("fields")
        if not isinstance(fields, list):
            return {"fields": []}
        slim_fields: list[dict[str, Any]] = []
        for field in fields:
            if not isinstance(field, dict):
                continue
            name = field.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            slim_field: dict[str, Any] = {"name": name.strip()}
            for key in ("component", "label", "placeholder"):
                value = field.get(key)
                if isinstance(value, str) and value.strip():
                    slim_field[key] = value.strip()
            options = field.get("options")
            if isinstance(options, list):
                slim_field["options"] = [
                    option
                    for option in options
                    if isinstance(option, str | int | float | bool) or option is None
                ]
            slim_fields.append(slim_field)
        return {"fields": slim_fields}

    def _resolve_selected_workflow(
        self,
        context: StrategyStudioWorkflowContext,
    ) -> StrategyStudioWorkflowDefinition:
        selected_id = _coerce_non_empty_str(context.selected_workflow_id)
        for workflow in context.workflow_definitions:
            if (
                selected_id
                and workflow.workflow_id == selected_id
                and workflow.metadata.get("_preferInlineForSpecExport") is True
            ):
                return workflow
        if self._workflow_store is not None:
            if selected_id:
                try:
                    return self._workflow_store.get_workflow(selected_id)
                except KeyError:
                    pass
            workflows = self._workflow_store.list_items()
            if workflows:
                return workflows[0]
        for workflow in context.workflow_definitions:
            if selected_id and workflow.workflow_id == selected_id:
                return workflow
        if context.workflow_definitions:
            return context.workflow_definitions[0]
        return StrategyStudioWorkflowDefinition(
            workflowId=f"wf-{context.context_id}",
            name=context.strategy_name or context.name or context.context_id,
        )

    @staticmethod
    def _migrate_context_runtime_binding(
        context: StrategyStudioWorkflowContext,
    ) -> StrategyStudioWorkflowContext:
        migrated = context.model_copy(deep=True)
        migrated.signal.strategy_template = (
            normalize_strategy_studio_template_id(migrated.signal.strategy_template)
            or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
        )
        migrated.binding.template_id = (
            normalize_strategy_studio_template_id(migrated.binding.template_id)
            or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
        )
        return migrated

    def _strategy_spec_needs_refresh(
        self,
        context: StrategyStudioWorkflowContext,
        spec: StrategySpecDocument | None,
    ) -> bool:
        if spec is None:
            return True
        workflow = self._resolve_selected_workflow(context)
        if spec.metadata.workflow_id != workflow.workflow_id:
            return True
        expected_node_ids = {
            node.node_id
            for node in workflow.nodes
            if node.enabled
        }
        spec_node_ids = {
            node.node_id
            for node in spec.stage_graph_spec.nodes
            if node.enabled
        }
        if expected_node_ids != spec_node_ids:
            return True
        expected_edges = {
            (edge.from_node_id, edge.to_node_id, edge.to_input_key, edge.from_path)
            for edge in workflow.edges
        }
        spec_edges = {
            (edge.from_node_id, edge.to_node_id, edge.to_input_key, edge.from_path)
            for edge in spec.stage_graph_spec.edges
        }
        if expected_edges != spec_edges:
            return True
        expected_output_node = _coerce_non_empty_str(workflow.output_node_id)
        spec_output_node = _coerce_non_empty_str(spec.stage_graph_spec.output_node_id)
        if expected_output_node != spec_output_node:
            return True
        if not self._subscriptions_match_workflow_definition(workflow, spec):
            return True
        if not spec.data_subscription_spec.subscriptions:
            return True
        expected_spec = self._build_strategy_spec(workflow)
        if self._canonical_strategy_spec_refresh_payload(spec) != self._canonical_strategy_spec_refresh_payload(expected_spec):
            return True
        return False

    @staticmethod
    def _canonical_strategy_spec_refresh_payload(spec: StrategySpecDocument) -> str:
        payload = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
        payload.pop("specHash", None)
        metadata = payload.get("metadata")
        if isinstance(metadata, dict):
            metadata.pop("generatedAt", None)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _explicit_subscription_node_types() -> set[str]:
        return {
            "input.market_bars",
            "source.market_bars",
            "source.market_quote",
            "content.news_fetch",
        }

    @classmethod
    def _workflow_uses_explicit_subscription_nodes(
        cls,
        workflow: StrategyStudioWorkflowDefinition,
    ) -> bool:
        explicit_types = cls._explicit_subscription_node_types()
        return any(node.enabled and node.type in explicit_types for node in workflow.nodes)

    @staticmethod
    def _subscription_identity(
        subscription: DataSubscriptionTargetSpec,
    ) -> tuple[str, str, str | None, str | None, bool]:
        return (
            _normalize_symbol(subscription.symbol) or "",
            str(subscription.stream).strip().lower(),
            _coerce_non_empty_str(subscription.timeframe),
            _coerce_non_empty_str(subscription.history_lookback),
            bool(subscription.realtime_required),
        )

    def _subscriptions_match_workflow_definition(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        spec: StrategySpecDocument,
    ) -> bool:
        expected = {
            self._subscription_identity(item)
            for item in self._derive_workflow_subscriptions(workflow)
        }
        actual = {
            self._subscription_identity(item)
            for item in spec.data_subscription_spec.subscriptions
        }
        return expected == actual

    def _derive_workflow_subscriptions(
        self,
        workflow: StrategyStudioWorkflowDefinition,
    ) -> list[DataSubscriptionTargetSpec]:
        subscriptions: list[DataSubscriptionTargetSpec] = []
        seen_subscription_ids: set[str] = set()

        def append_subscription(
            *,
            symbol: str | None,
            stream: str | None,
            timeframe: str | None,
            history_lookback: str | None,
            realtime_required: bool,
            source: str,
            metadata: Mapping[str, Any] | None = None,
        ) -> None:
            normalized_symbol = _normalize_symbol(symbol)
            normalized_stream = _coerce_non_empty_str(stream)
            normalized_timeframe = _coerce_non_empty_str(timeframe)
            if not normalized_symbol or not normalized_stream:
                return
            if normalized_stream == "bars" and not normalized_timeframe:
                return
            if normalized_stream != "bars":
                normalized_timeframe = None
            subscription_id = build_subscription_item_id(
                normalized_stream,
                normalized_symbol,
                normalized_timeframe,
            )
            if subscription_id in seen_subscription_ids:
                return
            seen_subscription_ids.add(subscription_id)
            payload_metadata = {"source": source}
            if metadata:
                payload_metadata.update(dict(metadata))
            subscriptions.append(
                DataSubscriptionTargetSpec(
                    subscriptionId=subscription_id,
                    symbol=normalized_symbol,
                    stream=normalized_stream,
                    timeframe=normalized_timeframe,
                    historyLookback=history_lookback or workflow.execution_profile.duration or "10d",
                    realtimeRequired=bool(realtime_required),
                    metadata=payload_metadata,
                )
            )

        strict_explicit_mode = self._workflow_uses_explicit_subscription_nodes(workflow)
        if strict_explicit_mode:
            for node in workflow.nodes:
                if not node.enabled:
                    continue
                if node.type in {"input.market_bars", "source.market_bars"}:
                    lookback_value = node.config.get("lookbackBars")
                    lookback_hint: str | None = None
                    if lookback_value is not None:
                        try:
                            lookback_hint = f"{int(lookback_value)} bars"
                        except (TypeError, ValueError):
                            lookback_hint = None
                    append_subscription(
                        symbol=node.config.get("symbol") or workflow.execution_profile.symbol,
                        stream="bars",
                        timeframe=node.config.get("timeframe") or workflow.execution_profile.timeframe,
                        history_lookback=_coerce_non_empty_str(node.config.get("historyLookback"))
                        or _coerce_non_empty_str(node.config.get("duration"))
                        or lookback_hint
                        or workflow.execution_profile.duration,
                        realtime_required=bool(node.config.get("realtimeRequired", True)),
                        source=node.node_id,
                    )
                elif node.type == "source.market_quote":
                    append_subscription(
                        symbol=node.config.get("symbol") or workflow.execution_profile.symbol,
                        stream="latest_price",
                        timeframe=None,
                        history_lookback=_coerce_non_empty_str(node.config.get("historyLookback"))
                        or workflow.execution_profile.duration,
                        realtime_required=bool(node.config.get("realtimeRequired", True)),
                        source=node.node_id,
                    )
                elif node.type == "content.news_fetch":
                    append_subscription(
                        symbol=node.config.get("symbol") or workflow.execution_profile.symbol,
                        stream="news",
                        timeframe=None,
                        history_lookback=_coerce_non_empty_str(node.config.get("historyLookback"))
                        or workflow.execution_profile.duration,
                        realtime_required=bool(node.config.get("realtimeRequired", True)),
                        source=node.node_id,
                    )
            return subscriptions

        for target in workflow.execution_profile.subscription_targets:
            append_subscription(
                symbol=target.symbol,
                stream=target.stream,
                timeframe=target.timeframe,
                history_lookback=target.history_lookback,
                realtime_required=target.realtime_required,
                source=str(target.metadata.get("source") or "execution_profile")
                if isinstance(target.metadata, Mapping)
                else "execution_profile",
                metadata=target.metadata,
            )

        for node in workflow.nodes:
            if node.type == "input.market_bars":
                append_subscription(
                    symbol=node.config.get("symbol") or workflow.execution_profile.symbol,
                    stream="bars",
                    timeframe=node.config.get("timeframe") or workflow.execution_profile.timeframe,
                    history_lookback=_coerce_non_empty_str(node.config.get("historyLookback"))
                    or _coerce_non_empty_str(node.config.get("duration"))
                    or workflow.execution_profile.duration,
                    realtime_required=bool(node.config.get("realtimeRequired", True)),
                    source=node.node_id,
                )

        append_subscription(
            symbol=workflow.execution_profile.symbol,
            stream="bars",
            timeframe=workflow.execution_profile.timeframe,
            history_lookback=workflow.execution_profile.duration,
            realtime_required=True,
            source="execution_profile",
        )
        return subscriptions

    @staticmethod
    def _workflow_timeframe_consistency_issues(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> list[StrategyStudioWorkflowValidationIssue]:
        market_sources: list[tuple[str, str]] = []
        primary_sources: list[tuple[str, str]] = []

        def append_source(target: list[tuple[str, str]], path: str, value: Any) -> None:
            normalized = normalize_workflow_timeframe_token(value)
            if normalized:
                target.append((path, normalized))

        for index, node in enumerate(workflow.nodes):
            if not node.enabled:
                continue
            if node.type not in {"source.market_bars", "input.market_bars"}:
                continue
            append_source(
                market_sources,
                f"nodes[{index}].config.timeframe ({node.node_id})",
                node.config.get("timeframe"),
            )
            append_source(
                market_sources,
                f"nodes[{index}].config.interval ({node.node_id})",
                node.config.get("interval"),
            )
        for index, subscription in enumerate(workflow.data_subscription_spec.subscriptions):
            if subscription.stream == "bars":
                key = subscription.subscription_id or index
                append_source(
                    market_sources,
                    f"dataSubscriptionSpec.subscriptions[{key}].timeframe",
                    subscription.timeframe,
                )
        for index, target in enumerate(workflow.execution_profile.subscription_targets):
            if target.stream == "bars":
                key = target.subscription_id or index
                append_source(
                    market_sources,
                    f"executionProfile.subscriptionTargets[{key}].timeframe",
                    target.timeframe,
                )
        append_source(primary_sources, "executionProfile.timeframe", workflow.execution_profile.timeframe)
        append_source(
            primary_sources,
            "universeSpec.primaryTimeframe",
            workflow.universe_spec.primary_timeframe,
        )

        issues: list[StrategyStudioWorkflowValidationIssue] = []
        if not market_sources:
            return issues

        primary = select_smallest_workflow_timeframe([timeframe for _, timeframe in market_sources], default="")
        mismatched_primary_sources = [(path, timeframe) for path, timeframe in primary_sources if timeframe != primary]
        if mismatched_primary_sources:
            detail = ", ".join(f"{path}={timeframe}" for path, timeframe in mismatched_primary_sources)
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="executionProfile.timeframe",
                    message=(
                        f"workflow primary timeframe must match the smallest market bars timeframe {primary}: {detail}"
                    ),
                )
            )
        return issues

    @staticmethod
    def _workflow_primary_market_timeframe(workflow: StrategyStudioWorkflowDefinition) -> str | None:
        candidates: list[str] = []
        for node in workflow.nodes:
            if node.enabled and node.type in {"source.market_bars", "input.market_bars"}:
                for key in ("timeframe", "interval"):
                    normalized = normalize_workflow_timeframe_token(node.config.get(key))
                    if normalized:
                        candidates.append(normalized)
        for item in workflow.data_subscription_spec.subscriptions:
            if item.stream == "bars":
                normalized = normalize_workflow_timeframe_token(item.timeframe)
                if normalized:
                    candidates.append(normalized)
        for item in workflow.execution_profile.subscription_targets:
            if item.stream == "bars":
                normalized = normalize_workflow_timeframe_token(item.timeframe)
                if normalized:
                    candidates.append(normalized)
        unique = list(dict.fromkeys(candidates))
        if unique:
            return select_smallest_workflow_timeframe(unique, default=unique[0])
        return None

    @staticmethod
    def _normalize_symbol_value(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip().upper()

    @classmethod
    def _workflow_primary_market_symbol(cls, workflow: StrategyStudioWorkflowDefinition) -> str | None:
        candidates: list[str] = []
        for node in workflow.nodes:
            if node.enabled and node.type in {"source.market_bars", "input.market_bars"}:
                symbol = cls._normalize_symbol_value(node.config.get("symbol"))
                if symbol:
                    candidates.append(symbol)
        unique = list(dict.fromkeys(candidates))
        if len(unique) == 1:
            return unique[0]
        if len(unique) > 1:
            return None
        for item in workflow.data_subscription_spec.subscriptions:
            if item.stream == "bars":
                symbol = cls._normalize_symbol_value(item.symbol)
                if symbol:
                    candidates.append(symbol)
        for item in workflow.execution_profile.subscription_targets:
            if item.stream == "bars":
                symbol = cls._normalize_symbol_value(item.symbol)
                if symbol:
                    candidates.append(symbol)
        unique = list(dict.fromkeys(candidates))
        return unique[0] if len(unique) == 1 else None

    @staticmethod
    def _sync_mapping_timeframes(value: Any, timeframe: str) -> Any:
        if isinstance(value, list):
            return [StrategyStudioService._sync_mapping_timeframes(item, timeframe) for item in value]
        if not isinstance(value, Mapping):
            return value
        synced: dict[str, Any] = {}
        for key, item in value.items():
            if key in {"timeframe", "monitorTimeframe", "monitor_timeframe", "requiredTimeframe"}:
                synced[str(key)] = timeframe
            else:
                synced[str(key)] = StrategyStudioService._sync_mapping_timeframes(item, timeframe)
        return synced

    @staticmethod
    def _sync_workflow_timeframe_payload(payload: dict[str, Any], timeframe: str) -> None:
        execution_profile = payload.get("executionProfile")
        if isinstance(execution_profile, dict):
            execution_profile["timeframe"] = timeframe
        universe_spec = payload.get("universeSpec")
        if isinstance(universe_spec, dict):
            universe_spec["primaryTimeframe"] = timeframe

        runtime_specs = payload.get("runtimeSpecs")
        if isinstance(runtime_specs, dict):
            for key in ("riskSpec", "eeSpec"):
                if key in runtime_specs:
                    runtime_specs[key] = StrategyStudioService._sync_mapping_timeframes(runtime_specs[key], timeframe)
        simulation_spec = payload.get("simulationSpec")
        if isinstance(simulation_spec, dict):
            payload["simulationSpec"] = StrategyStudioService._sync_mapping_timeframes(simulation_spec, timeframe)

    @staticmethod
    def _sync_workflow_symbol_payload(payload: dict[str, Any], symbol: str) -> None:
        execution_profile = payload.get("executionProfile")
        timeframe = None
        if isinstance(execution_profile, dict):
            execution_profile["symbol"] = symbol
            timeframe = execution_profile.get("timeframe")
            for item in execution_profile.get("subscriptionTargets") or []:
                if isinstance(item, dict) and str(item.get("stream") or "bars") == "bars":
                    item["symbol"] = symbol
                    item_timeframe = item.get("timeframe") or timeframe
                    item["subscriptionId"] = build_subscription_item_id("bars", symbol, item_timeframe)
        universe_spec = payload.get("universeSpec")
        if isinstance(universe_spec, dict):
            universe_spec["symbols"] = [symbol]
        data_subscription_spec = payload.get("dataSubscriptionSpec")
        if isinstance(data_subscription_spec, dict):
            for item in data_subscription_spec.get("subscriptions") or []:
                if isinstance(item, dict) and str(item.get("stream") or "bars") == "bars":
                    item["symbol"] = symbol
                    item_timeframe = item.get("timeframe") or timeframe
                    item["subscriptionId"] = build_subscription_item_id("bars", symbol, item_timeframe)
        for node in payload.get("nodes") or []:
            if not isinstance(node, dict) or str(node.get("type") or "") not in {"source.market_bars", "input.market_bars"}:
                continue
            config = node.get("config")
            if isinstance(config, dict):
                config["symbol"] = symbol

    @staticmethod
    def _normalize_workflow_definition(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> StrategyStudioWorkflowDefinition:
        payload = workflow.model_dump(by_alias=True, mode="json")
        StrategyStudioService._remove_retired_runtime_policy_fields(payload)
        primary_timeframe = StrategyStudioService._workflow_primary_market_timeframe(workflow)
        if primary_timeframe:
            StrategyStudioService._sync_workflow_timeframe_payload(payload, primary_timeframe)
        primary_symbol = StrategyStudioService._workflow_primary_market_symbol(workflow)
        if primary_symbol:
            StrategyStudioService._sync_workflow_symbol_payload(payload, primary_symbol)
        normalize_workflow_payload_timeframes(payload)
        normalize_workflow_derived_feature_expressions(payload)
        StrategyStudioService._normalize_signal_rule_engine_feature_edges(payload)
        normalized = StrategyStudioWorkflowDefinition.model_validate(
            payload
        )
        for edge in normalized.edges:
            edge.from_path = normalize_workflow_edge_from_path(edge.from_path)
        return normalized

    @staticmethod
    def _remove_retired_runtime_policy_fields(payload: dict[str, Any]) -> None:
        """Drop former policy metadata while retaining all executable spec fields.

        These keys previously selected implicit fallback behavior. They no longer
        affect execution and are removed from a normalized draft so the next
        explicit save persists a policy-free workflow. Legacy EE definitions are
        intentionally not converted here: missing strategyEESpec remains a
        validation error.
        """
        runtime_specs = payload.get("runtimeSpecs")
        if not isinstance(runtime_specs, dict):
            return
        for key in ("riskSpec", "eeSpec"):
            spec = runtime_specs.get(key)
            if isinstance(spec, dict):
                spec.pop("fallbackPolicy", None)

    @staticmethod
    def _normalize_signal_rule_engine_feature_edges(workflow: dict[str, Any]) -> None:
        nodes = workflow.get("nodes")
        edges = workflow.get("edges")
        if not isinstance(nodes, list) or not isinstance(edges, list):
            return
        node_by_id: dict[str, dict[str, Any]] = {}
        existing_node_ids: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_id = str(node.get("nodeId") or "").strip()
            if not node_id:
                continue
            node_by_id[node_id] = node
            existing_node_ids.add(node_id)

        def unique_node_id(base: str) -> str:
            normalized = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_") or "features"
            candidate = normalized
            index = 2
            while candidate in existing_node_ids:
                candidate = f"{normalized}_{index}"
                index += 1
            existing_node_ids.add(candidate)
            return candidate

        def edge_key(edge: Mapping[str, Any]) -> tuple[str, str, str, str]:
            return (
                str(edge.get("fromNodeId") or ""),
                str(edge.get("toNodeId") or ""),
                str(edge.get("toInputKey") or ""),
                str(edge.get("fromPath") or "$"),
            )

        normalized_edges: list[Any] = []
        seen_edges: set[tuple[str, str, str, str]] = set()

        def append_edge(edge: dict[str, Any]) -> None:
            key = edge_key(edge)
            if key in seen_edges:
                return
            seen_edges.add(key)
            normalized_edges.append(edge)

        def feature_for_source(source_node_id: str, source_title: str, source_edge_from_path: str) -> str:
            for candidate in edges:
                if not isinstance(candidate, Mapping):
                    continue
                if (
                    str(candidate.get("fromNodeId") or "") == source_node_id
                    and str(candidate.get("toInputKey") or "") == "bars"
                ):
                    target_id = str(candidate.get("toNodeId") or "")
                    target_node = node_by_id.get(target_id)
                    if target_node and target_node.get("type") == "feature.indicator_pack":
                        return target_id
            feature_id = unique_node_id(f"{source_node_id}_features")
            feature_node = {
                "nodeId": feature_id,
                "type": "feature.indicator_pack",
                "title": f"{source_title or source_node_id} Features",
                "enabled": True,
                "config": {},
            }
            nodes.append(feature_node)
            node_by_id[feature_id] = feature_node
            append_edge(
                {
                    "fromNodeId": source_node_id,
                    "toNodeId": feature_id,
                    "toInputKey": "bars",
                    "fromPath": source_edge_from_path or "$.data.bars",
                }
            )
            return feature_id

        changed = False
        for edge in edges:
            if not isinstance(edge, dict):
                normalized_edges.append(edge)
                continue
            target_id = str(edge.get("toNodeId") or "")
            target_node = node_by_id.get(target_id)
            if target_node and target_node.get("type") == "decision.signal_rule_engine" and edge.get("toInputKey") == "bars":
                from_id = str(edge.get("fromNodeId") or "")
                from_node = node_by_id.get(from_id)
                from_type = str((from_node or {}).get("type") or "")
                if from_type == "feature.indicator_pack":
                    replacement = dict(edge)
                    replacement["toInputKey"] = "features"
                    replacement["fromPath"] = "$"
                    append_edge(replacement)
                    changed = True
                    continue
                if from_type in {"source.market_bars", "input.market_bars"}:
                    feature_id = feature_for_source(
                        from_id,
                        str((from_node or {}).get("title") or ""),
                        str(edge.get("fromPath") or "$.data.bars"),
                    )
                    append_edge(
                        {
                            "fromNodeId": feature_id,
                            "toNodeId": target_id,
                            "toInputKey": "features",
                            "fromPath": "$",
                        }
                    )
                    changed = True
                    continue
            append_edge(edge)

        if changed:
            workflow["edges"] = normalized_edges

    def _build_strategy_spec(
        self,
        workflow: StrategyStudioWorkflowDefinition,
    ) -> StrategySpecDocument:
        workflow = self._normalize_workflow_definition(workflow)
        subscriptions = self._derive_workflow_subscriptions(workflow)
        stage_nodes = [
            StageGraphNodeSpec(
                nodeId=node.node_id,
                type=node.type,
                title=node.title,
                enabled=node.enabled,
                inputKeys=[
                    edge.to_input_key for edge in workflow.edges if edge.to_node_id == node.node_id
                ],
                outputObjectType=_node_output_object_type(node.type),
                config=node.config,
            )
            for node in workflow.nodes
        ]
        stage_edges = [
            StageGraphEdgeSpec(
                fromNodeId=edge.from_node_id,
                toNodeId=edge.to_node_id,
                toInputKey=edge.to_input_key,
                fromPath=edge.from_path,
            )
            for edge in workflow.edges
        ]
        risk_management_settings = (
            dict(workflow.runtime_specs.risk_spec)
            if workflow.runtime_specs.risk_spec
            else (
                dict(workflow.settings.get("riskManagement"))
                if isinstance(workflow.settings.get("riskManagement"), Mapping)
                else {}
            )
        )
        risk_management_v2_settings = (
            {
                key: value
                for key, value in risk_management_settings.items()
                if key not in {"strategyRules", "assetRules", "globalRules"}
            }
            if risk_management_settings.get("schemaVersion") == "risk.v2"
            else {}
        )
        exit_engine_settings = (
            dict(workflow.runtime_specs.ee_spec)
            if workflow.runtime_specs.ee_spec
            else {}
        )
        if exit_engine_settings:
            exit_engine_settings = _normalize_exit_engine_settings(
                exit_engine_settings,
                timeframe=workflow.execution_profile.timeframe,
            )
        order_settings = (
            dict(workflow.runtime_specs.order_spec)
            if workflow.runtime_specs.order_spec
            else {}
        )
        simulation_settings = dict(workflow.simulation_spec) if workflow.simulation_spec else {}
        execution_wiring_settings = (
            dict(workflow.runtime_bindings)
            if workflow.runtime_bindings
            else {}
        )
        strategy_spec = StrategySpecDocument(
            metadata=StrategySpecMetadata(
                workflowId=workflow.workflow_id,
                name=workflow.name,
                owner="strategy_studio",
                tags=list(workflow.tags),
                generatedAt=datetime.now(UTC).isoformat(),
            ),
            dataSubscriptionSpec=DataSubscriptionSpec(subscriptions=subscriptions),
            historicalStorageSpec=HistoricalStorageSpec(),
            realtimeCacheSpec=RealtimeCacheSpec(
                rules=[
                    RealtimeCacheRuleSpec(
                        stream="bars",
                        keyTemplate="md:bars:{symbol}:{timeframe}",
                        ttlSeconds=7200,
                        maxItems=2000,
                    ),
                    RealtimeCacheRuleSpec(
                        stream="latest_price",
                        keyTemplate="md:latest_price:{symbol}",
                        ttlSeconds=300,
                    ),
                    RealtimeCacheRuleSpec(
                        stream="dom",
                        keyTemplate="md:dom:{symbol}",
                        ttlSeconds=60,
                        maxItems=200,
                    ),
                ]
            ),
            codeInjectionSpec=CodeInjectionSpec(plugins=[]),
            stageGraphSpec=StageGraphSpec(
                nodes=stage_nodes,
                edges=stage_edges,
                outputNodeId=workflow.output_node_id,
            ),
            riskManagementSpec=RiskManagementSpec(
                **risk_management_v2_settings,
                strategyRules=_normalize_risk_rule_specs(
                    risk_management_settings.get("strategyRules"),
                    default_scope="strategy",
                ),
                assetRules=_normalize_risk_rule_specs(
                    risk_management_settings.get("assetRules"),
                    default_scope="asset",
                ),
                globalRules=_normalize_risk_rule_specs(
                    risk_management_settings.get("globalRules"),
                    default_scope="global",
                ),
            ),
            exitEngineSpec=(
                ExitEngineSpec.model_validate(exit_engine_settings)
                if exit_engine_settings.get("schemaVersion") == "ee.v2"
                else None
            ),
            orderSpec=OrderSpec.model_validate(order_settings) if order_settings else OrderSpec(),
            simulationSpec=SimulationSpec.model_validate(simulation_settings) if simulation_settings else SimulationSpec(),
            executionWiringSpec=ExecutionWiringSpec(
                **(
                    execution_wiring_settings
                    if execution_wiring_settings
                    else {
                        "specDeployTopic": SPEC_CHANNEL_DEFAULTS["spec_deploy"],
                        "riskScoreTopic": SPEC_CHANNEL_DEFAULTS["risk_score"],
                        "exitSignalTopic": SPEC_CHANNEL_DEFAULTS["exit_signal"],
                        "marketDataTopicPrefix": "md",
                        "marketDataCacheKeyPrefix": "md",
                        "barsTopicTemplate": "md.bar.{symbol}.{timeframe}",
                        "tickerTopicTemplate": "md.ticker.{symbol}",
                        "latestPriceTopicTemplate": "md.latest_price.{symbol}",
                        "domTopicTemplate": "md.dom.{symbol}",
                        "barsCacheKeyTemplate": "md:bars:{symbol}:{timeframe}",
                        "tickerCacheKeyTemplate": "md:ticker:{symbol}",
                        "latestPriceCacheKeyTemplate": "md:latest_price:{symbol}",
                        "domCacheKeyTemplate": "md:dom:{symbol}",
                    }
                )
            ),
        )
        strategy_spec.spec_hash = compute_strategy_spec_hash(strategy_spec)
        return strategy_spec

    def _hydrate_context_strategy_spec(
        self,
        context: StrategyStudioWorkflowContext,
    ) -> StrategyStudioWorkflowContext:
        hydrated = self._migrate_context_runtime_binding(context)
        hydrated.workflow_definitions = [
            self._normalize_workflow_definition(item)
            for item in hydrated.workflow_definitions
        ]
        if hydrated.selected_workflow_id is None and hydrated.workflow_definitions:
            hydrated.selected_workflow_id = hydrated.workflow_definitions[0].workflow_id
        selected_workflow = self._resolve_selected_workflow(hydrated)
        strategy_spec = hydrated.strategy_spec
        if self._strategy_spec_needs_refresh(hydrated, strategy_spec):
            strategy_spec = self._build_strategy_spec(selected_workflow)
        strategy_spec.spec_hash = compute_strategy_spec_hash(strategy_spec)
        hydrated.strategy_spec = strategy_spec
        hydrated.strategy_spec_hash = strategy_spec.spec_hash
        hydrated.strategy_spec_updated_at = datetime.now(UTC).isoformat()
        return hydrated

    def _prepare_context_for_strategy_spec(
        self,
        *,
        context: StrategyStudioWorkflowContext | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioWorkflowContext:
        hydrated = self._hydrate_context_strategy_spec(
            self._normalize_context_request(context)
            if context is not None
            else self._workflow_context()
        )
        if workflow_id:
            try:
                self._find_workflow(workflow_id)
                matched = True
            except KeyError:
                matched = False
            if matched and hydrated.selected_workflow_id != workflow_id:
                hydrated.selected_workflow_id = workflow_id
                hydrated = self._hydrate_context_strategy_spec(hydrated)
        return hydrated

    @staticmethod
    def _summarize_runtime_value(value: Any) -> dict[str, Any]:
        if isinstance(value, Mapping):
            keys = sorted(str(key) for key in value.keys())
            preview: dict[str, Any] = {"keys": keys[:12]}
            for field_name in (
                "eventId",
                "bundleId",
                "gateId",
                "signalId",
                "riskId",
                "intentId",
                "exitId",
                "executionId",
                "symbol",
                "timeframe",
                "action",
                "status",
                "accepted",
                "score",
                "reasonCode",
                "reason",
                "ts",
            ):
                if field_name in value and value[field_name] is not None:
                    preview[field_name] = value[field_name]
            trace = value.get("trace")
            if isinstance(trace, Mapping):
                for field_name in ("decisionTraceId", "strategyId", "workflowId", "runId", "nodeId"):
                    if field_name in trace and trace[field_name] is not None:
                        preview[field_name] = trace[field_name]
            metadata = value.get("metadata")
            if isinstance(metadata, Mapping):
                for field_name in (
                    "simRunId",
                    "execPlanId",
                    "executionKind",
                    "intentId",
                    "exitId",
                ):
                    if field_name in metadata and metadata[field_name] is not None:
                        preview[field_name] = metadata[field_name]
            return preview
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            preview: dict[str, Any] = {"kind": "list", "count": len(value)}
            if value and isinstance(value[0], Mapping):
                preview["firstKeys"] = sorted(str(key) for key in value[0].keys())[:12]
            return preview
        if value is None:
            return {}
        return {"value": value}

    @staticmethod
    def _extract_runtime_trace_ids(value: Any) -> tuple[str | None, str | None, str | None]:
        if not isinstance(value, Mapping):
            return None, None, None
        trace = value.get("trace")
        metadata = value.get("metadata")
        decision_trace_id = None
        if isinstance(trace, Mapping):
            decision_trace_id = _coerce_non_empty_str(trace.get("decisionTraceId") or trace.get("decision_trace_id"))
        sim_run_id = None
        exec_plan_id = None
        if isinstance(metadata, Mapping):
            sim_run_id = _coerce_non_empty_str(metadata.get("simRunId") or metadata.get("sim_run_id"))
            exec_plan_id = _coerce_non_empty_str(metadata.get("execPlanId") or metadata.get("exec_plan_id"))
        return decision_trace_id, sim_run_id, exec_plan_id

    def _select_latest_workflow_run(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        workflow_id: str,
    ) -> StrategyStudioWorkflowRunState | None:
        runs = (
            self._run_store.list_runs(workflow_id)
            if self._run_store is not None
            else {
                run_id: run
                for run_id, run in context.workflow_runs.items()
                if run.workflow_id == workflow_id
            }
        )
        if not runs:
            return None
        return max(
            runs.values(),
            key=lambda item: item.finished_at or item.started_at or "",
        )

    def _build_spec_summary(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        spec: StrategySpecDocument,
        context_id: str = "",
    ) -> StrategyStudioSpecSummaryResponse:
        return StrategyStudioSpecSummaryResponse(
            contextId=context_id,
            workflowId=workflow.workflow_id,
            workflowName=workflow.name,
            schemaVersion=spec.metadata.schema_version,
            specHash=spec.spec_hash or compute_strategy_spec_hash(spec),
            generatedAt=spec.metadata.generated_at,
            mappings={
                "selectedWorkflowId": workflow.workflow_id,
                "selectedWorkflowName": workflow.name,
                "workflowNodeCount": len(workflow.nodes),
                "specNodeCount": len(spec.stage_graph_spec.nodes),
                "specEdgeCount": len(spec.stage_graph_spec.edges),
                "workflowToSpecNodeMap": [
                    {
                        "workflowNodeId": node.node_id,
                        "workflowNodeType": node.type,
                        "outputObjectType": _node_output_object_type(node.type),
                    }
                    for node in workflow.nodes
                ],
            },
            subscriptions=[
                StrategyStudioSpecSubscriptionSummary(
                    subscriptionId=item.subscription_id,
                    symbol=item.symbol,
                    stream=item.stream,
                    timeframe=item.timeframe,
                    historyLookback=item.history_lookback,
                    realtimeRequired=item.realtime_required,
                    source=_coerce_non_empty_str(item.metadata.get("source"))
                    if isinstance(item.metadata, Mapping)
                    else None,
                )
                for item in spec.data_subscription_spec.subscriptions
            ],
            nodes=[
                StrategyStudioSpecNodeSummary(
                    nodeId=item.node_id,
                    nodeType=item.type,
                    title=item.title,
                    inputKeys=item.input_keys,
                    outputObjectType=item.output_object_type,
                    enabled=item.enabled,
                )
                for item in spec.stage_graph_spec.nodes
            ],
            mountedRisk=StrategyStudioMountedRiskSummary(
                strategyRuleCount=len(spec.risk_management_spec.strategy_rules),
                assetRuleCount=len(spec.risk_management_spec.asset_rules),
                globalRuleCount=len(spec.risk_management_spec.global_rules),
                strategyRules=[
                    item.model_dump(by_alias=True, mode="json")
                    for item in spec.risk_management_spec.strategy_rules
                ],
                assetRules=[
                    item.model_dump(by_alias=True, mode="json")
                    for item in spec.risk_management_spec.asset_rules
                ],
                globalRules=[
                    item.model_dump(by_alias=True, mode="json")
                    for item in spec.risk_management_spec.global_rules
                ],
            ),
            executionWiring=spec.execution_wiring_spec.model_dump(by_alias=True, mode="json"),
            runtimeSpecs=self._build_runtime_spec_card_summaries(workflow),
        )

    @staticmethod
    def _runtime_card(configured: bool, lines: list[str]) -> StrategyStudioRuntimeSpecCardSummary:
        return StrategyStudioRuntimeSpecCardSummary(
            configured=configured,
            summary=lines if configured else ["Not configured"],
        )

    @staticmethod
    def _mapping(value: Any) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    @classmethod
    def _ee_rule(cls, ee_spec: Mapping[str, Any], layer: str, rule_id: str) -> Mapping[str, Any]:
        strategy = cls._mapping(ee_spec.get("strategyEESpec"))
        layers = cls._mapping(strategy.get("layers"))
        rules = layers.get(layer)
        if not isinstance(rules, list):
            return {}
        for candidate in rules:
            rule = cls._mapping(candidate)
            if str(rule.get("ruleId") or rule.get("id") or "") == rule_id:
                return rule
        return {}

    @staticmethod
    def _format_runtime_value(value: Any, *, suffix: str = "") -> str:
        if value is None or value == "":
            return "—"
        return f"{value}{suffix}"

    @classmethod
    def _build_runtime_spec_card_summaries(
        cls,
        workflow: StrategyStudioWorkflowDefinition,
    ) -> StrategyStudioRuntimeSpecCardSummaries:
        runtime_specs = workflow.runtime_specs
        risk = dict(runtime_specs.risk_spec or {})
        ee = dict(runtime_specs.ee_spec or {})
        order = dict(runtime_specs.order_spec or {})
        simulation = dict(workflow.simulation_spec or {})

        raw_risk_rules = risk.get("rules")
        if isinstance(raw_risk_rules, list):
            risk_rules = raw_risk_rules
        elif isinstance(raw_risk_rules, Mapping):
            risk_rules = [
                rule
                for scoped_rules in raw_risk_rules.values()
                if isinstance(scoped_rules, list)
                for rule in scoped_rules
            ]
        else:
            risk_rules = []
        risk_rule_count = len(risk_rules)
        risk_enabled_count = sum(
            1
            for rule in risk_rules
            if isinstance(rule, Mapping) and rule.get("enabled", True) is not False
        )

        strategy = cls._mapping(ee.get("strategyEESpec"))
        ee_runtime = cls._mapping(strategy.get("runtime"))
        hard_stop_rule = next(
            (
                cls._ee_rule(ee, "risk", rule_id)
                for rule_id in ("hard_stop.fixed_points", "hard_stop.percent", "hard_stop.atr_multiple")
                if cls._ee_rule(ee, "risk", rule_id)
            ),
            {},
        )
        hard_stop = cls._mapping(hard_stop_rule.get("params"))
        hard_stop_mode = str(hard_stop.get("mode") or "")
        hard_stop_unit = str(hard_stop.get("unit") or "")
        hard_stop_value = hard_stop.get("value", hard_stop.get("atrMultiple", hard_stop.get("atr_multiple")))
        if hard_stop_mode == "atr_multiple" or hard_stop_unit == "atr":
            hard_stop_text = f"{cls._format_runtime_value(hard_stop_value)} ATR"
        elif hard_stop_mode == "percent" or hard_stop_unit in {"percent", "pct"}:
            hard_stop_text = f"{cls._format_runtime_value(hard_stop_value)} percent"
        else:
            hard_stop_text = f"{cls._format_runtime_value(hard_stop_value)} {hard_stop_unit or 'points'}"
        trigger = str(hard_stop.get("triggerMode") or "realtime_price")
        hard_stop_trigger = "real-time" if trigger in {"realtime_price", "realtime", "real_time_price"} else trigger
        take_profit = cls._mapping(cls._ee_rule(ee, "profit", "take_profit.rr").get("params"))
        trailing = cls._mapping(cls._ee_rule(ee, "profit", "trailing_stop.atr").get("params"))

        entry = cls._mapping(order.get("entry"))
        exit_config = cls._mapping(order.get("exit"))
        exit_protection = cls._mapping(order.get("exitProtection"))
        profiles = simulation.get("profiles")
        first_profile = next((cls._mapping(item) for item in profiles or [] if isinstance(item, Mapping)), {})

        return StrategyStudioRuntimeSpecCardSummaries(
            risk=cls._runtime_card(
                bool(risk),
                [
                    f"Schema: {cls._format_runtime_value(risk.get('schemaVersion'))}",
                    f"Mode: {cls._format_runtime_value(risk.get('mode'))}",
                    f"Enabled rules: {risk_enabled_count}/{risk_rule_count}",
                    f"Template: {cls._format_runtime_value(risk.get('riskSpecId', risk.get('templateId')))}",
                ],
            ),
            ee=cls._runtime_card(
                bool(ee),
                [
                    f"Schema: {cls._format_runtime_value(ee.get('schemaVersion'))}",
                    f"Mode: {cls._format_runtime_value(ee.get('mode'))}",
                    f"Hard stop: {hard_stop_text} · {hard_stop_trigger}",
                    f"Take profit RR: {cls._format_runtime_value(take_profit.get('rr'))}",
                    f"Trailing ATR: {cls._format_runtime_value(trailing.get('atrMultiple', trailing.get('atr_multiple')))}",
                    f"Timeframe: {cls._format_runtime_value(ee_runtime.get('timeframe'))}",
                ],
            ),
            order=cls._runtime_card(
                bool(order),
                [
                    f"Spec id: {cls._format_runtime_value(order.get('id'))}",
                    f"Entry mode: {cls._format_runtime_value(entry.get('mode'))}",
                    f"Exit mode: {cls._format_runtime_value(exit_config.get('mode'))}",
                    f"Exit protection: {cls._format_runtime_value(exit_protection.get('enabled'))}",
                ],
            ),
            simulation=cls._runtime_card(
                bool(simulation),
                [
                    f"Schema: {cls._format_runtime_value(simulation.get('schemaVersion'))}",
                    f"Enabled: {cls._format_runtime_value(simulation.get('enabled'))}",
                    f"Default profile: {cls._format_runtime_value(simulation.get('defaultProfileId'))}",
                    f"Profile name: {cls._format_runtime_value(first_profile.get('name'))}",
                ],
            ),
        )

    def _validate_strategy_spec_document(
        self,
        spec: StrategySpecDocument,
    ) -> list[StrategyStudioWorkflowValidationIssue]:
        issues: list[StrategyStudioWorkflowValidationIssue] = []
        seen_subscription_ids: set[str] = set()
        for subscription in spec.data_subscription_spec.subscriptions:
            if subscription.subscription_id in seen_subscription_ids:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"dataSubscriptionSpec.subscriptions[{subscription.subscription_id}]",
                        message="duplicate subscriptionId",
                    )
                )
                continue
            seen_subscription_ids.add(subscription.subscription_id)
        if not spec.data_subscription_spec.subscriptions:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="dataSubscriptionSpec.subscriptions",
                    message="strategy spec has no data subscriptions",
                )
            )
        if not spec.stage_graph_spec.nodes:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="stageGraphSpec.nodes",
                    message="strategy spec must define at least one stage node",
                )
            )
        node_ids = {node.node_id for node in spec.stage_graph_spec.nodes}
        for edge in spec.stage_graph_spec.edges:
            if edge.from_node_id not in node_ids or edge.to_node_id not in node_ids:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="stageGraphSpec.edges",
                        message="stage graph edge references unknown node",
                    )
                )
        for issue in validate_strategy_spec_risk_ee(spec):
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity=issue.severity,
                    path=issue.path,
                    message=issue.message,
                )
            )
        return issues

    def validate_strategy_spec(
        self,
        request: StrategyStudioStrategySpecValidateRequest,
    ) -> StrategyStudioStrategySpecValidateResponse:
        source: Literal["inline", "context", "derived"]
        if request.spec is not None:
            spec = request.spec.model_copy(deep=True)
            source = "inline"
        elif request.context is not None and request.context.strategy_spec is not None:
            spec = request.context.strategy_spec.model_copy(deep=True)
            source = "context"
        elif request.context is not None:
            spec = self._build_strategy_spec(self._resolve_selected_workflow(request.context))
            source = "derived"
        else:
            context = self._hydrate_context_strategy_spec(self._workflow_context())
            spec = context.strategy_spec
            source = "derived"
        if spec is None:
            raise ValueError("strategy spec unavailable")
        spec.spec_hash = compute_strategy_spec_hash(spec)
        issues = self._validate_strategy_spec_document(spec)
        return StrategyStudioStrategySpecValidateResponse(
            ok=not any(item.severity == "error" for item in issues),
            source=source,
            specHash=spec.spec_hash,
            schemaVersion=spec.metadata.schema_version,
            issues=issues,
            normalizedSpec=spec,
        )

    def list_spec_templates(self, kind: Literal["risk", "ee"]) -> StrategyStudioSpecTemplateListResponse:
        if kind == "risk":
            items = [
                {
                    "ruleId": rule_id,
                    **({"status": UNIMPLEMENTED_STATUS} if rule_id in UNIMPLEMENTED_RISK_SPEC_SETTINGS else {}),
                }
                for rule_id in sorted(get_risk_rule_registry())
                if rule_id != "max_open_positions"
            ]
            return StrategyStudioSpecTemplateListResponse(kind="risk", items=items)
        items = [
            {
                "templateId": template.template_id,
                "rules": list(template.rules),
                "params": dict(template.params),
                **({"status": UNIMPLEMENTED_STATUS} if template.template_id in UNIMPLEMENTED_EE_SPEC_SETTINGS else {}),
            }
            for template in get_ee_template_registry().values()
        ]
        items.sort(key=lambda item: str(item.get("templateId") or ""))
        return StrategyStudioSpecTemplateListResponse(kind="ee", items=items)

    def local_risk_spec_summary(self, *, symbol: str | None = None) -> dict[str, Any]:
        normalized_symbol = str(symbol or "").strip().upper() or None
        strategy_rules = [
            {
                "ruleId": f"{rule_type}.default",
                "scope": "strategy",
                "symbol": normalized_symbol,
                "enabled": True,
                "ruleType": rule_type,
                **({"status": UNIMPLEMENTED_STATUS} if rule_type in UNIMPLEMENTED_RISK_SPEC_SETTINGS else {}),
                "config": {},
                "notes": "Strategy Studio local SPEC V2 runtime rule contract.",
            }
            for rule_type in sorted(get_risk_rule_registry())
            if rule_type != "max_open_positions"
        ]
        exit_templates = [
            {
                "ruleId": rule_id,
                "scope": "strategy",
                "symbol": normalized_symbol,
                "enabled": True,
                "ruleType": str(metadata.get("type") or rule_id),
                "config": {"layer": metadata.get("layer")},
                "notes": "Strategy Studio local Exit Engine SPEC V2 rule contract.",
            }
            for rule_id, metadata in sorted(get_ee_rule_registry().items())
        ]
        return {
            "specVersion": "strategy-studio-runtime-contract/v2",
            "generatedAt": datetime.now(UTC).isoformat(),
            "symbol": normalized_symbol,
            "strategyRules": strategy_rules,
            "assetRules": [],
            "globalRules": [],
            "exitTemplates": exit_templates,
            "globalSettings": {
                "source": "strategy_studio_local_contract",
                "requiresExternalRiskService": False,
            },
            "globalStatus": {"state": "local_contract"},
            "haltDiagnostics": {},
            "simulationSettings": {
                "source": "strategy_studio_local_contract",
                "requiresExternalSimulationService": False,
            },
            "guardrails": {
                "riskSpecSchemaVersion": "risk.v2",
                "eeSpecSchemaVersion": "ee.v2",
                "orderSpecSchemaVersion": "order.v2",
                "settingStatuses": {
                    "riskSpec": {
                        key: UNIMPLEMENTED_STATUS
                        for key in sorted(UNIMPLEMENTED_RISK_SPEC_SETTINGS)
                    },
                    "eeSpec": {
                        key: UNIMPLEMENTED_STATUS
                        for key in sorted(UNIMPLEMENTED_EE_SPEC_SETTINGS)
                    },
                    "orderSpec": {
                        key: UNIMPLEMENTED_STATUS
                        for key in sorted(UNIMPLEMENTED_ORDER_SPEC_SETTINGS)
                    },
                    "simulationSpec": {
                        key: UNIMPLEMENTED_STATUS
                        for key in sorted(UNIMPLEMENTED_SIMULATION_SPEC_SETTINGS)
                    },
                },
            },
        }

    def local_simulation_templates(self) -> list[dict[str, Any]]:
        return [
            {
                "template_id": "simulation_template.historical_replay",
                "name": "Historical Replay",
                "enabled": True,
                "config": {
                    "description": "Strategy Studio local historical replay profile contract.",
                    "profiles": [
                        {
                            "simulationType": "HISTORICAL_REPLAY",
                            "dataSource": "workflow_subscriptions",
                            "executionModel": "research_safe",
                            "riskModel": {"useRiskSpec": True},
                            "exitEngine": {"useEESpec": True},
                            "orderModel": {"useOrderSpec": True},
                        }
                    ],
                },
            },
            {
                "template_id": "simulation_template.shadow_live",
                "name": "Shadow / Dry Run",
                "enabled": True,
                "status": UNIMPLEMENTED_STATUS,
                "config": {
                    "description": "Strategy Studio local live shadow profile contract without live orders.",
                    "profiles": [
                        {
                            "simulationType": "DRY_RUN_SHADOW",
                            "dataSource": "live_feed_shadow",
                            "executionModel": "paper_only",
                            "riskModel": {"useRiskSpec": True},
                            "exitEngine": {"useEESpec": True},
                            "orderModel": {"useOrderSpec": True, "allowLiveOrders": False},
                        }
                    ],
                },
            },
            {
                "template_id": "simulation_template.counterfactual",
                "name": "Counterfactual",
                "enabled": True,
                "config": {
                    "description": "Strategy Studio local parameter and runtime-spec sensitivity profile contract.",
                    "profiles": [
                        {
                            "simulationType": "COUNTERFACTUAL_BATCH",
                            "dataSource": "historical_replay",
                            "executionModel": "scenario_batch",
                            "riskModel": {"useRiskSpec": True},
                            "exitEngine": {"useEESpec": True},
                            "orderModel": {"useOrderSpec": True},
                        }
                    ],
                },
            },
        ]

    def apply_spec_template(
        self,
        request: StrategyStudioSpecTemplateApplyRequest,
    ) -> StrategyStudioSpecTemplateApplyResponse:
        workflow = request.workflow.model_copy(deep=True) if request.workflow is not None else None
        if workflow is None and request.workflow_id:
            workflow = self._get_workflow_draft(request.workflow_id)
        if workflow is not None and request.workflow_id and workflow.workflow_id != request.workflow_id:
            workflow.workflow_id = request.workflow_id
        if request.kind == "risk":
            spec = self._build_risk_spec_from_template_id(workflow, request.template_id)
        else:
            spec = self._build_ee_spec_from_template_id(workflow, request.template_id)

        validation: StrategyStudioRiskEEValidateResponse | None = None
        if workflow is not None:
            if request.kind == "risk":
                workflow.runtime_specs.risk_spec = spec
            else:
                workflow.runtime_specs.ee_spec = spec
            workflow.runtime_specs.order_spec = build_default_order_spec()
            validation = self.validate_risk_ee_spec(
                StrategyStudioRiskEEValidateRequest(workflow=workflow, workflowId=workflow.workflow_id)
            )
        return StrategyStudioSpecTemplateApplyResponse(
            kind=request.kind,
            templateId=request.template_id,
            spec=spec,
            validation=validation,
        )

    def _build_risk_spec_from_template_id(
        self,
        workflow: StrategyStudioWorkflowDefinition | None,
        template_id: str,
    ) -> dict[str, Any]:
        workflow_id = workflow.workflow_id if workflow is not None else None
        strategy_id = self._workflow_strategy_id(workflow) if workflow is not None else workflow_id
        symbols = self._workflow_runtime_symbols(workflow) if workflow is not None else []
        asset_class = (
            workflow.universe_spec.instrument_type or workflow.workflow_config.asset_family
            if workflow is not None
            else None
        )
        spec = build_minimal_risk_management_spec(
            workflow_id=workflow_id,
            strategy_id=strategy_id,
            symbols=symbols,
            asset_class=asset_class,
        )
        normalized_template_id = template_id.strip()
        if normalized_template_id in {"risk_template.minimal_guardrails", "minimal_guardrails", "risk.minimal_guardrails"}:
            spec["riskSpecId"] = "risk.default.minimal_guardrails" if workflow_id is None else f"risk.{workflow_id}.minimal_guardrails"
            return spec
        if normalized_template_id == "risk_template.trend_guardrails":
            spec["riskSpecId"] = "risk.trend_guardrails" if workflow_id is None else f"risk.{workflow_id}.trend_guardrails"
            spec["rules"]["preEntry"] = [
                *spec["rules"]["preEntry"],
                {
                    "ruleId": "market_data_freshness_gate.default",
                    "type": "market_data_freshness_gate",
                    "enabled": True,
                    "params": {"maxAgeSeconds": 10},
                },
                {
                    "ruleId": "regime_filter_gate.default",
                    "type": "regime_filter_gate",
                    "enabled": True,
                    "params": {"allowedRegimes": ["trend"]},
                },
            ]
            return spec
        if normalized_template_id == "risk_template.position_loss_controls":
            spec["riskSpecId"] = "risk.position_loss_controls" if workflow_id is None else f"risk.{workflow_id}.position_loss_controls"
            spec["rules"]["position"] = [
                *spec["rules"]["position"],
                {
                    "ruleId": "max_unrealized_loss.default",
                    "type": "max_unrealized_loss",
                    "enabled": True,
                    "params": {"maxUnrealizedLoss": 300, "unit": "currency"},
                },
                {
                    "ruleId": "max_position_age.default",
                    "type": "max_position_age",
                    "enabled": True,
                    "params": {"maxHoldingMinutes": 240},
                },
            ]
            return spec
        raise ValueError(f"unknown risk template: {template_id}")

    def _build_ee_spec_from_template_id(
        self,
        workflow: StrategyStudioWorkflowDefinition | None,
        template_id: str,
    ) -> dict[str, Any]:
        workflow_id = workflow.workflow_id if workflow is not None else None
        strategy_id = self._workflow_strategy_id(workflow) if workflow is not None else workflow_id
        symbols = self._workflow_runtime_symbols(workflow) if workflow is not None else []
        timeframe = self._workflow_runtime_timeframe(workflow) if workflow is not None else None
        normalized_template_id = template_id.strip()
        if normalized_template_id in {"ee_template.default_layered", "default_layered"}:
            return build_strategy_exit_engine_spec(
                workflow_id=workflow_id,
                strategy_id=strategy_id,
                symbols=symbols,
                timeframe=timeframe,
            ).model_dump(by_alias=True, exclude_none=True, mode="json")
        if normalized_template_id == "ee_template.intraday_trend_atr_trailing":
            return self._build_intraday_trend_atr_exit_engine_spec(
                workflow_id=workflow_id or "workflow",
                strategy_id=strategy_id or workflow_id or "workflow",
                symbols=symbols,
                timeframe=timeframe,
            )
        registry = get_ee_template_registry()
        template = registry.get(normalized_template_id)
        if template is None:
            raise ValueError(f"unknown EE template: {template_id}")
        params = dict(template.params)
        rules = set(template.rules)
        effective_timeframe = timeframe or str(params.get("timeframe") or "5m")
        risk_rules: list[dict[str, Any]] = []
        profit_rules: list[dict[str, Any]] = []
        state_rules: list[dict[str, Any]] = []
        if "hard_stop.atr_multiple" in rules:
            risk_rules.append(
                {
                    "ruleId": "hard_stop.atr_multiple",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {
                        "mode": "atr_multiple",
                        "value": float(params.get("hardStopAtr") or 2.0),
                        "atrPeriod": int(params.get("atrPeriod") or 14),
                        "unit": "atr",
                        "orderType": "stop_market",
                        "triggerMode": "realtime_price",
                        "orderLink": "broker_side_oco_preferred",
                    },
                }
            )
        elif "hard_stop.fixed_points" in rules:
            risk_rules.append(
                {
                    "ruleId": "hard_stop.fixed_points",
                    "layer": "risk",
                    "type": "hardStop",
                    "enabled": True,
                    "params": {
                        "mode": "fixed_points",
                        "value": float(params.get("hardStopPoints") or 10),
                        "unit": "points",
                        "orderType": "stop_market",
                        "triggerMode": "realtime_price",
                        "orderLink": "broker_side_oco_preferred",
                    },
                }
            )
        if "time_stop.not_profitable" in rules:
            risk_rules.append(
                {
                    "ruleId": "time_stop.not_profitable",
                    "layer": "risk",
                    "type": "timeStop",
                    "enabled": True,
                    "params": {
                        "maxHoldingBars": int(params.get("maxHoldingBars") or 8),
                        "onlyWhenNotProfitable": True,
                        "action": "exit_position",
                        "triggerMode": "bar_count",
                        "monitorTimeframe": effective_timeframe,
                    },
                }
            )
        if "max_unrealized_loss.points" in rules:
            risk_rules.append(
                {
                    "ruleId": "max_unrealized_loss.points",
                    "layer": "risk",
                    "type": "maxUnrealizedLoss",
                    "enabled": True,
                    "params": {"value": float(params.get("maxLossPoints") or 30), "unit": "points", "action": "exit_position"},
                }
            )
        if "stale_data.freeze_or_exit" in rules:
            risk_rules.append(
                {
                    "ruleId": "stale_data.freeze_or_exit",
                    "layer": "risk",
                    "type": "staleDataExit",
                    "enabled": True,
                    "params": {"maxAgeSeconds": int(params.get("maxDataAgeSeconds") or 10), "action": "freeze_or_exit"},
                }
            )
        if "partial_take_profit.rr_ladder" in rules:
            profit_rules.append(
                {
                    "ruleId": "partial_take_profit.rr_ladder",
                    "layer": "profit",
                    "type": "partialTakeProfit",
                    "enabled": True,
                    "params": {
                        "levels": params.get("partialLevels") or [{"atRR": 1.25, "closePercent": 0.33}],
                        "onceOnly": True,
                        "triggerMode": "realtime_price",
                    },
                }
            )
        if "take_profit.rr" in rules:
            profit_rules.append(
                {
                    "ruleId": "take_profit.rr",
                    "layer": "profit",
                    "type": "takeProfit",
                    "enabled": True,
                    "params": {
                        "mode": "risk_reward",
                        "rr": float(params.get("takeProfitRR") or 2.0),
                        "action": "exit_position",
                        "orderType": "limit",
                        "triggerMode": "realtime_price",
                        "orderLink": "broker_side_oco_preferred",
                    },
                }
            )
        if "break_even.after_rr" in rules:
            profit_rules.append(
                {
                    "ruleId": "break_even.after_rr",
                    "layer": "profit",
                    "type": "breakEven",
                    "enabled": True,
                    "params": {
                        "activateAtRR": float(params.get("breakEvenAtRR") or 1.0),
                        "offset": 0,
                        "unit": "points",
                        "onceOnly": True,
                        "triggerMode": "bar_close_confirmed",
                        "monitorTimeframe": effective_timeframe,
                    },
                }
            )
        if "trailing_stop.atr" in rules:
            profit_rules.append(
                {
                    "ruleId": "trailing_stop.atr",
                    "layer": "profit",
                    "type": "trailingStop",
                    "enabled": True,
                    "params": {
                        "activateAtRR": float(params.get("trailActivateAtRR") or 1.5),
                        "atrMultiple": float(params.get("trailAtr") or 2.0),
                        "monotonic": True,
                        "triggerMode": "bar_close_confirmed",
                        "monitorTimeframe": effective_timeframe,
                    },
                }
            )
        if "profit_giveback.percent" in rules:
            profit_rules.append(
                {
                    "ruleId": "profit_giveback.percent",
                    "layer": "profit",
                    "type": "profitGiveback",
                    "enabled": True,
                    "params": {
                        "maxGivebackPercent": float(params.get("maxGivebackPercent") or 45),
                        "minMfeAtrMultiple": float(params.get("minMfeAtrMultiple") or 1.0),
                        "action": "exit_position",
                    },
                }
            )
        if "reverse_signal.reduce_then_close" in rules:
            state_rules.append(
                {
                    "ruleId": "reverse_signal.reduce_then_close",
                    "layer": "state",
                    "type": "reverseSignal",
                    "enabled": True,
                    "params": {
                        "action": "reduce_then_close",
                        "triggerMode": "bar_close_confirmed",
                        "monitorTimeframe": effective_timeframe,
                    },
                }
            )
        if "trend_invalidation.close_confirmed" in rules:
            state_rules.append(
                {
                    "ruleId": "trend_invalidation.close_confirmed",
                    "layer": "state",
                    "type": "trendInvalidation",
                    "enabled": True,
                    "params": {
                        "action": "exit_position",
                        "triggerMode": "bar_close_confirmed",
                        "monitorTimeframe": effective_timeframe,
                    },
                }
            )
        if "emergency_exit.engine_or_order_error" in rules:
            state_rules.append(
                {
                    "ruleId": "emergency_exit.engine_or_order_error",
                    "layer": "state",
                    "type": "emergencyExit",
                    "enabled": True,
                    "params": {"action": "flatten", "triggerMode": "realtime_price"},
                }
            )
        raw = {
            "schemaVersion": "ee.v2",
            "eeSpecId": f"ee.{(strategy_id or workflow_id or 'workflow')}.{normalized_template_id.replace('ee_template.', '')}",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "templateId": normalized_template_id,
                "scope": "strategy_position",
                "target": {
                    "workflowId": workflow_id,
                    "strategyId": strategy_id or workflow_id,
                    "symbols": symbols,
                    "positionScope": "strategy_symbol_position",
                },
                "runtime": {
                    "evaluationFrequency": "on_bar_close",
                    "timeframe": effective_timeframe,
                    "priceSource": "last",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": {"risk": risk_rules, "profit": profit_rules, "state": state_rules},
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
        return ExitEngineSpec.model_validate(raw).model_dump(by_alias=True, exclude_none=True, mode="json")

    def _spec_from_runtime_request(
        self,
        request: StrategyStudioRiskEEValidateRequest | StrategyStudioEffectiveRuntimePreviewRequest,
    ) -> StrategySpecDocument:
        if request.spec is not None:
            spec = request.spec.model_copy(deep=True)
            spec.spec_hash = compute_strategy_spec_hash(spec)
            return spec
        if request.workflow is not None:
            workflow = request.workflow.model_copy(deep=True)
            workflow.metadata = {
                **(workflow.metadata or {}),
                "_preferInlineForSpecExport": True,
            }
            spec = self._build_strategy_spec(workflow)
            spec.spec_hash = compute_strategy_spec_hash(spec)
            return spec
        context = self._prepare_context_for_strategy_spec(
            context=request.context,
            workflow_id=request.workflow_id,
        )
        spec = context.strategy_spec
        if spec is None:
            raise ValueError("strategy spec unavailable")
        spec.spec_hash = compute_strategy_spec_hash(spec)
        return spec

    def validate_risk_ee_spec(
        self,
        request: StrategyStudioRiskEEValidateRequest,
    ) -> StrategyStudioRiskEEValidateResponse:
        spec = self._spec_from_runtime_request(request)
        issues = [
            StrategyStudioWorkflowValidationIssue(
                severity=issue.severity,
                path=issue.path,
                message=issue.message,
            )
            for issue in validate_strategy_spec_risk_ee(spec)
        ]
        return StrategyStudioRiskEEValidateResponse(
            ok=not any(item.severity == "error" for item in issues),
            issues=issues,
            normalizedSpec=spec,
        )

    def apply_runtime_defaults(
        self,
        request: StrategyStudioRuntimeDefaultsApplyRequest,
    ) -> StrategyStudioRuntimeDefaultsApplyResponse:
        workflow = request.workflow.model_copy(deep=True)
        if request.workflow_id and workflow.workflow_id != request.workflow_id:
            workflow.workflow_id = request.workflow_id
        timeframe_issues = self._workflow_timeframe_consistency_issues(workflow)
        if any(item.severity == "error" for item in timeframe_issues):
            spec = self._spec_from_runtime_request(
                StrategyStudioRiskEEValidateRequest(workflow=workflow, workflowId=workflow.workflow_id)
            )
            return StrategyStudioRuntimeDefaultsApplyResponse(
                workflow=workflow,
                validation=StrategyStudioRiskEEValidateResponse(ok=False, issues=timeframe_issues, normalizedSpec=spec),
            )
        workflow = self._normalize_workflow_definition(workflow)
        workflow.runtime_specs.risk_spec = self._build_runtime_default_risk_spec(workflow, request.risk_mode)
        workflow.runtime_specs.ee_spec = self._build_runtime_default_ee_spec(workflow, request.ee_mode)
        workflow.runtime_specs.order_spec = build_default_order_spec()
        validation = self.validate_risk_ee_spec(
            StrategyStudioRiskEEValidateRequest(workflow=workflow, workflowId=workflow.workflow_id)
        )
        return StrategyStudioRuntimeDefaultsApplyResponse(workflow=workflow, validation=validation)

    def _workflow_runtime_symbols(self, workflow: StrategyStudioWorkflowDefinition) -> list[str]:
        candidates: list[str] = []
        if workflow.execution_profile.symbol:
            candidates.append(workflow.execution_profile.symbol)
        candidates.extend(workflow.universe_spec.symbols)
        candidates.extend(item.symbol for item in workflow.execution_profile.subscription_targets)
        candidates.extend(item.symbol for item in workflow.data_subscription_spec.subscriptions)
        symbols = [str(item).strip().upper() for item in candidates if str(item).strip()]
        return list(dict.fromkeys(symbols))

    def _workflow_runtime_timeframe(self, workflow: StrategyStudioWorkflowDefinition) -> str | None:
        for value in (
            workflow.execution_profile.timeframe,
            workflow.universe_spec.primary_timeframe,
            *(item.timeframe for item in workflow.execution_profile.subscription_targets),
            *(item.timeframe for item in workflow.data_subscription_spec.subscriptions),
        ):
            if value and str(value).strip():
                return str(value).strip()
        return None

    def _workflow_strategy_id(self, workflow: StrategyStudioWorkflowDefinition) -> str:
        raw = workflow.metadata.get("strategyId") if isinstance(workflow.metadata, Mapping) else None
        return str(raw or workflow.workflow_id)

    def _build_runtime_default_risk_spec(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        risk_mode: Literal["minimal_guardrails"],
    ) -> dict[str, Any]:
        risk_spec = build_minimal_risk_management_spec(
            workflow_id=workflow.workflow_id,
            strategy_id=self._workflow_strategy_id(workflow),
            symbols=self._workflow_runtime_symbols(workflow),
            asset_class=workflow.universe_spec.instrument_type or workflow.workflow_config.asset_family,
        )
        return risk_spec

    def _build_runtime_default_ee_spec(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        ee_mode: Literal["intraday_trend_atr_trailing", "layered_v2"],
    ) -> dict[str, Any]:
        symbols = self._workflow_runtime_symbols(workflow)
        timeframe = self._workflow_runtime_timeframe(workflow)
        strategy_id = self._workflow_strategy_id(workflow)
        if ee_mode == "layered_v2":
            return build_strategy_exit_engine_spec(
                workflow_id=workflow.workflow_id,
                strategy_id=strategy_id,
                symbols=symbols,
                timeframe=timeframe,
            ).model_dump(by_alias=True, exclude_none=True, mode="json")
        return self._build_intraday_trend_atr_exit_engine_spec(
            workflow_id=workflow.workflow_id,
            strategy_id=strategy_id,
            symbols=symbols,
            timeframe=timeframe,
        )

    def _build_intraday_trend_atr_exit_engine_spec(
        self,
        *,
        workflow_id: str,
        strategy_id: str,
        symbols: list[str],
        timeframe: str | None,
    ) -> dict[str, Any]:
        raw = {
            "schemaVersion": "ee.v2",
            "eeSpecId": f"ee.{workflow_id}.intraday_trend_atr_trailing",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "templateId": "ee_template.intraday_trend_atr_trailing",
                "scope": "strategy_position",
                "target": {
                    "workflowId": workflow_id,
                    "strategyId": strategy_id,
                    "symbols": symbols,
                    "positionScope": "strategy_symbol_position",
                },
                "runtime": {
                    "evaluationFrequency": "on_bar_close",
                    "timeframe": timeframe,
                    "priceSource": "last",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.atr_multiple",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {
                                "mode": "atr_multiple",
                                "value": 2.0,
                                "atrPeriod": 14,
                                "unit": "atr",
                                "orderType": "stop_market",
                                "triggerMode": "realtime_price",
                                "orderLink": "broker_side_oco_preferred",
                            },
                        },
                        {
                            "ruleId": "stale_data.freeze_or_exit",
                            "layer": "risk",
                            "type": "staleDataExit",
                            "enabled": True,
                            "params": {"maxAgeSeconds": 10, "action": "freeze_or_exit"},
                        },
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.rr",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {
                                "mode": "risk_reward",
                                "rr": 2.0,
                                "action": "exit_position",
                                "orderType": "limit",
                                "triggerMode": "realtime_price",
                                "orderLink": "broker_side_oco_preferred",
                            },
                        },
                        {
                            "ruleId": "break_even.after_rr",
                            "layer": "profit",
                            "type": "breakEven",
                            "enabled": True,
                            "params": {
                                "activateAtRR": 1.0,
                                "offset": 0,
                                "unit": "points",
                                "onceOnly": True,
                                "triggerMode": "bar_close_confirmed",
                                "monitorTimeframe": timeframe,
                            },
                        },
                        {
                            "ruleId": "trailing_stop.atr",
                            "layer": "profit",
                            "type": "trailingStop",
                            "enabled": True,
                            "params": {
                                "activateAtRR": 1.5,
                                "atrMultiple": 2.0,
                                "monotonic": True,
                                "triggerMode": "bar_close_confirmed",
                                "monitorTimeframe": timeframe,
                            },
                        },
                        {
                            "ruleId": "profit_giveback.percent",
                            "layer": "profit",
                            "type": "profitGiveback",
                            "enabled": True,
                            "params": {
                                "maxGivebackPercent": 45,
                                "minMfeAtrMultiple": 1.0,
                                "action": "exit_position",
                            },
                        },
                    ],
                    "state": [],
                },
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
        return ExitEngineSpec.model_validate(raw).model_dump(by_alias=True, exclude_none=True, mode="json")

    def preview_effective_runtime(
        self,
        request: StrategyStudioEffectiveRuntimePreviewRequest,
    ) -> StrategyStudioEffectiveRuntimePreviewResponse:
        spec = self._spec_from_runtime_request(request)
        issues = self._validate_strategy_spec_document(spec)
        return StrategyStudioEffectiveRuntimePreviewResponse(
            specHash=spec.spec_hash or compute_strategy_spec_hash(spec),
            riskManagementSpec=spec.risk_management_spec.model_dump(by_alias=True, exclude_none=True, mode="json"),
            exitEngineSpec=(
                spec.exit_engine_spec.model_dump(by_alias=True, exclude_none=True, mode="json")
                if spec.exit_engine_spec is not None
                else None
            ),
            orderSpec=spec.order_spec.model_dump(by_alias=True, exclude_none=True, mode="json"),
            simulationSpec=spec.simulation_spec.model_dump(by_alias=True, exclude_none=True, mode="json"),
            issues=issues,
        )

    def preview_ee_calculations(
        self,
        request: StrategyStudioEECalculationPreviewRequest,
    ) -> StrategyStudioEECalculationPreviewResponse:
        """Explain price distances directly from the EE spec without market-data I/O."""
        _, stored_workflow = self._find_workflow(request.workflow_id)
        workflow = stored_workflow.model_copy(deep=True)
        workflow.runtime_specs.ee_spec = dict(request.ee_spec)
        spec = self._build_strategy_spec(workflow)
        ee_spec = spec.exit_engine_spec
        if ee_spec is None or ee_spec.strategy_ee_spec is None:
            return StrategyStudioEECalculationPreviewResponse(
                available=False, issues=["Exit Engine strategyEESpec is required."],
            )
        strategy = ee_spec.strategy_ee_spec
        target = strategy.target if isinstance(strategy.target, Mapping) else {}
        target_symbols = target.get("symbols") if isinstance(target.get("symbols"), list) else []
        symbol = (
            next(iter(target_symbols), None)
            or workflow.execution_profile.symbol
            or next(iter(workflow.universe_spec.symbols), None)
        )
        timeframe = (
            strategy.runtime.timeframe
            or workflow.execution_profile.timeframe
            or workflow.universe_spec.primary_timeframe
        )
        if not symbol or not timeframe:
            return StrategyStudioEECalculationPreviewResponse(
                available=False, issues=["Workflow symbol and runtime timeframe are required."],
            )
        risk_rules = {rule.rule_id: rule for rule in strategy.layers.risk if rule.enabled}
        profit_rules = {rule.rule_id: rule for rule in strategy.layers.profit if rule.enabled}
        hard_stop_rule = next((rule for rule_id, rule in risk_rules.items() if rule_id.startswith("hard_stop.")), None)
        if hard_stop_rule is None:
            return StrategyStudioEECalculationPreviewResponse(
                available=False, issues=["An enabled hard-stop rule is required to define 1R."],
            )
        params = hard_stop_rule.params
        mode = str(params.get("mode") or "").strip().lower()
        trailing_rule = profit_rules.get("trailing_stop.atr")
        value = _coerce_float(
            params.get("value")
            or params.get("atrMultiplier")
            or params.get("atrMultiple")
            or params.get("multiplier")
        )
        if hard_stop_rule.rule_id == "hard_stop.atr_multiple" or mode == "atr_multiple":
            risk_distance = float(value or 0.0)
            unit = "atr"
        elif hard_stop_rule.rule_id == "hard_stop.percent" or mode == "percent":
            risk_distance = float(value or 0.0)
            unit = "percent"
        else:
            risk_distance = float(value or 0.0)
            unit = "points"
        if risk_distance <= 0:
            return StrategyStudioEECalculationPreviewResponse(
                available=False, issues=["Hard-stop distance must be positive."]
            )

        def distance_payload(distance: float, *, distance_unit: str = unit) -> dict[str, Any]:
            return {
                "points": distance if distance_unit == "points" else None,
                "percentOfEntry": distance * 100 if distance_unit == "percent" else None,
                "atrMultiple": distance if distance_unit == "atr" else None,
            }

        hard_stop = {
            "ruleId": hard_stop_rule.rule_id,
            "configuredUnit": unit,
            "distance": distance_payload(risk_distance),
        }
        take_profit = None
        rule = profit_rules.get("take_profit.rr")
        if rule is not None:
            rr = _coerce_float(rule.params.get("rr")) or 0.0
            if rr > 0:
                distance = risk_distance * rr
                take_profit = {"rr": rr, "distance": distance_payload(distance)}
        trailing = None
        rule = trailing_rule
        if rule is not None:
            activate_rr = _coerce_float(rule.params.get("activateAtRR")) or 0.0
            multiplier = _coerce_float(rule.params.get("atrMultiple") or rule.params.get("atrMultiplier")) or 0.0
            if activate_rr > 0 and multiplier > 0:
                activation_distance = risk_distance * activate_rr
                trailing = {
                    "activateAtRR": activate_rr,
                    "activationFromEntry": {"distance": distance_payload(activation_distance)},
                    "fromLatestPrice": {
                        "trailingStopDistance": distance_payload(multiplier, distance_unit="atr"),
                        "trailingTakeProfitDistance": distance_payload(multiplier, distance_unit="atr"),
                    },
                }
        return StrategyStudioEECalculationPreviewResponse(
            available=True,
            runtime={"symbol": str(symbol).strip().upper(), "timeframe": str(timeframe).strip()},
            hardStop=hard_stop,
            takeProfitRR=take_profit,
            trailingATR=trailing,
            issues=[],
        )

    async def migrate_workflow_spec_v2(
        self,
        workflow_id: str,
        request: StrategyStudioSpecMigrationRequest,
        *,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> StrategyStudioSpecMigrationResponse:
        context, workflow = self._find_workflow(workflow_id)
        before_spec = self._build_strategy_spec(workflow)
        migrated, changed_paths, warnings, requires_review = self._migrate_workflow_runtime_specs(workflow)
        after_spec = self._build_strategy_spec(migrated)
        applied = False
        if request.apply and changed_paths:
            if not owner_user_id or not tenant_id:
                raise ValueError("cloud user scope is required to save workflow migration")
            await self.save_workflow(
                migrated,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
            )
            applied = True
        return StrategyStudioSpecMigrationResponse(
            migrationId=f"risk-ee-v2-{uuid4().hex[:12]}",
            sourceVersion=str(workflow.metadata.get("strategy_studio_spec_migration") or "legacy") if isinstance(workflow.metadata, Mapping) else "legacy",
            targetVersion="risk_ee_v2",
            changedPaths=changed_paths,
            warnings=warnings,
            requiresReview=requires_review,
            beforeSpecHash=before_spec.spec_hash,
            afterSpecHash=after_spec.spec_hash,
            workflow=migrated,
            applied=applied,
        )

    def get_strategy_spec_document(
        self,
        *,
        context_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategySpecDocument:
        if workflow_id:
            _, workflow = self._find_workflow(workflow_id)
            return self._build_strategy_spec(workflow)
        context = self._prepare_context_for_strategy_spec(
            context=self._workflow_context(context_id),
            workflow_id=workflow_id,
        )
        if context.strategy_spec is None:
            raise ValueError("strategy spec unavailable")
        return context.strategy_spec

    async def get_strategy_spec_document_for_version(
        self,
        *,
        context_id: str | None = None,
        workflow_id: str,
        version: int,
    ) -> StrategySpecDocument:
        version_detail = await self.get_workflow_version_detail(workflow_id, version)
        return self._build_strategy_spec(version_detail.workflow)

    def get_strategy_spec_summary(
        self,
        *,
        context_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioSpecSummaryResponse:
        if workflow_id:
            context, workflow = self._find_workflow(workflow_id)
            spec = self._build_strategy_spec(workflow)
            return self._build_spec_summary(
                workflow=workflow,
                spec=spec,
                context_id=context.context_id,
            )
        context = self._prepare_context_for_strategy_spec(
            context=self._workflow_context(context_id),
            workflow_id=workflow_id,
        )
        workflow = self._resolve_selected_workflow(context)
        if context.strategy_spec is None:
            raise ValueError("strategy spec unavailable")
        return self._build_spec_summary(
            workflow=workflow,
            spec=context.strategy_spec,
            context_id=context.context_id,
        )

    async def get_strategy_spec_summary_for_workflow(
        self,
        *,
        workflow_id: str,
    ) -> StrategyStudioSpecSummaryResponse:
        detail = await self.get_workflow_detail(workflow_id)
        spec = self._build_strategy_spec(detail.workflow)
        return self._build_spec_summary(
            workflow=detail.workflow,
            spec=spec,
            context_id=f"user-workflows-{detail.owner_user_id}",
        )

    async def get_strategy_spec_summary_for_version(
        self,
        *,
        context_id: str | None = None,
        workflow_id: str,
        version: int,
    ) -> StrategyStudioSpecSummaryResponse:
        context, _ = self._find_workflow(workflow_id)
        version_detail = await self.get_workflow_version_detail(workflow_id, version)
        spec = self._build_strategy_spec(version_detail.workflow)
        return self._build_spec_summary(
            workflow=version_detail.workflow,
            spec=spec,
            context_id=context.context_id,
        )

    def list_spec_deployments(
        self,
        *,
        context_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioSpecDeploymentListResponse:
        contexts = (
            [self._workflow_context(context_id)]
            if context_id
            else self._workflow_contexts()
        )
        items = [
            deployment
            for context in contexts
            for deployment in context.spec_deployments
            if (not workflow_id or deployment.workflow_id == workflow_id)
            and (not context_id or deployment.context_id == context.context_id)
        ]
        items.sort(
            key=lambda item: (
                item.deployed_at,
                item.deploy_version,
                item.deployment_id,
            ),
            reverse=True,
        )
        return StrategyStudioSpecDeploymentListResponse(items=items)

    def validate_workflow(
        self,
        request: StrategyStudioWorkflowValidateRequest,
    ) -> StrategyStudioWorkflowValidateResponse:
        if request.workflow is None and request.context is None and request.workflow_id in self._workflow_drafts:
            workflow = self._workflow_drafts[request.workflow_id].model_copy(deep=True)
        else:
            workflow = self._resolve_workflow_definition(
                context=request.context,
                workflow_id=request.workflow_id,
                inline_workflow=request.workflow,
            )
        workflow = self._normalize_workflow_definition(workflow)
        issues = [
            *self._workflow_timeframe_consistency_issues(workflow),
            *self._workflow_engine.validate(workflow),
        ]
        is_dirty = False
        try:
            _, stored_workflow = self._find_workflow(workflow.workflow_id)
            is_dirty = _workflow_version_payload(stored_workflow) != _workflow_version_payload(workflow)
        except KeyError:
            is_dirty = True
        return StrategyStudioWorkflowValidateResponse(
            ok=not any(item.severity == "error" for item in issues),
            workflowId=workflow.workflow_id,
            issues=issues,
            normalizedWorkflow=workflow,
            isDirty=is_dirty,
        )

    def resolve_workflow_bindings(
        self,
        workflow_id: str,
        *,
        inline_workflow: StrategyStudioWorkflowDefinition | None = None,
    ) -> StrategyStudioWorkflowBindingResolutionResponse:
        workflow = inline_workflow or self._get_workflow_draft(workflow_id)
        items: list[dict[str, Any]] = []
        for node in workflow.nodes:
            definition = self._workflow_engine.get_node_definition(node.type)
            input_items = []
            input_keys = list(dict.fromkeys([*definition.input_keys, *definition.optional_input_keys]))
            for input_key in input_keys:
                matching_edges = [
                    edge
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id and edge.to_input_key == input_key
                ]
                if matching_edges:
                    source_values = [f"{edge.from_node_id}.{edge.from_path}" for edge in matching_edges]
                    input_items.append(
                        {
                            "inputKey": input_key,
                            "sourceType": "edges" if len(source_values) > 1 else "edge",
                            "sourceValue": source_values if len(source_values) > 1 else source_values[0],
                            "sourceValues": source_values,
                            "edgeCount": len(source_values),
                            "transform": None,
                        }
                    )
                else:
                    input_items.append(
                        {
                            "inputKey": input_key,
                            "sourceType": "unbound",
                            "sourceValue": None,
                            "transform": None,
                        }
                    )
            items.append(
                {
                    "nodeId": node.node_id,
                    "nodeType": node.type,
                    "inputs": input_items,
                    "configKeys": sorted(node.config.keys()),
                }
            )
        return StrategyStudioWorkflowBindingResolutionResponse(workflowId=workflow.workflow_id, items=items)

    async def debug_run_node(
        self,
        node_type: str,
        request: StrategyStudioNodeDebugRunRequest,
    ) -> StrategyStudioWorkflowNodeRun:
        return await self._workflow_engine.debug_node(
            node_type=node_type,
            config=request.config,
            resolved_inputs=request.resolved_inputs,
            runtime_mode=request.runtime_mode,
            workflow_id=request.workflow_id,
            variables=request.variables,
        )

    async def run_workflow(
        self,
        request: StrategyStudioWorkflowRunRequest,
    ) -> StrategyStudioWorkflowRunResponse:
        workflow = self._resolve_workflow_definition(
            context=request.context,
            workflow_id=request.workflow_id,
            inline_workflow=request.workflow,
        )
        try:
            owning_workflow_context, _ = self._find_workflow(workflow.workflow_id)
        except KeyError:
            if request.context is not None:
                owning_workflow_context = request.context.model_copy(deep=True)
            else:
                owning_workflow_context = self._workflow_context()
        if request.async_mode:
            if not self._user_workers_enabled:
                raise ValueError("Strategy Studio workers are disabled")
            run_id = f"workflow-run-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}-{uuid4().hex[:6]}"
            placeholder_run = StrategyStudioWorkflowRunState(
                runId=run_id,
                workflowId=workflow.workflow_id,
                status="queued",
                startedAt=datetime.now(UTC).isoformat(),
                finishedAt=None,
                outputNodeId=workflow.output_node_id,
                output=None,
                nodeRuns=[],
                validationIssues=[],
                error=None,
            )
            await self._persist_workflow_run(context=owning_workflow_context, run=placeholder_run)
            self._record_workflow_event(
                {
                    "runId": run_id,
                    "workflowId": workflow.workflow_id,
                    "kind": "run_queued",
                    "status": "queued",
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
            self._workflow_run_tasks[run_id] = asyncio.create_task(
                self._enqueue_workflow_run_task(
                    run_id=run_id,
                    workflow=workflow,
                    owning_workflow_context=owning_workflow_context,
                    inputs=request.inputs,
                    variables=request.variables,
                ),
                name=f"studio-workflow-enqueue:{run_id}",
            )
            return StrategyStudioWorkflowRunResponse(run=placeholder_run)
        run = await self._workflow_engine.run(
            workflow,
            inputs=request.inputs,
            variables=request.variables,
        )
        await self._finalize_workflow_run(owning_workflow_context=owning_workflow_context, run=run)
        return StrategyStudioWorkflowRunResponse(run=run)

    async def _load_workflow_definition_for_engine(self, workflow_id: str) -> StrategyStudioWorkflowDefinition:
        return self.get_workflow(workflow_id).workflow

    async def _record_nested_workflow_run(self, run: StrategyStudioWorkflowRunState) -> None:
        owning_workflow_context, _ = self._find_workflow(run.workflow_id)
        await self._persist_workflow_run(context=owning_workflow_context, run=run)

    async def _enqueue_workflow_run_task(
        self,
        *,
        run_id: str,
        workflow: StrategyStudioWorkflowDefinition,
        owning_workflow_context: StrategyStudioWorkflowContext,
        inputs: Mapping[str, Any],
        variables: Mapping[str, Any],
    ) -> None:
        try:
            await self._execute_workflow_run_task(
                run_id=run_id,
                workflow=workflow,
                owning_workflow_context=owning_workflow_context,
                inputs=inputs,
                variables=variables,
            )
        except Exception as exc:
            failed_run = StrategyStudioWorkflowRunState(
                runId=run_id,
                workflowId=workflow.workflow_id,
                status="failed",
                startedAt=datetime.now(UTC).isoformat(),
                finishedAt=datetime.now(UTC).isoformat(),
                outputNodeId=workflow.output_node_id,
                output=None,
                nodeRuns=[],
                validationIssues=[],
                error=str(exc),
            )
            await self._finalize_workflow_run(owning_workflow_context=owning_workflow_context, run=failed_run)
            raise

    def are_user_workers_enabled(self) -> bool:
        return self._user_workers_enabled

    def set_user_workers_enabled(self, enabled: bool) -> bool:
        self._user_workers_enabled = bool(enabled)
        return self._user_workers_enabled

    def worker_pool_config(self) -> dict[str, Any]:
        return {
            "enabled": self._user_workers_enabled,
            "poolEnabled": self._worker_pool_enabled,
            "containerCount": self._worker_pool_container_count,
            "containerConcurrency": self._worker_pool_container_concurrency,
            "baseUrlTemplate": self._worker_pool_base_url_template,
            "userConcurrency": self._user_worker_concurrency,
            "adminUserConcurrency": self._admin_user_worker_concurrency,
        }

    async def update_worker_pool_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if "enabled" in payload:
            self._user_workers_enabled = bool(payload.get("enabled"))
        if "poolEnabled" in payload:
            self._worker_pool_enabled = bool(payload.get("poolEnabled"))
        if "containerCount" in payload:
            self._worker_pool_container_count = max(1, int(payload.get("containerCount") or 1))
        if "containerConcurrency" in payload:
            self._worker_pool_container_concurrency = max(1, int(payload.get("containerConcurrency") or 1))
        if "baseUrlTemplate" in payload:
            template = str(payload.get("baseUrlTemplate") or "").strip()
            if template:
                self._worker_pool_base_url_template = template
        if "userConcurrency" in payload:
            self._user_worker_concurrency = max(1, int(payload.get("userConcurrency") or 1))
        if "adminUserConcurrency" in payload:
            self._admin_user_worker_concurrency = max(0, int(payload.get("adminUserConcurrency") or 0))
        config = self.worker_pool_config()
        await self._reconcile_worker_pool_runtime(reason="worker_config_updated")
        return config

    async def user_worker_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._user_workers_enabled,
            "pool": self.worker_pool_config(),
            "poolActiveCounts": dict(self._worker_pool_active_counts),
            "queues": await self._user_worker_queue.snapshot(),
        }

    async def close_user_worker_job(self, job_id: str) -> bool:
        return await self._user_worker_queue.cancel_job(job_id)

    async def enqueue_user_worker_job(
        self,
        *,
        user_key: str | None,
        job_id: str,
        job_type: str,
        run: Callable[[], Awaitable[None]],
        context: Mapping[str, Any] | None = None,
    ) -> None:
        if not self._user_workers_enabled:
            raise RuntimeError("Strategy Studio workers are disabled")
        await self._user_worker_queue.enqueue(
            user_key=user_key,
            job_id=job_id,
            job_type=job_type,
            run=run,
            max_concurrency=self._resolve_user_worker_concurrency(context),
            priority=self._resolve_user_worker_priority(context),
        )

    def resolve_worker_user_key(
        self,
        *,
        workflow_context: StrategyStudioWorkflowContext | None = None,
        worker_context: Mapping[str, Any] | None = None,
    ) -> str:
        return self._resolve_worker_user_key(workflow_context, worker_context)

    def is_worker_pool_enabled(self) -> bool:
        return self._worker_pool_enabled

    async def dispatch_backtest_to_worker_pool(self, run_id: str) -> None:
        await self._dispatch_to_worker_pool("backtests", run_id)

    async def dispatch_simulation_to_worker_pool(self, run_id: str) -> None:
        await self._dispatch_to_worker_pool("simulations", run_id)

    async def _dispatch_to_worker_pool(self, job_type: str, run_id: str) -> None:
        normalized_job_type = str(job_type or "").strip().lower()
        if normalized_job_type not in {"backtests", "simulations"}:
            raise ValueError(f"Unsupported Strategy Studio worker job type: {job_type}")
        await self._reconcile_worker_pool_runtime(reason=f"{normalized_job_type}_dispatch")
        worker_index = await self._acquire_worker_pool_slot()
        base_url = self._worker_pool_base_url(worker_index)
        try:
            # Worker pool addresses are Docker-internal service names.  Never send
            # these requests through a host HTTP(S) proxy: VPS proxy settings
            # commonly omit the dynamic worker names from NO_PROXY, which turns a
            # healthy worker into a RemoteProtocolError/disconnected response.
            async with httpx.AsyncClient(base_url=base_url, timeout=None, trust_env=False) as client:
                response = await client.post(
                    f"/strategy-studio/internal/workers/{normalized_job_type}/{run_id}/run",
                    headers={"x-strategy-studio-worker-dispatch": "1"},
                )
                response.raise_for_status()
        finally:
            await self._release_worker_pool_slot(worker_index)

    async def cancel_worker_pool_job(self, job_type: str, run_id: str) -> bool:
        if not self._worker_pool_enabled:
            return False
        normalized_job_type = str(job_type or "").strip().lower()
        if normalized_job_type not in {"backtests", "simulations"}:
            raise ValueError(f"Unsupported Strategy Studio worker job type: {job_type}")
        async def _cancel(index: int) -> bool:
            base_url = self._worker_pool_base_url(index)
            try:
                async with httpx.AsyncClient(base_url=base_url, timeout=30.0, trust_env=False) as client:
                    response = await client.post(
                        f"/strategy-studio/internal/workers/{normalized_job_type}/{run_id}/cancel",
                        headers={"x-strategy-studio-worker-dispatch": "1"},
                    )
                if response.status_code == 404:
                    return False
                response.raise_for_status()
                return bool(response.json().get("cancelled"))
            except (httpx.ConnectError, httpx.ConnectTimeout):
                return False

        results = await asyncio.gather(
            *(_cancel(index) for index in range(1, self._worker_pool_container_count + 1))
        )
        return any(results)

    async def is_worker_pool_job_active(self, job_type: str, run_id: str) -> bool:
        if not self._worker_pool_enabled:
            return False
        normalized_job_type = str(job_type or "").strip().lower()
        if normalized_job_type not in {"backtests", "simulations"}:
            return False
        async def _is_active(index: int) -> bool:
            base_url = self._worker_pool_base_url(index)
            try:
                async with httpx.AsyncClient(base_url=base_url, timeout=5.0, trust_env=False) as client:
                    response = await client.get(
                        f"/strategy-studio/internal/workers/{normalized_job_type}/{run_id}/active",
                        headers={"x-strategy-studio-worker-dispatch": "1"},
                    )
                return response.status_code == 200 and bool(response.json().get("active"))
            except (httpx.ConnectError, httpx.ConnectTimeout):
                return False

        # Worker containers can become ready slightly after the main service on a
        # coordinated restart. Avoid converting a healthy running job to failed
        # based on one transient ownership probe.
        for attempt in range(3):
            results = await asyncio.gather(
                *(_is_active(index) for index in range(1, self._worker_pool_container_count + 1))
            )
            if any(results):
                return True
            if attempt < 2:
                await asyncio.sleep(0.25)
        return False

    async def _acquire_worker_pool_slot(self) -> int:
        while True:
            async with self._worker_pool_lock:
                candidate: tuple[int, int] | None = None
                for offset in range(self._worker_pool_container_count):
                    index = ((self._worker_pool_next_index - 1 + offset) % self._worker_pool_container_count) + 1
                    active = self._worker_pool_active_counts.get(index, 0)
                    if active >= self._worker_pool_container_concurrency:
                        continue
                    if candidate is None or active < candidate[1]:
                        candidate = (index, active)
                if candidate is not None:
                    index, active = candidate
                    self._worker_pool_active_counts[index] = active + 1
                    self._worker_pool_next_index = (index % self._worker_pool_container_count) + 1
                    return index
            await asyncio.sleep(1.0)

    async def _release_worker_pool_slot(self, index: int) -> None:
        async with self._worker_pool_lock:
            active = self._worker_pool_active_counts.get(index, 0)
            if active <= 1:
                self._worker_pool_active_counts.pop(index, None)
            else:
                self._worker_pool_active_counts[index] = active - 1

    def _worker_pool_base_url(self, index: int) -> str:
        template = self._worker_pool_base_url_template
        if "{index}" in template:
            return template.format(index=index).rstrip("/")
        return template.rstrip("/")

    async def _reconcile_worker_pool_runtime(self, *, reason: str) -> dict[str, Any] | None:
        if not self._worker_pool_enabled:
            await self._call_worker_pool_watchdog(reason=reason)
            return None
        if not self._worker_pool_watchdog_url:
            raise RuntimeError("Strategy Studio worker pool watchdog URL is not configured")
        return await self._call_worker_pool_watchdog(reason=reason)

    async def _call_worker_pool_watchdog(self, *, reason: str) -> dict[str, Any] | None:
        if not self._worker_pool_watchdog_url:
            return None
        payload = {
            "enabled": self._user_workers_enabled,
            "poolEnabled": self._worker_pool_enabled,
            "containerCount": self._worker_pool_container_count,
            "containerConcurrency": self._worker_pool_container_concurrency,
            "reason": reason,
            "source": "strategy-studio-service",
        }
        async with httpx.AsyncClient(timeout=self._worker_pool_watchdog_timeout) as client:
            response = await client.post(self._worker_pool_watchdog_url, json=payload)
            response.raise_for_status()
            result = response.json()
        if not bool(result.get("succeeded")):
            detail = str(result.get("detail") or "worker pool reconcile failed")
            raise RuntimeError(detail)
        return result

    def _resolve_user_worker_concurrency(self, context: Mapping[str, Any] | None) -> int:
        if self._is_admin_worker_context(context):
            # Administrators are never subject to the per-user concurrency setting.
            # UserWorkerQueue uses zero to represent an unbounded user-level limit;
            # physical worker-pool capacity remains the only execution bound.
            return 0
        payload = context if isinstance(context, Mapping) else {}
        raw = payload.get("__cloudAsyncMaxConcurrentJobs__") or payload.get("cloudAsyncMaxConcurrentJobs")
        try:
            plan_limit = int(raw)
        except (TypeError, ValueError):
            plan_limit = 0
        if plan_limit > 0:
            return max(1, min(plan_limit, self._user_worker_concurrency))
        return self._user_worker_concurrency

    @staticmethod
    def _resolve_user_worker_priority(context: Mapping[str, Any] | None) -> int:
        payload = context if isinstance(context, Mapping) else {}
        raw = str(payload.get("__cloudAsyncPriority__") or payload.get("cloudAsyncPriority") or "").strip().lower()
        if raw in {"priority", "high", "pro"}:
            return 100
        if raw in {"standard", "normal"}:
            return 0
        if raw in {"low", "background"}:
            return -100
        try:
            return int(raw)
        except ValueError:
            return 0

    @staticmethod
    def _is_admin_worker_context(context: Mapping[str, Any] | None) -> bool:
        payload = context if isinstance(context, Mapping) else {}
        is_admin = str(payload.get("__cloudIsAdmin__") or payload.get("cloudIsAdmin") or "").strip().lower()
        if is_admin in {"1", "true", "yes", "on"}:
            return True
        raw_roles = payload.get("__cloudRoles__") or payload.get("cloudRoles") or ()
        if isinstance(raw_roles, str):
            roles = {item.strip() for item in raw_roles.split(",") if item.strip()}
        elif isinstance(raw_roles, Sequence) and not isinstance(raw_roles, (bytes, bytearray)):
            roles = {str(item).strip() for item in raw_roles if str(item).strip()}
        else:
            roles = set()
        if roles.intersection({"platform_super_admin", "platform_admin", "support_admin", "admin"}):
            return True
        tenant_id = str(payload.get("__cloudTenantId__") or payload.get("cloudTenantId") or "").strip()
        user_id = str(payload.get("__cloudUserId__") or payload.get("cloudUserId") or "").strip()
        return tenant_id == "tenant_admin" and user_id == "user_admin"

    @staticmethod
    def _resolve_worker_user_key(
        context: StrategyStudioWorkflowContext | None,
        variables: Mapping[str, Any] | None,
    ) -> str:
        payload = variables if isinstance(variables, Mapping) else {}
        tenant_id = str(
            payload.get("__cloudTenantId__")
            or payload.get("cloudTenantId")
            or getattr(context, "tenant_id", None)
            or "local"
        ).strip()
        user_id = str(
            payload.get("__cloudUserId__")
            or payload.get("cloudUserId")
            or getattr(context, "owner_user_id", None)
            or "guest"
        ).strip()
        return f"{tenant_id or 'local'}:{user_id or 'guest'}"

    async def _execute_workflow_run_task(
        self,
        *,
        run_id: str,
        workflow: StrategyStudioWorkflowDefinition,
        owning_workflow_context: StrategyStudioWorkflowContext,
        inputs: Mapping[str, Any],
        variables: Mapping[str, Any],
    ) -> None:
        running_run = StrategyStudioWorkflowRunState(
            runId=run_id,
            workflowId=workflow.workflow_id,
            status="running",
            startedAt=datetime.now(UTC).isoformat(),
            finishedAt=None,
            outputNodeId=workflow.output_node_id,
            output=None,
            nodeRuns=[],
            validationIssues=[],
            error=None,
        )
        await self._persist_workflow_run(context=owning_workflow_context, run=running_run)
        self._record_workflow_event(
            {
                "runId": run_id,
                "workflowId": workflow.workflow_id,
                "kind": "run_status",
                "status": "running",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        try:
            run = await self._workflow_engine.run(
                workflow,
                inputs=inputs,
                variables=variables,
                run_id=run_id,
            )
        except Exception as exc:
            failed_run = running_run.model_copy(deep=True)
            failed_run.status = "failed"
            failed_run.finished_at = datetime.now(UTC).isoformat()
            failed_run.error = str(exc)
            await self._finalize_workflow_run(owning_workflow_context=owning_workflow_context, run=failed_run)
        else:
            await self._finalize_workflow_run(owning_workflow_context=owning_workflow_context, run=run)
        finally:
            self._workflow_run_tasks.pop(run_id, None)

    async def _finalize_workflow_run(
        self,
        *,
        owning_workflow_context: StrategyStudioWorkflowContext,
        run: StrategyStudioWorkflowRunState,
    ) -> None:
        await self._persist_workflow_run(context=owning_workflow_context, run=run)
        self._record_workflow_event(
            {
                "runId": run.run_id,
                "workflowId": run.workflow_id,
                "kind": "run_finalized",
                "status": run.status,
                "timestamp": datetime.now(UTC).isoformat(),
                "error": run.error,
            }
        )
        for node_run in run.node_runs:
            self._emit_audit_event(
                "strategy_studio.workflow.node_run",
                strategy_id=owning_workflow_context.context_id,
                level="info" if node_run.status == "completed" else "error",
                params={
                    "context_id": owning_workflow_context.context_id,
                    "workflow_id": run.workflow_id,
                    "run_id": run.run_id,
                    "node_id": node_run.node_id,
                    "node_type": node_run.node_type,
                    "status": node_run.status,
                    "duration_ms": node_run.duration_ms,
                    "cache_hit": bool((node_run.metrics or {}).get("cacheHit")),
                    "explain": (node_run.metrics or {}).get("explain"),
                },
            )
        self._emit_audit_event(
            "strategy_studio.workflow.ran",
            strategy_id=owning_workflow_context.context_id,
            level="info" if run.status == "completed" else "error",
            params={
                "context_id": owning_workflow_context.context_id,
                "workflow_id": run.workflow_id,
                "run_id": run.run_id,
                "status": run.status,
                "node_runs": len(run.node_runs),
                "error": run.error,
            },
        )

    def _record_workflow_event(self, event: dict[str, Any]) -> None:
        run_id = str(event.get("runId") or "").strip()
        if not run_id:
            return
        normalized_event = dict(event)
        normalized_event.setdefault("timestamp", datetime.now(UTC).isoformat())
        self._workflow_run_events.setdefault(run_id, []).append(normalized_event)
        if self._publisher is not None:
            asyncio.create_task(self._publisher.publish(self._workflow_run_channel, normalized_event))

    def get_workflow_run(
        self,
        run_id: str,
        *,
        context_id: str | None = None,
    ) -> StrategyStudioWorkflowRunState:
        if context_id is not None:
            if self._run_store is not None:
                run = self._run_store.get_run(run_id)
                return run
            context = self._workflow_context(context_id)
            run = context.workflow_runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            return run
        if self._run_store is not None:
            return self._run_store.get_run(run_id)
        for context in self._workflow_contexts():
            run = context.workflow_runs.get(run_id)
            if run is not None:
                return run
        raise KeyError(run_id)

    def list_workflow_runs(
        self,
        *,
        workflow_id: str | None = None,
    ) -> StrategyStudioWorkflowRunListResponse:
        if self._run_store is not None:
            runs = list(self._run_store.list_runs(workflow_id=workflow_id).values())
        else:
            runs = []
            for context in self._workflow_contexts():
                runs.extend(
                    run.model_copy(deep=True)
                    for run in context.workflow_runs.values()
                    if workflow_id is None or run.workflow_id == workflow_id
                )
        runs.sort(key=lambda run: run.started_at or "", reverse=True)
        return StrategyStudioWorkflowRunListResponse(items=[self._summarize_workflow_run(run) for run in runs])

    def list_workflow_run_nodes(self, run_id: str) -> StrategyStudioWorkflowNodeRunListResponse:
        run = self.get_workflow_run(run_id)
        return StrategyStudioWorkflowNodeRunListResponse(
            runId=run.run_id,
            items=[self._summarize_workflow_node_run(node_run) for node_run in run.node_runs],
        )

    @staticmethod
    def _summarize_workflow_run(run: StrategyStudioWorkflowRunState) -> StrategyStudioWorkflowRunState:
        return run.model_copy(
            deep=True,
            update={
                "output": None,
                "node_runs": [],
            },
        )

    @staticmethod
    def _summarize_workflow_node_run(node_run: StrategyStudioWorkflowNodeRun) -> StrategyStudioWorkflowNodeRun:
        return node_run.model_copy(
            deep=True,
            update={
                "inputs": {},
                "output": None,
            },
        )

    def list_workflow_run_events(self, run_id: str) -> dict[str, Any]:
        return {"runId": run_id, "items": list(self._workflow_run_events.get(run_id, []))}

    async def purge_workflow_runs_started_before(self, cutoff: datetime) -> int:
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        cutoff = cutoff.astimezone(UTC)
        if self._run_store is not None:
            deleted = await self._run_store.purge_runs_started_before(cutoff)
        else:
            deleted = 0
            for context in self._workflow_contexts():
                stale_run_ids = [
                    run_id
                    for run_id, run in context.workflow_runs.items()
                    if _parse_datetime(run.started_at) is not None and _parse_datetime(run.started_at) < cutoff
                ]
                if not stale_run_ids:
                    continue
                updated_context = context.model_copy(deep=True)
                updated_context.workflow_runs = {
                    run_id: run
                    for run_id, run in updated_context.workflow_runs.items()
                    if run_id not in set(stale_run_ids)
                }
                await self._save_workflow_context(updated_context)
                deleted += len(stale_run_ids)
        for run_id in list(self._workflow_run_events):
            if self._run_store is not None:
                try:
                    self._run_store.get_run(run_id)
                    continue
                except KeyError:
                    pass
            self._workflow_run_events.pop(run_id, None)
        return deleted

    def get_workflow_run_node(
        self,
        run_id: str,
        node_id: str,
    ) -> StrategyStudioWorkflowNodeRun:
        run = self.get_workflow_run(run_id)
        for node_run in run.node_runs:
            if node_run.node_id == node_id:
                return node_run
        raise KeyError(f"{run_id}:{node_id}")

    def get_artifact_preview(self, artifact_id: str) -> StrategyStudioArtifactPreviewResponse:
        artifact_type, payload, _run = self._resolve_artifact_payload(artifact_id)
        return StrategyStudioArtifactPreviewResponse(
            artifactId=artifact_id,
            type=artifact_type,
            preview=self._build_artifact_preview(artifact_type, payload),
        )

    def get_artifact_page(
        self,
        artifact_id: str,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> StrategyStudioArtifactPageResponse:
        artifact_type, payload, _run = self._resolve_artifact_payload(artifact_id)
        rows = self._artifact_rows(artifact_type, payload)
        normalized_page_size = max(1, min(200, int(page_size or 20)))
        normalized_page = max(1, int(page or 1))
        start = (normalized_page - 1) * normalized_page_size
        end = start + normalized_page_size
        page_rows = rows[start:end]
        columns = list(page_rows[0].keys()) if page_rows else (list(rows[0].keys()) if rows else [])
        return StrategyStudioArtifactPageResponse(
            artifactId=artifact_id,
            type=artifact_type,
            page=normalized_page,
            pageSize=normalized_page_size,
            total=len(rows),
            columns=columns,
            rows=page_rows,
        )

    def get_artifact_chart(
        self,
        artifact_id: str,
        *,
        offset: int = 0,
        limit: int = 500,
    ) -> StrategyStudioArtifactChartResponse:
        artifact_type, payload, run = self._resolve_artifact_payload(artifact_id)
        chart = self._build_artifact_chart(artifact_id, artifact_type, payload, run, offset=offset, limit=limit)
        return StrategyStudioArtifactChartResponse(artifactId=artifact_id, chart=chart)

    def download_artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact_type, payload, _run = self._resolve_artifact_payload(artifact_id)
        return {
            "artifactId": artifact_id,
            "type": artifact_type,
            "payload": payload,
        }

    async def check_options_capability(self) -> StrategyStudioOptionsCapabilityResponse:
        base_url = self._market_data_service_url
        if not base_url and self._market_data_client is not None:
            base_url = self._market_data_client.base_url or None
        if not base_url:
            return StrategyStudioOptionsCapabilityResponse(
                available=False,
                marketDataUrl=None,
                contractSupport=False,
                optionChainSupport=False,
                greeksSnapshotSupport=False,
                readiness="blocked",
                missingCapabilities=["market_data_service_url"],
                notes=["未配置 market_data 服务地址，无法进行期权能力验证。"],
                raw={},
            )

        try:
            async with httpx.AsyncClient(timeout=self._market_data_request_timeout) as client:
                response = await client.get(f"{base_url}/market/options/capabilities")
                response.raise_for_status()
                payload = response.json()
        except Exception as exc:
            return StrategyStudioOptionsCapabilityResponse(
                available=False,
                marketDataUrl=base_url,
                contractSupport=False,
                optionChainSupport=False,
                greeksSnapshotSupport=False,
                readiness="blocked",
                missingCapabilities=["market_data_connectivity"],
                notes=[f"调用 market_data 期权能力接口失败: {exc}"],
                raw={},
            )

        missing = payload.get("missing_capabilities")
        notes = payload.get("notes")
        return StrategyStudioOptionsCapabilityResponse(
            available=bool(payload.get("available")),
            marketDataUrl=base_url,
            contractSupport=bool(payload.get("contract_support")),
            optionChainSupport=bool(payload.get("option_chain_support")),
            greeksSnapshotSupport=bool(payload.get("greeks_snapshot_support")),
            readiness=str(payload.get("readiness") or "blocked"),
            missingCapabilities=list(missing) if isinstance(missing, list) else [],
            notes=list(notes) if isinstance(notes, list) else [],
            raw=dict(payload) if isinstance(payload, Mapping) else {},
        )

    def build_strategy_draft(
        self,
        symbol: str | None = None,
        *,
        context_id: str | None = None,
    ) -> StrategyStudioStrategyDraftResponse:
        context = self._prepare_context_for_strategy_spec(
            context=self._workflow_context(context_id)
        )
        workflow = self._resolve_selected_workflow(context)
        spec = context.strategy_spec
        selected_symbol = self._resolve_primary_symbol(context, symbol, workflow=workflow)
        parameters = [
            {
                "name": "workflow_id",
                "type": "str",
                "value": workflow.workflow_id,
            },
            {"name": "default_quantity", "type": "int", "value": context.signal.default_quantity},
            {"name": "strategy_spec", "type": "dict", "value": spec.model_dump(by_alias=True, mode="json") if spec is not None else None},
        ]
        is_options_workflow = any(
            node.type == "source.option_chain" or "option" in str(node.type).lower()
            for node in workflow.nodes
        )
        if is_options_workflow:
            parameters.extend(
                [
                    {"name": "underlying_symbol", "type": "str", "value": selected_symbol or ""},
                    {"name": "execution_target", "type": "dict", "value": None},
                    {"name": "execution_target_sync_enabled", "type": "bool", "value": True},
                ]
            )
        payload = {
            "name": context.strategy_name,
            "symbol": selected_symbol or "",
            "mode": context.signal.mode,
            "templateId": STRATEGY_STUDIO_SPEC_TEMPLATE_ID,
            "strategyType": STRATEGY_STUDIO_SPEC_TEMPLATE_ID,
            "strategy_type": STRATEGY_STUDIO_SPEC_TEMPLATE_ID,
            "description": "Strategy Studio StrategySpec runtime strategy.",
            "enabled": True,
            "active": False,
            "tags": ["strategy-studio", "ai", "workflow"],
            "parameters": parameters,
        }
        notes: list[str] = []
        if not selected_symbol:
            notes.append("当前 workflow 未指定 symbol；绑定策略前请先在 workflow execution profile 中设置主交易标的。")
        if context.binding.strategy_id:
            notes.append(f"当前工作台已绑定策略 {context.binding.strategy_id}。")
        if context.selected_workflow_id:
            notes.append(f"当前工作台默认工作流为 {context.selected_workflow_id}。")
        notes.append("该策略草稿将把 StrategySpec 交给 strategy_service 运行，而不是依赖工作台直接持续产出 trade signals。")
        return StrategyStudioStrategyDraftResponse(strategyPayload=payload, notes=notes)

    async def publish_signal(
        self,
        request: StrategyStudioSignalPublishRequest,
    ) -> StrategyStudioSignalPublishResponse:
        if self._publisher is None:
            raise RuntimeError("Redis publisher is not configured")
        context = self._workflow_context()
        payload = {
            "id": f"studio-signal-{uuid4().hex[:12]}",
            "created_at": datetime.now(UTC).isoformat(),
            "type": "news_signal",
            "stream": "news_signal",
            "signal_source": "strategy_studio",
            "workflow_id": context.context_id,
            "strategy": request.strategy_name or context.strategy_name,
            "strategy_name": request.strategy_name or context.strategy_name,
            "strategy_id": request.strategy_id or context.binding.strategy_id,
            "symbol": request.symbol.strip().upper(),
            "action": request.action,
            "quantity": int(max(request.quantity, 1)),
            "reason": request.reason,
            "entry_price": request.entry_price,
            "take_profit": request.take_profit,
            "stop_loss": request.stop_loss,
            "metadata": {
                "context_id": context.context_id,
                "analysis_interval": context.technical.primary_interval,
                "execution_interval": context.technical.execution_interval,
                "holding_period_days": context.technical.holding_period_days,
                **dict(request.metadata),
            },
        }
        await self._publisher.publish(self._signal_channel, payload)
        self._emit_audit_event(
            "strategy_studio.signal.published",
            strategy_id=context.context_id,
            symbols=[payload["symbol"]],
            params={
                "context_id": context.context_id,
                "target_strategy_id": payload["strategy_id"],
                "channel": self._signal_channel,
                "strategy_name": payload["strategy_name"],
                "action": payload["action"],
                "quantity": payload["quantity"],
            },
        )
        return StrategyStudioSignalPublishResponse(
            published=True,
            channel=self._signal_channel,
            payload=payload,
        )

    async def run_stage(
        self,
        request: StrategyStudioStageRunRequest,
    ) -> StrategyStudioStageRunResponse:
        return await self._run_stage_analyze(request, require_existing_data=False)

    async def start_stage_job(
        self,
        request: StrategyStudioStageJobRequest,
    ) -> StrategyStudioStageJobStatusResponse:
        job_id = f"studio-job-{uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        context = self._normalize_context_request(request.context)
        client_request_id = _coerce_non_empty_str(request.variables.get("clientRequestId"))
        node_id = _coerce_non_empty_str(request.variables.get("nodeId"))
        state = _StageJobState(
            job_id=job_id,
            client_request_id=client_request_id,
            context_id=context.context_id,
            node_id=node_id,
            action=request.action,
            stage_id=request.stage_id,
            status="queued",
            created_at=now,
            updated_at=now,
        )
        self._stage_jobs[job_id] = state
        await self._publish_stage_job_event(state)
        task = asyncio.create_task(self._run_stage_job(job_id, request))
        self._stage_job_tasks[job_id] = task
        return self.get_stage_job(job_id)

    def get_stage_job(self, job_id: str) -> StrategyStudioStageJobStatusResponse:
        state = self._stage_jobs.get(job_id)
        if state is None:
            raise KeyError(job_id)
        return StrategyStudioStageJobStatusResponse(
            jobId=state.job_id,
            clientRequestId=state.client_request_id,
            action=state.action,
            stageId=state.stage_id,
            status=state.status,
            createdAt=state.created_at,
            updatedAt=state.updated_at,
            startedAt=state.started_at,
            finishedAt=state.finished_at,
            error=state.error,
            result=state.result,
        )

    async def _run_stage_job(
        self,
        job_id: str,
        request: StrategyStudioStageJobRequest,
    ) -> None:
        state = self._stage_jobs[job_id]
        started_at = datetime.now(UTC).isoformat()
        state.status = "running"
        state.started_at = started_at
        state.updated_at = started_at
        await self._publish_stage_job_event(state)
        try:
            if request.action == "collect":
                result = await self._run_stage_collect(
                    StrategyStudioStageRunRequest(
                        stageId=request.stage_id,
                        symbol=request.symbol,
                        templateId=request.template_id,
                        context=request.context,
                        variables=request.variables,
                    )
                )
            else:
                result = await self._run_stage_analyze(
                    StrategyStudioStageRunRequest(
                        stageId=request.stage_id,
                        symbol=request.symbol,
                        templateId=request.template_id,
                        context=request.context,
                        variables=request.variables,
                    ),
                    require_existing_data=True,
                )
            state.result = result
            state.error = result.error
            state.status = "completed" if result.ok else "failed"
        except Exception as exc:
            state.error = str(exc)
            state.status = "failed"
        finally:
            finished_at = datetime.now(UTC).isoformat()
            state.finished_at = finished_at
            state.updated_at = finished_at
            await self._publish_stage_job_event(state)
            self._stage_job_tasks.pop(job_id, None)

    async def _publish_stage_job_event(self, state: _StageJobState) -> None:
        if self._publisher is None:
            return
        payload = {
            "jobId": state.job_id,
            "clientRequestId": state.client_request_id,
            "contextId": state.context_id,
            "nodeId": state.node_id,
            "action": state.action,
            "stageId": state.stage_id,
            "status": state.status,
            "createdAt": state.created_at,
            "updatedAt": state.updated_at,
            "startedAt": state.started_at,
            "finishedAt": state.finished_at,
            "error": state.error,
            "result": state.result.model_dump(mode="json", by_alias=True) if state.result is not None else None,
        }
        await self._publisher.publish(self._stage_job_channel, payload)

    def _normalize_context_request(
        self,
        workflow_context: StrategyStudioWorkflowContext | None,
    ) -> StrategyStudioWorkflowContext:
        if workflow_context is None:
            return self._workflow_context()
        context = workflow_context.model_copy(deep=True)
        try:
            persisted = self._workflow_context(context.context_id)
        except Exception:
            return context
        merged_stage_runs = dict(persisted.stage_runs)
        merged_stage_runs.update(context.stage_runs)
        context.stage_runs = merged_stage_runs
        return context

    def _append_execution_log(
        self,
        logs: list[StrategyStudioExecutionLogEntry],
        *,
        phase: str,
        message: str,
        level: str = "info",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        logs.append(
            StrategyStudioExecutionLogEntry(
                timestamp=datetime.now(UTC).isoformat(),
                phase=phase,
                level=level,
                message=message,
                details=dict(details or {}),
            )
        )

    def _build_default_scanner_filters(
        self,
        *,
        instrument: str,
        require_abnormal_options_activity: bool,
        min_open_interest: int,
        min_option_volume: int,
        node_config: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        if not _instrument_supports_equity_option_filters(instrument):
            return []

        filters: list[dict[str, Any]] = []
        min_price = _coerce_float(
            node_config.get("scanner_price_above") or node_config.get("priceAbove")
        )
        min_volume = _coerce_int(
            node_config.get("scanner_volume_above") or node_config.get("volumeAbove"),
            default=500_000,
        )
        if min_price is None:
            min_price = 5.0
        if min_price > 0:
            filters.append({"tag": "priceAbove", "value": min_price})
        if min_volume > 0:
            filters.append({"tag": "volumeAbove", "value": min_volume})

        require_has_options = _coerce_bool(
            node_config.get("scanner_has_options"),
            default=require_abnormal_options_activity,
        )
        if require_has_options:
            filters.append({"tag": "hasOptionsIs", "value": True})

        option_open_interest = _coerce_int(
            node_config.get("scanner_option_open_interest_above") or node_config.get("optOpenInterestAbove"),
            default=max(min_open_interest, 0),
        )
        option_volume = _coerce_int(
            node_config.get("scanner_option_volume_above") or node_config.get("optVolumeAbove"),
            default=max(min_option_volume, 0),
        )
        if option_open_interest > 0:
            filters.append({"tag": "optOpenInterestAbove", "value": option_open_interest})
        if option_volume > 0:
            filters.append({"tag": "optVolumeAbove", "value": option_volume})
        return filters

    async def _persist_stage_result(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        node_id: str,
        stage_id: str,
        ok: bool,
        status: str,
        data_context: Mapping[str, Any],
        json_payload: Any,
        text: str | None,
        error_message: str | None,
        duration_ms: float | None,
        model: str | None,
        log_id: str | None,
        logs: Sequence[StrategyStudioExecutionLogEntry],
    ) -> tuple[StrategyStudioWorkflowContext, str | None]:
        audit_event_id = self._emit_audit_event(
            "strategy_studio.stage.ran",
            strategy_id=context.context_id,
            level="info" if ok else "error",
            params={
                "context_id": context.context_id,
                "node_id": node_id,
                "stage_id": stage_id,
                "ok": ok,
                "status": status,
                "model": model,
                "duration_ms": duration_ms,
                "log_id": log_id,
                "error": error_message,
                "data_context_keys": sorted(data_context.keys()),
            },
        )
        updated_context = context.model_copy(deep=True)
        stage_runs = dict(updated_context.stage_runs)
        stage_runs[node_id] = StrategyStudioNodeRunState(
            nodeId=node_id,
            stageId=stage_id,
            ok=ok,
            updatedAt=datetime.now(UTC).isoformat(),
            jsonPayload=json_payload,
            dataContext=dict(data_context),
            text=text,
            error=error_message,
            status=status,
            durationMs=duration_ms,
            model=model,
            logId=log_id,
            auditEventId=audit_event_id,
            logs=list(logs),
        )
        updated_context.stage_runs = stage_runs
        saved = await self._save_workflow_context(updated_context)
        return saved.context, audit_event_id

    async def _run_stage_collect(
        self,
        request: StrategyStudioStageRunRequest,
    ) -> StrategyStudioStageRunResponse:
        context = self._normalize_context_request(request.context)
        node, node_index = self._resolve_requested_node(context, request)
        node_id = node.node_id if node is not None else str(request.variables.get("nodeId") or request.stage_id).strip()
        previous_stage_results = self._collect_previous_stage_results(context, until_index=node_index)
        logs: list[StrategyStudioExecutionLogEntry] = []
        data_context: dict[str, Any] = {}
        self._append_execution_log(
            logs,
            phase="collect",
            message="开始准备节点数据上下文",
            details={"node_id": node_id, "stage_id": request.stage_id},
        )
        try:
            data_context = await self._build_stage_data_context(
                context=context,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
            self._append_execution_log(
                logs,
                phase="collect",
                message="节点数据上下文准备完成",
                details={"data_context_keys": sorted(data_context.keys())},
            )
            await self._persist_stage_result(
                context=context,
                node_id=node_id,
                stage_id=request.stage_id,
                ok=True,
                status="collected",
                data_context=data_context,
                json_payload=None,
                text="数据准备完成，可继续执行 AI 分析。",
                error_message=None,
                duration_ms=None,
                model=None,
                log_id=None,
                logs=logs,
            )
            return StrategyStudioStageRunResponse(
                ok=True,
                stageId=request.stage_id,
                llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
                text="数据准备完成，可继续执行 AI 分析。",
                jsonPayload=None,
                dataContext=data_context,
                error=None,
                status="collected",
                durationMs=None,
                model=None,
                logId=None,
                logs=logs,
            )
        except Exception as exc:
            error_message = str(exc)
            self._append_execution_log(
                logs,
                phase="collect",
                level="error",
                message="节点数据准备失败",
                details={"error": error_message},
            )
            await self._persist_stage_result(
                context=context,
                node_id=node_id,
                stage_id=request.stage_id,
                ok=False,
                status="failed",
                data_context=data_context,
                json_payload=None,
                text=None,
                error_message=error_message,
                duration_ms=None,
                model=None,
                log_id=None,
                logs=logs,
            )
            return StrategyStudioStageRunResponse(
                ok=False,
                stageId=request.stage_id,
                llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
                text=None,
                jsonPayload=None,
                dataContext=data_context,
                error=error_message,
                status="failed",
                durationMs=None,
                model=None,
                logId=None,
                logs=logs,
            )

    async def _run_stage_analyze(
        self,
        request: StrategyStudioStageRunRequest,
        *,
        require_existing_data: bool,
    ) -> StrategyStudioStageRunResponse:
        llm_service = self._llm_service
        logs: list[StrategyStudioExecutionLogEntry] = []
        context = self._normalize_context_request(request.context)
        node, node_index = self._resolve_requested_node(context, request)
        node_id = node.node_id if node is not None else str(request.variables.get("nodeId") or request.stage_id).strip()
        previous_stage_results = self._collect_previous_stage_results(context, until_index=node_index)
        data_context: dict[str, Any] = {}
        if llm_service is None:
            self._append_execution_log(
                logs,
                phase="analyze",
                level="error",
                message="LLM 服务未配置",
            )
            response = StrategyStudioStageRunResponse(
                ok=False,
                stageId=request.stage_id,
                llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
                error="LLM service is not configured",
                dataContext={},
                status="failed",
                logs=logs,
            )
            await self._persist_stage_result(
                context=context,
                node_id=node_id,
                stage_id=request.stage_id,
                ok=False,
                status="failed",
                data_context={},
                json_payload=None,
                text=None,
                error_message=response.error,
                duration_ms=None,
                model=None,
                log_id=None,
                logs=logs,
            )
            return response

        existing_state = context.stage_runs.get(node_id)
        if existing_state and existing_state.data_context:
            data_context = dict(existing_state.data_context)
        if not data_context and not require_existing_data:
            data_context = await self._build_stage_data_context(
                context=context,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if not data_context:
            message = "请先点击“取数”，等待节点数据准备完成后再执行 AI 分析。"
            self._append_execution_log(
                logs,
                phase="analyze",
                level="error",
                message=message,
                details={"node_id": node_id},
            )
            response = StrategyStudioStageRunResponse(
                ok=False,
                stageId=request.stage_id,
                llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
                error=message,
                dataContext={},
                status="failed",
                logs=logs,
            )
            await self._persist_stage_result(
                context=context,
                node_id=node_id,
                stage_id=request.stage_id,
                ok=False,
                status="failed",
                data_context={},
                json_payload=None,
                text=None,
                error_message=message,
                duration_ms=None,
                model=None,
                log_id=None,
                logs=logs,
            )
            return response

        self._append_execution_log(
            logs,
            phase="analyze",
            message="开始执行 AI 分析",
            details={"node_id": node_id, "template_id": request.template_id or (node.prompt_template_id if node else None)},
        )
        try:
            variables = self._build_stage_variables(
                context=context,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
                data_context=data_context,
            )
            result = await llm_service.run(
                module=_STAGE_TO_LLM_MODULE[request.stage_id],
                variables=variables,
                template_id=request.template_id or variables.get("prompt_template_id"),
                request_id=f"strategy-studio-{context.context_id}-{node_id}-{uuid4().hex[:8]}",
            )
            error_message = result.error
            ok = result.ok
            text = result.text
            json_payload = result.json_payload
            duration_ms = result.duration_ms
            model = result.model
            log_id = result.log_id
            self._append_execution_log(
                logs,
                phase="analyze",
                level="info" if ok else "error",
                message="AI 分析完成" if ok else "AI 分析失败",
                details={
                    "model": model,
                    "duration_ms": duration_ms,
                    "log_id": log_id,
                    "error": error_message,
                },
            )
        except Exception as exc:
            ok = False
            text = None
            json_payload = None
            error_message = str(exc)
            duration_ms = None
            model = None
            log_id = None
            self._append_execution_log(
                logs,
                phase="analyze",
                level="error",
                message="AI 分析调用异常",
                details={"error": error_message},
            )

        await self._persist_stage_result(
            context=context,
            node_id=node_id,
            stage_id=request.stage_id,
            ok=ok,
            status="completed" if ok else "failed",
            data_context=data_context,
            json_payload=json_payload,
            text=text,
            error_message=error_message,
            duration_ms=duration_ms,
            model=model,
            log_id=log_id,
            logs=logs,
        )
        return StrategyStudioStageRunResponse(
            ok=ok,
            stageId=request.stage_id,
            llmModule=_STAGE_TO_LLM_MODULE[request.stage_id],
            text=text,
            jsonPayload=json_payload,
            dataContext=data_context,
            error=error_message,
            status="completed" if ok else "failed",
            durationMs=duration_ms,
            model=model,
            logId=log_id,
            logs=logs,
        )

    def _resolve_requested_node(
        self,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
    ) -> tuple[StrategyStudioLegacyWorkflowNode | None, int]:
        requested_node_id = str(request.variables.get("nodeId") or "").strip()
        for index, node in enumerate(context.workflow_nodes):
            if requested_node_id and node.node_id == requested_node_id:
                return node, index
        for index, node in enumerate(context.workflow_nodes):
            if node.stage_id == request.stage_id:
                return node, index
        return None, len(context.workflow_nodes)

    def _resolve_workflow_definition(
        self,
        *,
        context: StrategyStudioWorkflowContext | None,
        workflow_id: str | None,
        inline_workflow: StrategyStudioWorkflowDefinition | None,
    ) -> StrategyStudioWorkflowDefinition:
        if inline_workflow is not None:
            return inline_workflow.model_copy(deep=True)
        normalized_context = (
            self._normalize_context_request(context)
            if context is not None
            else None
        )
        if workflow_id:
            if normalized_context is not None:
                for workflow in normalized_context.workflow_definitions:
                    if workflow.workflow_id == workflow_id:
                        return workflow.model_copy(deep=True)
            _, workflow = self._find_workflow(workflow_id)
            return workflow
        if normalized_context is not None:
            selected_id = normalized_context.selected_workflow_id
            for workflow in normalized_context.workflow_definitions:
                if workflow.workflow_id == selected_id:
                    return workflow.model_copy(deep=True)
            if normalized_context.workflow_definitions:
                return normalized_context.workflow_definitions[0].model_copy(deep=True)
        list_response = self.list_workflows()
        if list_response.items:
            _, workflow = self._find_workflow(list_response.items[0].workflow_id)
            return workflow
        raise KeyError(workflow_id or "workflow")

    def _find_workflow(
        self,
        workflow_id: str,
    ) -> tuple[StrategyStudioWorkflowContext, StrategyStudioWorkflowDefinition]:
        if self._workflow_store is not None:
            try:
                workflow = self._workflow_store.get_workflow(workflow_id)
                owner_user_id, tenant_id = self._workflow_store.workflow_owner_scope(workflow.workflow_id)
                context = StrategyStudioWorkflowContext(
                    contextId=f"user-workflows-{owner_user_id}",
                    ownerUserId=owner_user_id,
                    tenantId=tenant_id,
                    workflowDefinitions=[],
                    selectedWorkflowId=workflow.workflow_id,
                )
                return context, workflow
            except KeyError:
                pass
        raise KeyError(workflow_id)

    def _resolve_artifact_payload(
        self,
        artifact_id: str,
    ) -> tuple[str, Any, StrategyStudioWorkflowRunState]:
        parts = artifact_id.split(":")
        if len(parts) < 3:
            raise KeyError(artifact_id)
        run_id, node_id, direction = parts[0], parts[1], parts[2]
        run = self.get_workflow_run(run_id)
        node_run = self.get_workflow_run_node(run_id, node_id)
        if direction == "input":
            payload = node_run.inputs
        elif direction == "output":
            payload = node_run.output
        else:
            raise KeyError(artifact_id)
        artifact_type = self._detect_artifact_type(payload)
        return artifact_type, payload, run

    def _detect_artifact_type(self, payload: Any) -> str:
        if isinstance(payload, Mapping):
            if isinstance(payload.get("bars"), Sequence) and not isinstance(payload.get("bars"), (str, bytes)):
                return "bars"
            if isinstance(payload.get("signals"), Sequence) and not isinstance(payload.get("signals"), (str, bytes)):
                return "signals"
        if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            first = payload[0] if payload else None
            if isinstance(first, Mapping) and {"open", "high", "low", "close"} & set(first.keys()):
                return "bars"
            if isinstance(first, Mapping) and "action" in first:
                return "signals"
            return "table"
        if isinstance(payload, str):
            return "text"
        return "object"

    def _artifact_rows(self, artifact_type: str, payload: Any) -> list[dict[str, Any]]:
        if artifact_type == "bars":
            if isinstance(payload, Mapping):
                items = payload.get("bars")
            else:
                items = payload
            return [dict(item) for item in items if isinstance(item, Mapping)] if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []
        if artifact_type == "signals":
            if isinstance(payload, Mapping):
                items = payload.get("signals")
            else:
                items = payload
            return [dict(item) for item in items if isinstance(item, Mapping)] if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) else []
        if artifact_type == "table" and isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            return [dict(item) for item in payload if isinstance(item, Mapping)]
        if artifact_type == "object" and isinstance(payload, Mapping):
            return [{"key": key, "value": value} for key, value in payload.items()]
        if artifact_type == "text":
            return [{"text": payload}]
        return []

    def _build_artifact_preview(self, artifact_type: str, payload: Any) -> dict[str, Any]:
        rows = self._artifact_rows(artifact_type, payload)
        if artifact_type == "bars":
            timestamps = [str(item.get("timestamp") or item.get("time")) for item in rows if item.get("timestamp") or item.get("time")]
            return {
                "type": "bars_preview",
                "rows": len(rows),
                "timeRange": {
                    "start": timestamps[0] if timestamps else None,
                    "end": timestamps[-1] if timestamps else None,
                },
                "head": rows[:20],
            }
        if artifact_type == "signals":
            actions: dict[str, int] = {}
            for row in rows:
                action = str(row.get("action") or "UNKNOWN")
                actions[action] = actions.get(action, 0) + 1
            return {
                "type": "signal_preview",
                "rows": len(rows),
                "counts": actions,
                "head": rows[:20],
            }
        if artifact_type == "table":
            return {"type": "table_preview", "rows": len(rows), "head": rows[:20]}
        if artifact_type == "text":
            text = str(payload or "")
            return {"type": "markdown_preview", "length": len(text), "text": text[:1000]}
        return {"type": "object_preview", "keys": list(payload.keys())[:20] if isinstance(payload, Mapping) else []}

    def _build_artifact_chart(
        self,
        artifact_id: str,
        artifact_type: str,
        payload: Any,
        run: StrategyStudioWorkflowRunState,
        *,
        offset: int = 0,
        limit: int = 500,
    ) -> dict[str, Any]:
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 500), 1), 500)

        def slice_bars(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
            return rows[start : start + size], len(rows)

        def timestamp_key(value: Any) -> str:
            parsed = _parse_datetime(value)
            return parsed.isoformat() if parsed is not None else ""

        def filter_markers(rows: list[dict[str, Any]], bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
            selected_times = {
                timestamp_key(item.get("timestamp") or item.get("time"))
                for item in bars
                if item.get("timestamp") or item.get("time")
            }
            if not selected_times:
                return []
            return [
                item
                for item in rows
                if timestamp_key(item.get("timestamp") or item.get("time")) in selected_times
            ]

        def signal_marker(index: int, row: dict[str, Any]) -> dict[str, Any] | None:
            action = str(row.get("action") or "").strip().upper()
            raw_side = str(row.get("side") or "").strip().upper()
            raw_effect = str(
                row.get("positionEffect")
                or row.get("position_effect")
                or row.get("ibOpenClose")
                or row.get("openClose")
                or ""
            ).strip().lower()
            position_effect = "close" if raw_effect in {"close", "c", "exit"} or action in {
                "CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT", "PARTIAL_EXIT"
            } else "open"

            if raw_side in {"BUY", "LONG"} or action == "EXIT_SHORT":
                side = "buy"
            elif raw_side in {"SELL", "SHORT"} or action in {"SELL", "CLOSE", "EXIT", "EXIT_LONG", "PARTIAL_EXIT"}:
                side = "sell"
            elif action == "BUY":
                side = "buy"
            else:
                return None

            timestamp = row.get("timestamp") or row.get("time")
            if not timestamp:
                return None
            return {
                "id": f"{index}",
                "timestamp": timestamp,
                "side": side,
                "price": row.get("price") or row.get("entryPrice") or row.get("entry_price"),
                "positionEffect": position_effect,
                "label": "C" if position_effect == "close" else "O",
            }

        if artifact_type == "bars":
            rows = self._artifact_rows("bars", payload)
            selected_bars, total = slice_bars(rows)
            return {
                "chartType": "candles_with_markers",
                "artifactId": artifact_id,
                "bars": selected_bars,
                "markers": [],
                "offset": start,
                "limit": size,
                "total": total,
            }
        if artifact_type == "signals":
            signal_rows = self._artifact_rows("signals", payload)
            bars: list[dict[str, Any]] = []
            for node_run in run.node_runs:
                candidate_type = self._detect_artifact_type(node_run.output)
                if candidate_type == "bars":
                    bars = self._artifact_rows("bars", node_run.output)
                    break
            markers = [
                marker
                for index, row in enumerate(signal_rows)
                if (marker := signal_marker(index, row)) is not None
            ]
            selected_bars, total = slice_bars(bars)
            return {
                "chartType": "candles_with_markers",
                "artifactId": artifact_id,
                "bars": selected_bars,
                "markers": filter_markers(markers, selected_bars),
                "offset": start,
                "limit": size,
                "total": total,
            }
        return {"chartType": "unsupported", "artifactId": artifact_id}

    async def _persist_workflow_run(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        run: StrategyStudioWorkflowRunState,
    ) -> None:
        if self._run_store is not None:
            await self._run_store.save_run(run)
            return
        updated_context = context.model_copy(deep=True)
        workflow_runs = dict(updated_context.workflow_runs)
        workflow_runs[run.run_id] = run
        updated_context.workflow_runs = workflow_runs
        if updated_context.selected_workflow_id is None:
            updated_context.selected_workflow_id = run.workflow_id
        await self._save_workflow_context(updated_context)

    def _collect_previous_stage_results(
        self,
        context: StrategyStudioWorkflowContext,
        *,
        until_index: int,
    ) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for index, node in enumerate(context.workflow_nodes):
            if index >= until_index:
                break
            state = context.stage_runs.get(node.node_id)
            if state is None:
                continue
            items[node.node_id] = {
                "nodeId": node.node_id,
                "stageId": node.stage_id,
                "title": node.title,
                "ok": state.ok,
                "updatedAt": state.updated_at,
                "jsonPayload": state.json_payload,
                "dataContext": state.data_context,
                "text": state.text,
                "error": state.error,
                "durationMs": state.duration_ms,
                "model": state.model,
                "logId": state.log_id,
                "auditEventId": state.audit_event_id,
            }
        return items

    async def _build_stage_data_context(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        if request.stage_id == "screener":
            return await self._build_screener_data_context(
                context=context,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "technical":
            return await self._build_technical_data_context(
                context=context,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "options":
            return await self._build_options_data_context(
                context=context,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        return self._build_signal_data_context(
            context=context,
            request=request,
            previous_stage_results=previous_stage_results,
        )

    async def _build_screener_data_context(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        top_candidates = _coerce_int(
            node_config.get("top_candidates", context.screener.top_candidates),
            default=context.screener.top_candidates,
        )
        shortlist_size = _coerce_int(
            node_config.get("shortlist_size", context.screener.shortlist_size),
            default=context.screener.shortlist_size,
        )
        threshold = _coerce_float(
            node_config.get("monthly_change_threshold_pct", context.screener.monthly_change_threshold_pct)
        )
        monthly_threshold = threshold if threshold is not None else context.screener.monthly_change_threshold_pct
        require_abnormal_options_activity = _coerce_bool(
            node_config.get("abnormal_options_activity", context.screener.abnormal_options_activity),
            default=context.screener.abnormal_options_activity,
        )
        universe_instrument = str(
            node_config.get("instrument")
            or context.screener.instrument
            or "STK"
        ).strip() or "STK"
        universe_location = str(
            node_config.get("location_code")
            or node_config.get("locationCode")
            or context.screener.location_code
            or "STK.US.MAJOR"
        ).strip() or "STK.US.MAJOR"
        watchlist = _dedupe_symbols(context.watchlist_symbols)[: max(top_candidates, 1)]
        flow_snapshots = _extract_symbol_snapshot_map(
            node_config,
            "optionFlowSnapshots",
            "option_flow_snapshots",
            "optionFlowData",
            "option_flow_data",
        )
        notes: list[str] = []
        if not flow_snapshots:
            notes.append("当前节点未提供专门的期权流量快照，Flow Premium / IV Rank / Flow Direction 将改用近端期权链横截面代理值。")

        scanner_results: list[dict[str, Any]] = []
        scanner_subscription = node_config.get("scannerSubscription", node_config.get("scanner_subscription"))
        raw_scanner_filters = node_config.get("scannerFilters", node_config.get("scanner_filters"))
        scanner_scan_code = (
            _coerce_non_empty_str(node_config.get("scan_code"))
            or _coerce_non_empty_str(node_config.get("scanCode"))
            or _coerce_non_empty_str(getattr(context.screener, "scan_code", None))
            or _default_scanner_scan_code(universe_instrument)
        )
        if not isinstance(scanner_subscription, Mapping):
            scanner_subscription = {
                "instrument": universe_instrument,
                "location_code": universe_location,
                "scan_code": scanner_scan_code,
                "number_of_rows": top_candidates,
            }
        else:
            scanner_subscription = {
                **dict(scanner_subscription),
                "instrument": universe_instrument,
                "location_code": universe_location,
                "scan_code": _coerce_non_empty_str(
                    dict(scanner_subscription).get("scan_code") or dict(scanner_subscription).get("scanCode")
                )
                or scanner_scan_code,
                "number_of_rows": top_candidates,
            }
        scanner_filters = _normalize_scanner_filters(raw_scanner_filters)
        if not scanner_filters:
            scanner_filters = self._build_default_scanner_filters(
                instrument=universe_instrument,
                require_abnormal_options_activity=require_abnormal_options_activity,
                min_open_interest=context.options.min_open_interest,
                min_option_volume=context.options.min_volume,
                node_config=node_config,
            )
        scanner_result_map: dict[str, dict[str, Any]] = {}
        if self._market_data_client is not None and isinstance(scanner_subscription, Mapping):
            try:
                results = await self._market_data_client.run_scanner(
                    dict(scanner_subscription),
                    scanner_filters or None,
                )
                scanner_results = [dict(item) for item in results if isinstance(item, Mapping)]
            except Exception as exc:
                raise RuntimeError(f"IB scanner 查询失败: {exc}") from exc

        for item in scanner_results:
            symbol = _normalize_symbol(item.get("symbol"))
            if symbol:
                scanner_result_map[symbol] = item
        scanner_symbols = _dedupe_symbols(
            [
                item.get("symbol")
                for item in scanner_results
                if isinstance(item, Mapping)
            ]
        )
        measurement_limit = _coerce_int(
            node_config.get("measurement_limit", node_config.get("measurementLimit")),
            default=min(top_candidates, max(shortlist_size * 2, shortlist_size, 5)),
        )
        symbols_to_measure = scanner_symbols[:measurement_limit]
        metrics: list[dict[str, Any]] = []
        skipped_symbols: list[dict[str, Any]] = []
        notes.append(
            f"本阶段先用 IB scanner 预筛选，再最多对前 {measurement_limit} 个 symbol 拉取日线历史，用于计算近 1 个月涨跌幅和相对成交量。"
        )
        notes.append("IV Rank 当前使用 IB 近端期权链的横截面 IV 百分位代理值，不是严格的 52 周 IV Rank。")
        if scanner_filters:
            notes.append(
                "本次 scanner 预过滤条件: "
                + ", ".join(f"{item['tag']}={item['value']}" for item in scanner_filters)
            )
        for symbol in symbols_to_measure:
            scanner_snapshot = scanner_result_map.get(symbol)
            option_chain_summary: dict[str, Any] | None = None
            option_warning: str | None = None
            if require_abnormal_options_activity or not flow_snapshots:
                try:
                    option_chain_summary = await self._fetch_option_chain_summary(
                        symbol,
                        target_dte_days=context.options.target_dte_days,
                        min_dte_days=max(0, context.options.target_dte_days - 4),
                        max_dte_days=max(context.options.max_dte_days, context.options.target_dte_days + 4),
                        strike_count=2,
                    )
                except Exception as exc:
                    option_warning = str(exc)
                    option_chain_summary = None
            try:
                bars = await self._fetch_symbol_bars(
                    symbol,
                    timeframe=context.technical.primary_interval,
                    lookback_days=90,
                )
            except Exception as exc:
                skipped_symbols.append(
                    {
                        "symbol": symbol,
                        "step": "historical_bars",
                        "reason": str(exc),
                    }
                )
                bars = []
            metrics.append(
                self._build_screener_symbol_snapshot(
                    symbol=symbol,
                    bars=bars,
                    flow_snapshot=flow_snapshots.get(symbol),
                    option_chain_summary=option_chain_summary,
                    monthly_threshold=monthly_threshold,
                    scanner_snapshot=scanner_snapshot,
                    scanner_scan_code=scanner_scan_code,
                )
            )
            if option_warning:
                metrics[-1]["option_chain_warning"] = option_warning
                notes.append(f"{symbol} 期权链快照不可用，本次仅用 K 线数据完成涨跌幅筛选: {option_warning}")
            if not bars and _scan_code_implies_positive_momentum(scanner_scan_code):
                notes.append(
                    f"{symbol} 历史 K 线不可用，本次使用 scanner 排名作为动量代理，不再因为单票缺失历史而丢掉整轮候选。"
                )
        eligible = [
            item
            for item in metrics
            if item.get("passes_momentum_filter") is True
            and (
                not require_abnormal_options_activity
                or item.get("passes_abnormal_options_filter") is True
            )
        ]
        eligible.sort(
            key=lambda item: (
                _coerce_float(item.get("monthly_roc_pct"))
                if _coerce_float(item.get("monthly_roc_pct")) is not None
                else float(top_candidates) - (_coerce_float(item.get("scanner_rank")) or float(top_candidates)),
                _coerce_float(item.get("flow_premium")) or float("-inf"),
                _coerce_float(item.get("relative_volume")) or float("-inf"),
            ),
            reverse=True,
        )
        return {
            "stage": "screener",
            "workflowIntent": "prepare_data_then_ai_analysis",
            "universe": {
                "instrument": universe_instrument,
                "locationCode": universe_location,
            },
            "watchlistSymbols": watchlist,
            "scannerQuery": {
                "instrument": universe_instrument,
                "locationCode": universe_location,
                "scanCode": scanner_subscription.get("scan_code") or scanner_subscription.get("scanCode"),
                "numberOfRows": scanner_subscription.get("number_of_rows") or scanner_subscription.get("numberOfRows"),
                "filterCount": len(scanner_filters),
            },
            "scannerResults": scanner_results[:top_candidates],
            "symbolsMeasured": list(symbols_to_measure),
            "skippedSymbols": skipped_symbols,
            "abnormalOptionsActivityRequired": require_abnormal_options_activity,
            "monthlyChangeThresholdPct": monthly_threshold,
            "shortlistSize": shortlist_size,
            "measurementLimit": measurement_limit,
            "expectedOptionFlowFields": list(_FLOW_FIELD_KEYS),
            "marketSnapshots": metrics,
            "eligibleSymbols": eligible[:shortlist_size],
            "previousStageResults": dict(previous_stage_results),
            "notes": notes,
        }

    async def _build_technical_data_context(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        explicit_symbol = _normalize_symbol(request.symbol)
        candidate_symbols = (
            [explicit_symbol]
            if explicit_symbol
            else self._resolve_symbols_from_previous_results(previous_stage_results)
        )
        if not candidate_symbols:
            candidate_symbols = _dedupe_symbols(context.watchlist_symbols)[:10]
        top_ranked = _coerce_int(
            node_config.get("top_ranked", context.screener.shortlist_size),
            default=context.screener.shortlist_size,
        )
        metrics: list[dict[str, Any]] = []
        for symbol in candidate_symbols[:10]:
            bars = await self._fetch_symbol_bars(symbol, timeframe=context.technical.primary_interval, lookback_days=220)
            metrics.append(self._build_technical_snapshot(symbol, bars))
        return {
            "stage": "technical",
            "workflowIntent": "calculate_indicators_then_ai_analysis",
            "analysisInterval": context.technical.primary_interval,
            "executionInterval": context.technical.execution_interval,
            "holdingPeriodDays": context.technical.holding_period_days,
            "requestedTopRanked": top_ranked,
            "candidateSymbols": candidate_symbols[:10],
            "technicalSnapshots": metrics,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    async def _build_options_data_context(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        explicit_symbol = _normalize_symbol(request.symbol)
        symbols = [explicit_symbol] if explicit_symbol else self._resolve_symbols_from_previous_results(previous_stage_results)
        if not symbols:
            symbols = _dedupe_symbols(context.watchlist_symbols)[:3]
        symbols = symbols[:3]
        capability = await self.check_options_capability()
        chain_snapshots = _extract_symbol_snapshot_map(
            node_config,
            "optionChainSnapshots",
            "option_chain_snapshots",
            "optionChainData",
            "option_chain_data",
        )
        notes = list(capability.notes)
        if capability.option_chain_support is False and not chain_snapshots:
            notes.append("当前系统尚未提供标准化期权链查询；可先通过节点配置注入 option chain snapshot 进行验证。")
        underlyings: list[dict[str, Any]] = []
        option_chains: list[dict[str, Any]] = []
        for symbol in symbols:
            bars = await self._fetch_symbol_bars(symbol, timeframe=context.technical.primary_interval, lookback_days=120)
            underlyings.append(self._build_underlying_snapshot(symbol, bars))
            chain_payload = chain_snapshots.get(symbol)
            if chain_payload is None:
                fetched_chain = await self._fetch_option_chain_summary(
                    symbol,
                    target_dte_days=context.options.target_dte_days,
                    min_dte_days=max(0, context.options.target_dte_days - 3),
                    max_dte_days=max(context.options.max_dte_days, context.options.target_dte_days + 5),
                    strike_count=3,
                )
                chain_payload = dict(fetched_chain) if fetched_chain else None
            option_chains.append(
                {
                    "symbol": symbol,
                    "available": isinstance(chain_payload, Mapping),
                    "contracts": self._normalize_option_chain_snapshot(chain_payload),
                }
            )
        return {
            "stage": "options",
            "workflowIntent": "prepare_options_context_then_ai_analysis",
            "targetDteDays": context.options.target_dte_days,
            "maxDteDays": context.options.max_dte_days,
            "capability": capability.model_dump(by_alias=True),
            "symbols": symbols,
            "underlyingSnapshots": underlyings,
            "optionChains": option_chains,
            "previousStageResults": dict(previous_stage_results),
            "notes": notes,
        }

    def _build_signal_data_context(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        selected_setup = self._extract_selected_setup(previous_stage_results)
        explicit_symbol = _normalize_symbol(request.symbol)
        return {
            "stage": "signal",
            "workflowIntent": "normalize_setup_into_trade_signal",
            "symbol": explicit_symbol or _normalize_symbol(selected_setup.get("symbol")) or self._resolve_primary_symbol(context, None),
            "selectedSetup": selected_setup,
            "binding": context.binding.model_dump(by_alias=True),
            "defaultQuantity": context.signal.default_quantity,
            "signalChannel": context.signal.channel,
            "mode": context.signal.mode,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    def _build_stage_variables(
        self,
        *,
        context: StrategyStudioWorkflowContext,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
        data_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        base = {
            "context": context.model_dump(by_alias=True),
            "watchlist_symbols": context.watchlist_symbols,
            "holding_period_days": context.technical.holding_period_days,
            "analysis_interval": context.technical.primary_interval,
            "execution_interval": context.technical.execution_interval,
            "target_dte_days": context.options.target_dte_days,
            "source_prompt_summary": list(_WORKFLOW_SUMMARY),
            "workflow_summary": list(_WORKFLOW_SUMMARY),
            "workflow_nodes": [workflow_node.model_dump(by_alias=True) for workflow_node in context.workflow_nodes],
            "previous_stage_results": dict(previous_stage_results),
            "data_context": dict(data_context),
            **dict(request.variables),
        }
        if node is not None:
            base.setdefault("node_config", dict(node.config))
            base.setdefault("node_title", node.title)
            if request.template_id is None and node.prompt_template_id:
                base.setdefault("prompt_template_id", node.prompt_template_id)
        if request.symbol:
            base["symbol"] = request.symbol.strip().upper()
        elif request.stage_id == "signal":
            signal_symbol = _normalize_symbol(data_context.get("symbol"))
            if signal_symbol:
                base["symbol"] = signal_symbol
        else:
            symbols = self._resolve_symbols_from_data_context(data_context)
            if symbols:
                base["symbol"] = symbols[0]
        return base

    async def _fetch_symbol_bars(
        self,
        symbol: str,
        *,
        timeframe: str,
        lookback_days: int,
    ) -> list[dict[str, Any]]:
        client = self._market_data_client
        if client is None:
            raise RuntimeError("Market data client is not configured")
        try:
            response = await client.fetch_historical(
                symbol=symbol,
                timeframe=timeframe,
                start=datetime.now(UTC) - timedelta(days=max(lookback_days, 5)),
                end=datetime.now(UTC),
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to load historical bars for {symbol} ({timeframe}): {exc}"
            ) from exc
        if not response.items:
            raise RuntimeError(f"No historical bars returned for {symbol} ({timeframe})")
        return _bars_to_dicts(response.items)

    async def _fetch_option_chain_summary(
        self,
        symbol: str,
        *,
        target_dte_days: int,
        min_dte_days: int,
        max_dte_days: int,
        strike_count: int,
    ) -> dict[str, Any] | None:
        client = self._market_data_client
        if client is None:
            raise RuntimeError("Market data client is not configured")
        try:
            payload = await client.fetch_option_chain(
                symbol=symbol,
                target_dte_days=target_dte_days,
                min_dte_days=min_dte_days,
                max_dte_days=max_dte_days,
                strike_count=strike_count,
                include_quotes=True,
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to load option chain for {symbol}: {exc}") from exc
        payload_dict = payload.model_dump(mode="json")
        raw_contracts = payload_dict.get("contracts")
        if not isinstance(raw_contracts, Sequence) or isinstance(raw_contracts, (str, bytes)) or not raw_contracts:
            raise RuntimeError(f"Option chain for {symbol} returned no contracts")
        return payload_dict

    def _build_screener_symbol_snapshot(
        self,
        *,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
        flow_snapshot: Mapping[str, Any] | None,
        option_chain_summary: Mapping[str, Any] | None,
        monthly_threshold: float,
        scanner_snapshot: Mapping[str, Any] | None,
        scanner_scan_code: str | None,
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        volumes = [_coerce_float(bar.get("volume")) for bar in bars]
        close_values = [value for value in closes if value is not None]
        volume_values = [value for value in volumes if value is not None]
        last_close = close_values[-1] if close_values else None
        monthly_roc = None
        if len(close_values) >= 22 and close_values[-22] not in (None, 0):
            monthly_roc = ((close_values[-1] / close_values[-22]) - 1.0) * 100.0
        average_volume_20 = mean(volume_values[-20:]) if len(volume_values) >= 20 else None
        latest_volume = volume_values[-1] if volume_values else None
        relative_volume = None
        if average_volume_20 not in (None, 0) and latest_volume is not None:
            relative_volume = latest_volume / average_volume_20
        snapshot = dict(flow_snapshot or {})
        contracts = _option_snapshot_contracts(option_chain_summary or {})
        call_premium = 0.0
        put_premium = 0.0
        iv_values: list[float] = []
        for item in contracts:
            chain_snapshot = item.get("snapshot")
            if not isinstance(chain_snapshot, Mapping):
                continue
            volume = _coerce_float(chain_snapshot.get("volume")) or 0.0
            mid_price = _option_mid_price(chain_snapshot) or 0.0
            premium = mid_price * volume * 100.0
            right = str(item.get("right") or "").strip().upper()
            if right == "P":
                put_premium += premium
            else:
                call_premium += premium
            model_greeks = chain_snapshot.get("modelGreeks")
            if isinstance(model_greeks, Mapping):
                iv = _coerce_float(model_greeks.get("impliedVol"))
                if iv is not None:
                    iv_values.append(iv)
            implied = _coerce_float(chain_snapshot.get("impliedVolatility"))
            if implied is not None:
                iv_values.append(implied)
        derived_flow_premium = call_premium + put_premium
        derived_flow_direction = "BALANCED"
        if call_premium > put_premium * 1.2:
            derived_flow_direction = "CALL_HEAVY"
        elif put_premium > call_premium * 1.2:
            derived_flow_direction = "PUT_HEAVY"
        iv_rank_proxy = None
        if iv_values:
            sorted_ivs = sorted(iv_values)
            median_iv = sorted_ivs[len(sorted_ivs) // 2]
            low = sorted_ivs[0]
            high = sorted_ivs[-1]
            if high > low:
                iv_rank_proxy = ((median_iv - low) / (high - low)) * 100.0
        flow_direction = str(snapshot.get("flow_direction")).strip().upper() if snapshot.get("flow_direction") else None
        abnormal_options_activity = snapshot.get("abnormal_options_activity")
        if abnormal_options_activity is None:
            abnormal_options_activity = snapshot.get("abnormalOptionsActivity")
        if abnormal_options_activity is None and derived_flow_premium > 0:
            abnormal_options_activity = True
        momentum_source = "historical"
        passes_momentum_filter = monthly_roc is not None and monthly_roc >= monthly_threshold
        if monthly_roc is None:
            momentum_source = "unavailable"
            if _scan_code_implies_positive_momentum(scanner_scan_code) and scanner_snapshot is not None:
                passes_momentum_filter = True
                momentum_source = "scanner"
        passes_abnormal_options_filter = bool(abnormal_options_activity)
        return {
            "symbol": symbol,
            "close": last_close,
            "monthly_roc_pct": monthly_roc,
            "average_volume_20d": average_volume_20,
            "latest_volume": latest_volume,
            "relative_volume": _coerce_float(snapshot.get("relative_volume")) or _coerce_float(snapshot.get("relativeVolume")) or relative_volume,
            "flow_premium": _coerce_float(snapshot.get("flow_premium")) or _coerce_float(snapshot.get("flowPremium")) or derived_flow_premium,
            "iv_rank": _coerce_float(snapshot.get("iv_rank")) or _coerce_float(snapshot.get("ivRank")) or iv_rank_proxy,
            "flow_direction": flow_direction or derived_flow_direction,
            "abnormal_options_activity": abnormal_options_activity,
            "passes_momentum_filter": passes_momentum_filter,
            "passes_abnormal_options_filter": passes_abnormal_options_filter,
            "momentum_source": momentum_source,
            "scanner_rank": _coerce_float((scanner_snapshot or {}).get("rank")),
            "scanner_scan_code": scanner_scan_code,
            "market_data_points": len(bars),
            "option_chain_summary": dict(option_chain_summary or {}),
            "data_status": "scanner_only" if not bars else ("partial" if not flow_snapshot else "ready"),
        }

    def _build_technical_snapshot(
        self,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        values = [value for value in closes if value is not None]
        volumes = [_coerce_float(bar.get("volume")) for bar in bars]
        volume_values = [value for value in volumes if value is not None]
        ema12 = _ema_series(values, 12)
        ema26 = _ema_series(values, 26)
        macd_line = None
        macd_signal = None
        macd_hist = None
        if ema12 and ema26 and len(ema12) == len(ema26):
            macd_series = [fast - slow for fast, slow in zip(ema12, ema26)]
            signal_series = _ema_series(macd_series, 9)
            if macd_series:
                macd_line = macd_series[-1]
            if signal_series:
                macd_signal = signal_series[-1]
            if macd_line is not None and macd_signal is not None:
                macd_hist = macd_line - macd_signal
        bollinger = _bollinger(values, 20)
        average_volume_20 = mean(volume_values[-20:]) if len(volume_values) >= 20 else None
        latest_volume = volume_values[-1] if volume_values else None
        relative_volume = None
        if average_volume_20 not in (None, 0) and latest_volume is not None:
            relative_volume = latest_volume / average_volume_20
        return {
            "symbol": symbol,
            "close": values[-1] if values else None,
            "sma20": _sma(values, 20),
            "sma50": _sma(values, 50),
            "sma200": _sma(values, 200),
            "rsi14": _rsi(values, 14),
            "macd": {
                "line": macd_line,
                "signal": macd_signal,
                "histogram": macd_hist,
            },
            "bollinger": bollinger,
            "atr14": _atr(bars, 14),
            "monthly_roc_pct": ((values[-1] / values[-22]) - 1.0) * 100.0 if len(values) >= 22 and values[-22] not in (None, 0) else None,
            "realized_volatility_20d": _realized_volatility(values[-21:]) if len(values) >= 21 else None,
            "relative_volume": relative_volume,
            "average_volume_20d": average_volume_20,
            "latest_volume": latest_volume,
            "recent_high_20d": max(values[-20:]) if len(values) >= 20 else None,
            "recent_low_20d": min(values[-20:]) if len(values) >= 20 else None,
            "bars": len(values),
        }

    def _build_underlying_snapshot(
        self,
        symbol: str,
        bars: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        closes = [_coerce_float(bar.get("close")) for bar in bars]
        values = [value for value in closes if value is not None]
        return {
            "symbol": symbol,
            "close": values[-1] if values else None,
            "atr14": _atr(bars, 14),
            "realized_volatility_20d": _realized_volatility(values[-21:]) if len(values) >= 21 else None,
            "recent_high_20d": max(values[-20:]) if len(values) >= 20 else None,
            "recent_low_20d": min(values[-20:]) if len(values) >= 20 else None,
            "monthly_roc_pct": ((values[-1] / values[-22]) - 1.0) * 100.0 if len(values) >= 22 and values[-22] not in (None, 0) else None,
            "bars": len(values),
        }

    def _normalize_option_chain_snapshot(
        self,
        payload: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not isinstance(payload, Mapping):
            return []
        raw_contracts = payload.get("contracts", payload.get("items", payload.get("options")))
        if not isinstance(raw_contracts, Sequence) or isinstance(raw_contracts, (str, bytes)):
            return []
        contracts: list[dict[str, Any]] = []
        for item in raw_contracts:
            if not isinstance(item, Mapping):
                continue
            snapshot = item.get("snapshot")
            snapshot_mapping = snapshot if isinstance(snapshot, Mapping) else {}
            model_greeks = snapshot_mapping.get("modelGreeks")
            model_greeks_mapping = model_greeks if isinstance(model_greeks, Mapping) else {}
            contracts.append(
                {
                    "contract": item.get("localSymbol")
                    or (item.get("contract").get("localSymbol") if isinstance(item.get("contract"), Mapping) else None)
                    or item.get("contract"),
                    "expiry": item.get("expiry")
                    or (item.get("contract").get("lastTradeDateOrContractMonth") if isinstance(item.get("contract"), Mapping) else None)
                    or item.get("lastTradeDateOrContractMonth"),
                    "dte_days": _coerce_float(item.get("dte_days") or item.get("dteDays")),
                    "strike": _coerce_float(item.get("strike")),
                    "right": item.get("right")
                    or (item.get("contract").get("right") if isinstance(item.get("contract"), Mapping) else None),
                    "bid": _coerce_float(snapshot_mapping.get("bid")),
                    "ask": _coerce_float(snapshot_mapping.get("ask")),
                    "mid": _option_mid_price(snapshot_mapping),
                    "last": _coerce_float(snapshot_mapping.get("last")),
                    "delta": _coerce_float(model_greeks_mapping.get("delta")),
                    "gamma": _coerce_float(model_greeks_mapping.get("gamma")),
                    "theta": _coerce_float(model_greeks_mapping.get("theta")),
                    "vega": _coerce_float(model_greeks_mapping.get("vega")),
                    "iv": _coerce_float(model_greeks_mapping.get("impliedVol"))
                    or _coerce_float(snapshot_mapping.get("impliedVolatility")),
                    "open_interest": _coerce_float(snapshot_mapping.get("callOpenInterest"))
                    or _coerce_float(snapshot_mapping.get("putOpenInterest"))
                    or _coerce_float(item.get("open_interest") or item.get("openInterest")),
                    "volume": _coerce_float(snapshot_mapping.get("volume")) or _coerce_float(item.get("volume")),
                }
            )
        return contracts

    def _resolve_symbols_from_previous_results(
        self,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> list[str]:
        symbols: list[str] = []
        for state in previous_stage_results.values():
            payload = state.get("jsonPayload")
            symbols.extend(_extract_candidate_symbols(payload))
        return _dedupe_symbols(symbols)

    def _resolve_symbols_from_data_context(self, data_context: Mapping[str, Any]) -> list[str]:
        collected: list[str] = []
        for key in ("symbols", "candidateSymbols", "watchlistSymbols"):
            raw = data_context.get(key)
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                collected.extend(raw)
        eligible = data_context.get("eligibleSymbols")
        if isinstance(eligible, Sequence) and not isinstance(eligible, (str, bytes)):
            for item in eligible:
                if isinstance(item, Mapping):
                    collected.append(item.get("symbol"))
        return _dedupe_symbols(collected)

    def _extract_selected_setup(
        self,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        for state in reversed(list(previous_stage_results.values())):
            payload = state.get("jsonPayload")
            if not isinstance(payload, Mapping):
                continue
            selected = payload.get("selected")
            if isinstance(selected, Mapping):
                return dict(selected)
            opportunities = payload.get("opportunities")
            if isinstance(opportunities, Sequence) and opportunities and isinstance(opportunities[0], Mapping):
                return dict(opportunities[0])
            if payload.get("action") and payload.get("symbol"):
                return dict(payload)
        return {}

    @staticmethod
    def _resolve_primary_symbol(
        context: StrategyStudioWorkflowContext,
        preferred: str | None,
        *,
        workflow: StrategyStudioWorkflowDefinition | None = None,
    ) -> str | None:
        if isinstance(preferred, str) and preferred.strip():
            return preferred.strip().upper()
        selected_workflow = workflow or (
            context.workflow_definitions[0] if context.workflow_definitions else None
        )
        workflow_symbol = (
            _normalize_symbol(selected_workflow.execution_profile.symbol)
            if selected_workflow is not None
            else None
        )
        if workflow_symbol:
            return workflow_symbol
        for symbol in context.watchlist_symbols:
            if isinstance(symbol, str) and symbol.strip():
                return symbol.strip().upper()
        return None

    @staticmethod
    def _ensure_workflow_binding_symbol(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> str:
        workflow_symbol = _normalize_symbol(workflow.execution_profile.symbol)
        if workflow_symbol:
            return workflow_symbol
        workflow_name = workflow.name.strip() if isinstance(workflow.name, str) and workflow.name.strip() else workflow.workflow_id
        raise ValueError(
            f"Cannot bind workflow '{workflow_name}': workflow symbol is not configured. "
            "Please set execution profile symbol before binding."
        )

    def _emit_audit_event(
        self,
        event_name: str,
        *,
        strategy_id: str | None = None,
        symbols: list[str] | None = None,
        params: Mapping[str, Any] | None = None,
        level: str = "info",
    ) -> str | None:
        reporter = self._audit_reporter
        if reporter is None:
            return None
        return reporter.emit_nowait(
            event_name=event_name,
            stage="strategy_studio_pipeline",
            level=level,
            strategy_id=strategy_id,
            symbols=symbols or [],
            params=params or {},
        )


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, str) and value.strip():
        text = value.strip().replace(" ", "T")
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None
