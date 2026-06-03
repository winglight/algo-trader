"""Core orchestration logic for Strategy Studio."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import sqrt
from statistics import mean, pstdev
from typing import Any, Literal, Mapping, Sequence
from uuid import uuid4

import httpx
import yaml

from src.common.audit import AuditEventReporter
from src.common.strategy_bundle_signing import sign_release_metadata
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
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecCompatibilityReport,
    StrategySpecReleaseMetadata,
    StrategySpecRuntimeProfile,
    StrategySpecDocument,
    StrategySpecMetadata,
    build_subscription_item_id,
    compute_strategy_spec_hash,
)
from src.common.risk_ee_spec import (
    build_default_order_spec,
    build_legacy_asset_exit_engine_spec,
    build_minimal_risk_management_spec,
    build_percent_exit_engine_spec,
    get_ee_template_registry,
    get_risk_rule_registry,
    validate_strategy_spec_risk_ee,
)
from src.common.service_channels import SPEC_CHANNEL_DEFAULTS
from src.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from src.llm import LlmService

from .repository import (
    StrategyStudioBindingStore,
    StrategyStudioPresetStore,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkflowRunStore,
    StrategyStudioWorkspaceStore,
    _preset_from_payload,
)
from .schemas import (
    STRATEGY_STUDIO_SPEC_TEMPLATE_ID,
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
    StrategyStudioStrategySpecDeployRequest,
    StrategyStudioStrategySpecDeployResponse,
    StrategyStudioSpecDeploymentListResponse,
    StrategyStudioSpecDeploymentRecord,
    StrategyStudioSpecNodeSummary,
    StrategyStudioSpecSubscriptionSummary,
    StrategyStudioSpecSummaryResponse,
    StrategyStudioStrategySpecValidateRequest,
    StrategyStudioStrategySpecValidateResponse,
    StrategyStudioMountedRiskSummary,
    StrategyStudioRuntimeObjectSummary,
    StrategyStudioRuntimeSummaryResponse,
    StrategyStudioCompatibilityCheckRequest,
    StrategyStudioCompatibilityCheckResponse,
    StrategyStudioReleasePackageDetailResponse,
    StrategyStudioReleasePackageListResponse,
    StrategyStudioReleasePackageSummary,
    StrategyStudioReleaseCompareResponse,
    StrategyStudioReleaseVersionListResponse,
    StrategyStudioReleaseVersionSummary,
    StrategyStudioRuntimeProfileListResponse,
    StrategyStudioSubscriptionTarget,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowVersionListResponse,
    StrategyStudioWorkflowVersionSummary,
    StrategyStudioWorkflowBindingResolutionResponse,
    StrategyStudioPreset,
    StrategyStudioPresetDetailResponse,
    StrategyStudioPresetImportRequest,
    StrategyStudioPresetImportResponse,
    StrategyStudioPresetInstallRequest,
    StrategyStudioPresetListResponse,
    StrategyStudioPresetSummary,
    StrategyStudioPresetVersionListResponse,
    StrategyStudioPresetVersionSummary,
    StrategyStudioPresetValidateRequest,
    StrategyStudioPresetValidateResponse,
    StrategyStudioWorkflowFromPresetRequest,
    StrategyStudioWorkflowFromPresetResponse,
    StrategyStudioWorkflowSyncPresetRequest,
    StrategyStudioWorkflowSyncPresetResponse,
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioEffectiveRuntimePreviewResponse,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioRiskEEValidateResponse,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioSpecMigrationResponse,
    StrategyStudioSpecTemplateListResponse,
    StrategyStudioWorkflowNodeRunListResponse,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowRunResponse,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowRunListResponse,
    StrategyStudioWorkflowSummary,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowValidationIssue,
    StrategyStudioWorkflowValidateResponse,
    StrategyStudioLegacyWorkflowNode,
    StrategyStudioWorkspace,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioWorkspaceResponse,
    normalize_strategy_studio_template_id,
    normalize_workflow_edge_from_path,
)
from .workflow_engine import StrategyStudioWorkflowEngine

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
        "nodes": [node.model_dump(by_alias=True, mode="json") for node in workflow.nodes],
        "edges": [edge.model_dump(by_alias=True, mode="json") for edge in workflow.edges],
        "outputNodeId": workflow.output_node_id,
        "settings": workflow.settings,
    }


def _preset_version_payload(preset: StrategyStudioPreset) -> dict[str, Any]:
    return {
        "baseName": preset.base_name,
        "category": preset.category,
        "description": preset.description,
        "lifecycle": preset.lifecycle,
        "tags": preset.tags,
        "parameters": preset.parameters,
        "workflow": preset.workflow.model_dump(by_alias=True, mode="json"),
        "source": preset.source,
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


def _release_package_key(workspace_id: str, workflow_id: str) -> str:
    return f"{workspace_id}__{workflow_id}"


def _release_version_label(deploy_version: int) -> str:
    return f"v{max(1, int(deploy_version))}"


def _default_runtime_profiles() -> list[StrategySpecRuntimeProfile]:
    return [
        StrategySpecRuntimeProfile(
            profileKey="strategy-spec-service-default",
            runtimeFamily="strategy-spec-service",
            runtimeVersion="spec.v2",
            supportedNodeTypes=[],
            supportedOrderModes=["paper", "live", "simulation"],
            supportedRiskSpecTypes=["strategy_rules", "asset_rules", "global_rules"],
            supportedMarketStreams=["bars", "ticker", "latest_price", "dom", "news", "calendar", "custom"],
        ),
        StrategySpecRuntimeProfile(
            profileKey="algo-trader-local-default",
            runtimeFamily="algo-trader-local",
            runtimeVersion="0.1.0",
            supportedNodeTypes=[
                "input.market_bars",
                "source.market_bars",
                "source.market_quote",
                "source.account_positions",
                "feature.indicator_pack",
                "analysis.market_regime",
                "analysis.news_sentiment",
                "strategy.trend_tracker",
                "decision.signal_rule_engine",
                "decision.coded_signal",
                "signal.rule_engine",
                "signal.trade_plan",
                "risk.signal_guardrails",
                "risk.trend_guardrails",
                "execution.trade_signal_batch",
            ],
            supportedOrderModes=["paper", "live"],
            supportedRiskSpecTypes=["strategy_rules", "asset_rules", "global_rules"],
            supportedMarketStreams=["bars", "news"],
        ),
    ]


def _node_output_object_type(node_type: str) -> str:
    normalized = (node_type or "").strip().lower()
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


def _merge_preset_default_parameters(
    preset: StrategyStudioPreset,
    overrides: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    fields = preset.parameters.get("fields")
    if isinstance(fields, Sequence) and not isinstance(fields, (str, bytes, bytearray)):
        for field in fields:
            if not isinstance(field, Mapping):
                continue
            name = str(field.get("name") or "").strip()
            if not name or field.get("default") is None:
                continue
            merged[name] = field.get("default")
    if isinstance(overrides, Mapping):
        for key, value in overrides.items():
            merged[str(key)] = value
    return merged


def _increment_semver_patch(version: str | None) -> str:
    token = str(version or "1.0.0").strip() or "1.0.0"
    parts = token.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return "1.0.1"
    major, minor, patch = [int(part) for part in parts]
    return f"{major}.{minor}.{patch + 1}"


def _preset_version_label(revision_number: int) -> str:
    return f"v{max(1, int(revision_number))}"


def _strip_preset_version_suffix(name: str | None) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    for marker in (" [v", " [V"):
        index = text.rfind(marker)
        if index > 0 and text.endswith("]"):
            candidate = text[index + 3 : -1]
            if candidate.isdigit():
                return text[:index].strip()
    return text


def _preset_display_name(base_name: str, revision_number: int) -> str:
    normalized_base = _strip_preset_version_suffix(base_name) or "Preset"
    return f"{normalized_base} [{_preset_version_label(revision_number)}]"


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
    true_ranges: list[float] = []
    previous_close: float | None = None
    for bar in bars:
        high = _coerce_float(bar.get("high"))
        low = _coerce_float(bar.get("low"))
        close = _coerce_float(bar.get("close"))
        if high is None or low is None or close is None:
            continue
        if previous_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - previous_close), abs(low - previous_close))
        previous_close = close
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
    workspace_id: str | None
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
        workspace_store: StrategyStudioWorkspaceStore,
        workflow_store: StrategyStudioWorkflowDefinitionStore | None = None,
        binding_store: StrategyStudioBindingStore | None = None,
        run_store: StrategyStudioWorkflowRunStore | None = None,
        preset_store: StrategyStudioPresetStore | None = None,
        signal_channel: str,
        stage_job_channel: str,
        workflow_run_channel: str = _WORKFLOW_RUN_TOPIC,
        market_data_service_url: str | None = None,
        market_data_request_timeout: float = 10.0,
        publisher: PubSubChannel | None = None,
        llm_service: LlmService | None = None,
        audit_reporter: AuditEventReporter | None = None,
        market_data_client: MarketDataServiceClient | None = None,
        bundle_signature_key_id: str = "studio-default",
        bundle_signature_secret: str = "strategy-studio-dev-signing-secret",
    ) -> None:
        self._workspace_store = workspace_store
        self._workflow_store = workflow_store
        self._binding_store = binding_store
        self._run_store = run_store
        self._preset_store = preset_store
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
        self._bundle_signature_key_id = str(bundle_signature_key_id or "").strip() or "studio-default"
        self._bundle_signature_secret = str(bundle_signature_secret or "").strip() or "strategy-studio-dev-signing-secret"
        self._runtime_profiles = {
            item.profile_key: item for item in _default_runtime_profiles()
        }
        self._stage_jobs: dict[str, _StageJobState] = {}
        self._stage_job_tasks: dict[str, asyncio.Task[None]] = {}
        self._workflow_run_tasks: dict[str, asyncio.Task[None]] = {}
        self._workflow_run_events: dict[str, list[dict[str, Any]]] = {}
        self._workflow_engine = StrategyStudioWorkflowEngine(
            market_data_client=market_data_client,
            workflow_resolver=self._load_workflow_definition_for_engine,
            run_recorder=self._record_nested_workflow_run,
            event_emitter=self._record_workflow_event,
        )

    def list_workspaces(self) -> StrategyStudioWorkspaceListResponse:
        return self._workspace_store.list_workspaces()

    def list_workflows(self) -> StrategyStudioWorkflowListResponse:
        if self._workflow_store is not None:
            items: list[StrategyStudioWorkflowSummary] = []
            for workflow, source_workspace_id in self._workflow_store.list_items():
                try:
                    workspace = self._workspace_store.get_workspace(source_workspace_id)
                    fallback_binding = workspace.binding
                    updated_at = self._workflow_store.updated_at
                except KeyError:
                    fallback_binding = StrategyStudioBinding()
                    updated_at = self._workflow_store.updated_at
                binding = (
                    self._binding_store.get_binding(workflow.workflow_id)
                    if self._binding_store is not None
                    else fallback_binding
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
                        sourceWorkspaceId=source_workspace_id,
                        boundStrategyId=binding.strategy_id,
                        boundStrategyName=binding.strategy_name,
                        online=bool(binding.online),
                        origin=workflow.origin,
                        metadata=workflow.metadata or {},
                        updatedAt=updated_at,
                    )
                )
            items.sort(key=lambda item: item.name.lower())
            return StrategyStudioWorkflowListResponse(items=items)

        workspaces = self._workspace_store.list_workspace_models()
        items: list[StrategyStudioWorkflowSummary] = []
        for workspace in workspaces:
            for workflow in workspace.workflow_definitions:
                binding = (
                    self._binding_store.get_binding(workflow.workflow_id)
                    if self._binding_store is not None
                    else workspace.binding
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
                        sourceWorkspaceId=workspace.workspace_id,
                        boundStrategyId=binding.strategy_id,
                        boundStrategyName=binding.strategy_name,
                        online=bool(binding.online),
                        origin=workflow.origin,
                        metadata=workflow.metadata or {},
                        updatedAt=self._workspace_store.updated_at,
                    )
                )
        items.sort(key=lambda item: item.name.lower())
        return StrategyStudioWorkflowListResponse(items=items)

    def get_workflow(self, workflow_id: str, *, include_runs: bool = False) -> StrategyStudioWorkflowDetailResponse:
        workspace, workflow = self._find_workflow(workflow_id)
        binding = self._binding_store.get_binding(workflow.workflow_id) if self._binding_store is not None else workspace.binding
        workflow_runs = {}
        if include_runs:
            workflow_runs = self._run_store.list_runs(workflow.workflow_id) if self._run_store is not None else {
                run_id: run
                for run_id, run in workspace.workflow_runs.items()
                if run.workflow_id == workflow.workflow_id
            }
        return StrategyStudioWorkflowDetailResponse(
            workflow=workflow,
            sourceWorkspaceId=workspace.workspace_id,
            binding=binding,
            workflowRuns=workflow_runs,
            updatedAt=(self._workflow_store.updated_at if self._workflow_store is not None else self._workspace_store.updated_at),
        )

    async def get_workflow_detail(self, workflow_id: str, *, include_runs: bool = False) -> StrategyStudioWorkflowDetailResponse:
        detail = self.get_workflow(workflow_id, include_runs=include_runs)
        if self._workflow_store is None:
            return detail
        version_number, updated_at, synced_to_preset, synced_to_preset_at = await self._workflow_store.get_current_version_state(workflow_id)
        latest_version = await self._workflow_store.get_latest_workflow_version_number(workflow_id)
        return detail.model_copy(
            update={
                "version_number": version_number,
                "synced_to_preset": synced_to_preset,
                "synced_to_preset_at": synced_to_preset_at,
                "active_version_number": version_number,
                "latest_version_number": latest_version or version_number,
                "is_active_version": True,
                "is_latest_version": latest_version == version_number,
                "updated_at": updated_at,
            }
        )

    async def get_workflow_version_detail(
        self,
        workflow_id: str,
        version: int,
    ) -> StrategyStudioWorkflowDetailResponse:
        current_detail = self.get_workflow(workflow_id)
        if self._workflow_store is None:
            if version != 1:
                raise KeyError(workflow_id)
            return current_detail.model_copy(
                update={"version_number": 1, "synced_to_preset": False, "synced_to_preset_at": None, "is_latest_version": True}
            )
        workflow, updated_at, synced_to_preset, synced_to_preset_at = await self._workflow_store.get_workflow_version(workflow_id, version)
        current_version, _, _, _ = await self._workflow_store.get_current_version_state(workflow_id)
        latest_version = await self._workflow_store.get_latest_workflow_version_number(workflow_id)
        return current_detail.model_copy(
            update={
                "workflow": workflow,
                "version_number": version,
                "synced_to_preset": synced_to_preset,
                "synced_to_preset_at": synced_to_preset_at,
                "active_version_number": current_version,
                "latest_version_number": latest_version or current_version,
                "is_active_version": current_version == version,
                "is_latest_version": latest_version == version,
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
        workflow, updated_at, synced_to_preset, synced_to_preset_at = await self._workflow_store.activate_workflow_version(workflow_id, version)
        current_detail = self.get_workflow(workflow_id)
        latest_version = await self._workflow_store.get_latest_workflow_version_number(workflow_id)
        self._emit_audit_event(
            "strategy_studio.workflow_version.activated",
            strategy_id=workflow_id,
            params={"workflow_id": workflow_id, "version": version},
        )
        return current_detail.model_copy(
            update={
                "workflow": workflow,
                "version_number": version,
                "synced_to_preset": synced_to_preset,
                "synced_to_preset_at": synced_to_preset_at,
                "active_version_number": version,
                "latest_version_number": latest_version or version,
                "is_active_version": True,
                "is_latest_version": latest_version == version,
                "updated_at": updated_at,
            }
        )

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int = 1,
        page_size: int = 10,
        exclude_synced: bool = True,
    ) -> StrategyStudioWorkflowVersionListResponse:
        self._find_workflow(workflow_id)
        if self._workflow_store is None:
            return StrategyStudioWorkflowVersionListResponse(workflowId=workflow_id, page=page, pageSize=page_size, total=0, items=[])
        items, total = await self._workflow_store.list_workflow_versions(
            workflow_id,
            page=page,
            page_size=page_size,
            exclude_synced=exclude_synced,
        )
        current_version, _, _, _ = await self._workflow_store.get_current_version_state(workflow_id)
        latest_version = await self._workflow_store.get_latest_workflow_version_number(workflow_id)
        normalized_items = [
            StrategyStudioWorkflowVersionSummary.model_validate(
                {
                    **item,
                    "workflowId": workflow_id,
                    "isActiveVersion": current_version == item.get("version"),
                    "isLatestVersion": latest_version == item.get("version"),
                }
            )
            for item in items
        ]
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
    def _normalize_preset_identity(
        preset: StrategyStudioPreset,
        *,
        existing: StrategyStudioPreset | None = None,
        force_new_version: bool = False,
    ) -> StrategyStudioPreset:
        normalized = preset.model_copy(deep=True)
        existing_base_name = _strip_preset_version_suffix(existing.base_name if existing is not None else None)
        requested_base_name = _strip_preset_version_suffix(normalized.base_name or normalized.name or normalized.preset_id)
        base_name = requested_base_name or existing_base_name or normalized.preset_id or "Preset"
        if existing is None:
            revision_number = max(1, int(normalized.revision_number or 1))
        elif force_new_version:
            revision_number = max(1, int(existing.revision_number) + 1)
        else:
            revision_number = max(1, int(normalized.revision_number or existing.revision_number))
        normalized.base_name = base_name
        normalized.revision_number = revision_number
        normalized.version = _preset_version_label(revision_number)
        normalized.name = _preset_display_name(base_name, revision_number)
        normalized.workflow.origin.preset_id = normalized.preset_id
        normalized.workflow.origin.preset_version = normalized.version
        normalized.workflow.origin.preset_name = normalized.name
        normalized.workflow.metadata = {
            **(normalized.workflow.metadata or {}),
            "presetId": normalized.preset_id,
            "presetVersion": normalized.version,
            "presetRevisionNumber": normalized.revision_number,
            "presetName": normalized.name,
            "presetBaseName": normalized.base_name,
        }
        return normalized

    def list_presets(self) -> StrategyStudioPresetListResponse:
        if self._preset_store is None:
            return StrategyStudioPresetListResponse(items=[])
        items = [
            StrategyStudioPresetSummary(
                presetId=preset.preset_id,
                version=preset.version,
                revisionNumber=preset.revision_number,
                baseName=preset.base_name,
                name=preset.name,
                category=preset.category,
                description=preset.description,
                source=preset.source,
                status=str((preset.lifecycle or {}).get("status") or "draft"),
                requiresReview=bool((preset.lifecycle or {}).get("requires_review", True)),
                tags=preset.tags,
                updatedAt=preset.updated_at,
                installCount=preset.install_count,
            )
            for preset in self._preset_store.list_presets()
        ]
        items.sort(key=lambda item: (item.category.lower(), item.name.lower(), item.version))
        return StrategyStudioPresetListResponse(items=items)

    def get_preset(self, preset_id: str) -> StrategyStudioPresetDetailResponse:
        if self._preset_store is None:
            raise KeyError(preset_id)
        preset = self._preset_store.get_preset(preset_id)
        return StrategyStudioPresetDetailResponse(
            preset=preset,
            presetYaml=self._serialize_preset_yaml(preset),
            isLatestVersion=True,
            updatedAt=self._preset_store.updated_at,
        )

    def get_preset_version(self, preset_id: str, revision_number: int) -> StrategyStudioPresetDetailResponse:
        if self._preset_store is None:
            raise KeyError(preset_id)
        preset = self._preset_store.get_preset_version(preset_id, revision_number)
        latest = self._preset_store.get_preset(preset_id)
        return StrategyStudioPresetDetailResponse(
            preset=preset,
            presetYaml=self._serialize_preset_yaml(preset),
            isLatestVersion=latest.revision_number == preset.revision_number,
            updatedAt=preset.updated_at,
        )

    def list_preset_versions(
        self,
        preset_id: str,
        *,
        page: int = 1,
        page_size: int = 10,
    ) -> StrategyStudioPresetVersionListResponse:
        if self._preset_store is None:
            raise KeyError(preset_id)
        latest = self._preset_store.get_preset(preset_id)
        items = self._preset_store.list_preset_versions(preset_id)
        total = len(items)
        start = max(page - 1, 0) * page_size
        window = items[start : start + page_size]
        return StrategyStudioPresetVersionListResponse(
            presetId=preset_id,
            page=page,
            pageSize=page_size,
            total=total,
            items=[
                StrategyStudioPresetVersionSummary(
                    presetId=item.preset_id,
                    version=item.version,
                    revisionNumber=item.revision_number,
                    name=item.name,
                    baseName=item.base_name,
                    isLatestVersion=item.revision_number == latest.revision_number,
                    updatedAt=item.updated_at,
                )
                for item in window
            ],
        )

    def validate_preset(self, request: StrategyStudioPresetValidateRequest) -> StrategyStudioPresetValidateResponse:
        try:
            preset = self._normalize_preset_identity(self._parse_preset_request(request))
        except Exception as exc:
            return StrategyStudioPresetValidateResponse(
                ok=False,
                issues=[StrategyStudioWorkflowValidationIssue(severity="error", message=str(exc), path="preset")],
            )
        preset.workflow, migration_paths, migration_warnings, requires_review = self._migrate_workflow_runtime_specs(preset.workflow)
        if requires_review:
            preset.lifecycle = {**(preset.lifecycle or {}), "requires_review": True}
        issues = self.validate_workflow(
            StrategyStudioWorkflowValidateRequest(workflow=preset.workflow)
        ).issues
        issues.extend(
            StrategyStudioWorkflowValidationIssue(
                severity="warning",
                path=path,
                message="Preset runtime spec was normalized to SPEC V2.",
            )
            for path in migration_paths
        )
        issues.extend(
            StrategyStudioWorkflowValidationIssue(
                severity="warning",
                path="workflow.runtimeSpecs",
                message=message,
            )
            for message in migration_warnings
        )
        return StrategyStudioPresetValidateResponse(
            ok=not any(item.severity == "error" for item in issues),
            presetId=preset.preset_id,
            issues=issues,
            normalizedPreset=preset,
        )

    async def import_preset(self, request: StrategyStudioPresetImportRequest) -> StrategyStudioPresetImportResponse:
        if self._preset_store is None:
            raise RuntimeError("preset store unavailable")
        validation = self.validate_preset(request)
        if not validation.ok or validation.normalized_preset is None:
            raise ValueError("preset validation failed")
        preset = validation.normalized_preset
        created = True
        existing: StrategyStudioPreset | None = None
        if request.conflict_policy == "reject":
            try:
                self._preset_store.get_preset(preset.preset_id)
            except KeyError:
                pass
            else:
                raise ValueError(f"preset already exists: {preset.preset_id}")
        else:
            try:
                existing = self._preset_store.get_preset(preset.preset_id)
            except KeyError:
                created = True
            else:
                created = False
        force_new_version = request.conflict_policy == "version"
        preset = self._normalize_preset_identity(preset, existing=existing, force_new_version=force_new_version)
        updated_at = await self._preset_store.save_preset(preset, force_new_version=force_new_version)
        return StrategyStudioPresetImportResponse(
            preset=preset,
            created=created,
            updatedAt=updated_at,
        )

    async def delete_preset(self, preset_id: str) -> bool:
        if self._preset_store is None:
            return False
        return await self._preset_store.delete_preset(preset_id)

    async def update_preset(
        self,
        preset_id: str,
        request: StrategyStudioPresetImportRequest,
    ) -> StrategyStudioPresetImportResponse:
        if self._preset_store is None:
            raise RuntimeError("preset store unavailable")
        validation = self.validate_preset(request)
        if not validation.ok or validation.normalized_preset is None:
            raise ValueError("preset validation failed")
        preset = validation.normalized_preset
        if preset.preset_id != preset_id:
            raise ValueError("preset id mismatch")
        try:
            existing = self._preset_store.get_preset(preset_id)
        except KeyError as exc:
            raise KeyError(preset_id) from exc
        if not preset.created_by:
            preset.created_by = existing.created_by
        next_preset = self._normalize_preset_identity(
            preset,
            existing=existing,
            force_new_version=_preset_version_payload(existing) != _preset_version_payload(preset),
        )
        updated_at = await self._preset_store.save_preset(
            next_preset,
            force_new_version=_preset_version_payload(existing) != _preset_version_payload(preset),
        )
        return StrategyStudioPresetImportResponse(
            preset=next_preset,
            created=False,
            updatedAt=updated_at,
        )

    async def install_preset(
        self,
        preset_id: str,
        request: StrategyStudioPresetInstallRequest,
    ) -> StrategyStudioWorkflowFromPresetResponse:
        return await self.create_workflow_from_preset(
            StrategyStudioWorkflowFromPresetRequest(
                presetId=preset_id,
                version=request.version,
                name=request.name,
                parameters=request.parameters,
                workspaceId=request.workspace_id,
            )
        )

    async def create_workflow_from_preset(
        self,
        request: StrategyStudioWorkflowFromPresetRequest,
    ) -> StrategyStudioWorkflowFromPresetResponse:
        if self._preset_store is None:
            raise KeyError(request.preset_id)
        preset = (
            self._preset_store.get_preset_version(request.preset_id, int(str(request.version or "0").lstrip("vV") or "0"))
            if request.version
            else self._preset_store.get_preset(request.preset_id)
        )
        resolved_parameters = _merge_preset_default_parameters(
            preset,
            request.parameters,
        )
        workflow_payload = _deep_apply_template_parameters(
            preset.workflow.model_dump(by_alias=True),
            resolved_parameters,
        )
        workflow = StrategyStudioWorkflowDefinition.model_validate(workflow_payload)
        workflow.workflow_id = f"wf-{uuid4().hex[:10]}"
        workflow.name = request.name.strip() if isinstance(request.name, str) and request.name.strip() else f"{preset.name} Workflow"
        workflow.origin.source_type = "preset"
        workflow.origin.preset_id = preset.preset_id
        workflow.origin.preset_version = preset.version
        workflow.origin.preset_name = preset.name
        workflow.metadata = {
            **(workflow.metadata or {}),
            "presetId": preset.preset_id,
            "presetVersion": preset.version,
            "presetRevisionNumber": preset.revision_number,
            "presetName": preset.name,
            "presetBaseName": preset.base_name,
        }
        self._sync_execution_profile_from_preset_parameters(workflow, resolved_parameters)
        workspace_id = request.workspace_id or self._workspace_store.selected_workspace_id
        if workspace_id is None:
            created = await self.create_workflow(
                name=workflow.name,
                description=workflow.description,
                category=workflow.category,
            )
            source_workspace_id = created.source_workspace_id
        else:
            source_workspace_id = workspace_id
        saved = await self.save_workflow(workflow, source_workspace_id=source_workspace_id)
        await self._preset_store.increment_install_count(request.preset_id)
        return StrategyStudioWorkflowFromPresetResponse(
            presetId=request.preset_id,
            workflow=saved.workflow,
            sourceWorkspaceId=saved.source_workspace_id,
            updatedAt=saved.updated_at,
        )

    async def sync_workflow_to_preset(
        self,
        workflow_id: str,
        request: StrategyStudioWorkflowSyncPresetRequest,
    ) -> StrategyStudioWorkflowSyncPresetResponse:
        if self._preset_store is None:
            raise RuntimeError("preset store unavailable")
        workflow_detail = self.get_workflow(workflow_id)
        workflow = workflow_detail.workflow
        preset_id = request.preset_id or workflow.origin.preset_id
        if not preset_id:
            raise ValueError("workflow is not linked to a preset")
        try:
            preset = self._preset_store.get_preset(preset_id)
        except KeyError as exc:
            raise KeyError(preset_id) from exc
        updated_preset = preset.model_copy(deep=True)
        updated_workflow = updated_preset.workflow.model_copy(deep=True)

        updated_workflow.nodes = [item.model_copy(deep=True) for item in workflow.nodes]
        updated_workflow.edges = [item.model_copy(deep=True) for item in workflow.edges]
        updated_workflow.output_node_id = workflow.output_node_id
        updated_workflow.settings = dict(workflow.settings)

        synced_sections = ["nodes", "edges", "outputNodeId", "settings"]
        skipped_sections = ["metadata", "workflowConfig", "universeSpec", "name", "description", "tags", "category"]

        if request.sync_layout:
            updated_workflow.layout = dict(workflow.layout)
            updated_workflow.ui_layout = dict(workflow.ui_layout)
            synced_sections.extend(["layout", "uiLayout"])
        else:
            skipped_sections.extend(["layout", "uiLayout"])

        if request.sync_data_subscriptions:
            updated_workflow.data_subscription_spec = workflow.data_subscription_spec.model_copy(deep=True)
            updated_workflow.execution_profile.subscription_targets = [
                item.model_copy(deep=True) for item in workflow.execution_profile.subscription_targets
            ]
            synced_sections.append("dataSubscriptionSpec")
        else:
            skipped_sections.append("dataSubscriptionSpec")

        if request.sync_runtime_specs:
            updated_workflow.runtime_specs = workflow.runtime_specs.model_copy(deep=True)
            synced_sections.append("runtimeSpecs")
        else:
            skipped_sections.append("runtimeSpecs")

        if request.sync_simulation_spec:
            updated_workflow.simulation_spec = dict(workflow.simulation_spec)
            synced_sections.append("simulationSpec")
        else:
            skipped_sections.append("simulationSpec")

        updated_workflow.origin.preset_id = preset_id
        updated_preset = self._normalize_preset_identity(updated_preset, existing=preset, force_new_version=True)
        updated_workflow.origin.preset_version = updated_preset.version
        updated_workflow.origin.preset_name = updated_preset.name
        updated_workflow.metadata = {
            **(updated_workflow.metadata or {}),
            "presetId": updated_preset.preset_id,
            "presetVersion": updated_preset.version,
            "presetRevisionNumber": updated_preset.revision_number,
            "presetName": updated_preset.name,
            "presetBaseName": updated_preset.base_name,
            "sourceWorkflowId": workflow.workflow_id,
            "sourceWorkflowVersion": workflow_detail.version_number,
        }
        updated_preset.workflow = self._normalize_workflow_definition(updated_workflow)
        updated_preset.updated_at = datetime.now(UTC).isoformat()
        updated_at = await self._preset_store.save_preset(updated_preset, force_new_version=True)
        if self._workflow_store is not None:
            current_version, _, _, _ = await self._workflow_store.get_current_version_state(workflow_id)
            if current_version is not None:
                await self._workflow_store.mark_workflow_version_synced(workflow_id, current_version)
        self._emit_audit_event(
            "strategy_studio.workflow.synced_to_preset",
            strategy_id=workflow_id,
            params={"workflow_id": workflow_id, "preset_id": preset_id, "synced_sections": synced_sections},
        )
        return StrategyStudioWorkflowSyncPresetResponse(
            workflowId=workflow_id,
            presetId=preset_id,
            syncedSections=synced_sections,
            skippedSections=skipped_sections,
            preset=updated_preset,
            updatedAt=updated_at,
        )

    def _parse_preset_request(self, request: StrategyStudioPresetValidateRequest) -> StrategyStudioPreset:
        if request.content_type == "json":
            if not isinstance(request.content, Mapping):
                raise ValueError("preset json payload must be an object")
            return _preset_from_payload(request.content)
        if not isinstance(request.content, str):
            raise ValueError("preset yaml payload must be text")
        try:
            payload = yaml.safe_load(request.content) or {}
        except Exception as exc:
            raise ValueError(f"invalid preset yaml: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise ValueError("preset yaml must decode to an object")
        return _preset_from_payload(payload)

    @staticmethod
    def _serialize_preset_yaml(preset: StrategyStudioPreset) -> str:
        payload = {"preset": preset.model_dump(by_alias=True, exclude_none=True)}
        return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)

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
                    rules["position"][0]["params"]["maxOpenPositions"] = risk_spec.get("maxOpenPositions")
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
                next_ee = build_legacy_asset_exit_engine_spec(
                    ee_spec_id=f"ee.{strategy_id}.legacy_asset_compatibility",
                )
                warnings.append("Wrapped missing or unsupported EE spec with explicit legacy asset EE fallback.")
            migrated.runtime_specs.ee_spec = next_ee.model_dump(by_alias=True, exclude_none=True, mode="json")
            changed_paths.append("runtimeSpecs.eeSpec")

        if not migrated.runtime_specs.order_spec:
            migrated.runtime_specs.order_spec = build_default_order_spec()
            changed_paths.append("runtimeSpecs.orderSpec")
            warnings.append("Generated draft-safe orderSpec with live orders disabled.")

        if not migrated.simulation_spec:
            migrated.simulation_spec = {"schemaVersion": "simulation.v0", "enabled": False}
            changed_paths.append("simulationSpec")

        migrated.metadata = {
            **(migrated.metadata or {}),
            "strategy_studio_spec_migration": "risk_ee_v2",
            "riskEeMigrationRequiresReview": requires_review,
        }
        return self._normalize_workflow_definition(migrated), changed_paths, warnings, requires_review

    @staticmethod
    def _sync_execution_profile_from_preset_parameters(
        workflow: StrategyStudioWorkflowDefinition,
        parameters: Mapping[str, Any],
    ) -> None:
        if isinstance(parameters.get("symbol"), str):
            workflow.execution_profile.symbol = str(parameters["symbol"]).strip() or None
        if isinstance(parameters.get("timeframe"), str):
            workflow.execution_profile.timeframe = str(parameters["timeframe"]).strip() or None
        if isinstance(parameters.get("duration"), str):
            workflow.execution_profile.duration = str(parameters["duration"]).strip() or None
        if workflow.execution_profile.symbol:
            workflow.universe_spec.symbols = [workflow.execution_profile.symbol]
        if workflow.execution_profile.timeframe:
            workflow.universe_spec.primary_timeframe = workflow.execution_profile.timeframe
        workflow.workflow_config.runtime_mode = workflow.execution_profile.mode
        workflow.workflow_config.timezone = workflow.execution_profile.timezone or workflow.workflow_config.timezone
        if workflow.execution_profile.symbol and workflow.execution_profile.timeframe:
            subscription_target = StrategyStudioSubscriptionTarget(
                subscriptionId=build_subscription_item_id(
                    "bars",
                    workflow.execution_profile.symbol,
                    workflow.execution_profile.timeframe,
                ),
                symbol=workflow.execution_profile.symbol,
                stream="bars",
                timeframe=workflow.execution_profile.timeframe,
                historyLookback=workflow.execution_profile.duration,
                realtimeRequired=True,
                metadata={"source": "execution_profile"},
            )
            workflow.execution_profile.subscription_targets = [subscription_target]
            workflow.data_subscription_spec.subscriptions = [
                StrategyStudioSubscriptionTarget(
                    subscriptionId=build_subscription_item_id(
                        "bars",
                        workflow.execution_profile.symbol,
                        workflow.execution_profile.timeframe,
                    ),
                    symbol=workflow.execution_profile.symbol,
                    stream="bars",
                    timeframe=workflow.execution_profile.timeframe,
                    historyLookback=workflow.execution_profile.duration,
                    realtimeRequired=True,
                    metadata={"source": "execution_profile"},
                )
            ]

    def get_workspace(self, workspace_id: str | None = None) -> StrategyStudioWorkspaceResponse:
        workspace = self._hydrate_workspace_strategy_spec(self._workspace_store.get_workspace(workspace_id))
        return StrategyStudioWorkspaceResponse(
            workspace=workspace,
            updated_at=self._workspace_store.updated_at,
        )

    async def create_workflow(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        category: str | None = None,
        clone_from_workflow_id: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
        workspace = self._workspace_store.get_workspace()
        template_workflow: StrategyStudioWorkflowDefinition | None = None
        if self._workflow_store is not None:
            selected_id = _coerce_non_empty_str(workspace.selected_workflow_id)
            if selected_id:
                try:
                    candidate, source_workspace_id = self._workflow_store.get_workflow(selected_id)
                    if source_workspace_id == workspace.workspace_id:
                        template_workflow = candidate
                except KeyError:
                    template_workflow = None
            if template_workflow is None:
                for candidate, source_workspace_id in self._workflow_store.list_items():
                    if source_workspace_id == workspace.workspace_id:
                        template_workflow = candidate
                        break
        base_workflow = (
            template_workflow.model_copy(deep=True)
            if template_workflow is not None
            else workspace.workflow_definitions[0].model_copy(deep=True)
            if workspace.workflow_definitions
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
            base_workflow.layout = {}
            base_workflow.settings = {}
            base_workflow.ui_layout = {}
            base_workflow.origin.source_type = "manual"
            base_workflow.origin.preset_id = None
            base_workflow.origin.preset_version = None
            base_workflow.origin.preset_name = None
        if isinstance(name, str) and name.strip():
            base_workflow.name = name.strip()
        if description is not None:
            base_workflow.description = description.strip() or None
        if isinstance(category, str) and category.strip():
            base_workflow.category = category.strip()
        workspace.selected_workflow_id = base_workflow.workflow_id
        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(base_workflow, source_workspace_id=workspace.workspace_id)
        workspace.workflow_definitions = []
        await self._workspace_store.save_workspace(self._hydrate_workspace_strategy_spec(workspace))
        self._emit_audit_event(
            "strategy_studio.workflow.created",
            strategy_id=base_workflow.workflow_id,
            params={"workflow_id": base_workflow.workflow_id, "source_workspace_id": workspace.workspace_id},
        )
        return await self.get_workflow_detail(base_workflow.workflow_id)

    async def create_workspace(
        self,
        *,
        name: str | None = None,
        strategy_name: str | None = None,
    ) -> StrategyStudioWorkspaceResponse:
        created = await self._workspace_store.create_workspace(name=name, strategy_name=strategy_name)
        workspace = created.workspace
        if self._workflow_store is not None:
            for workflow in workspace.workflow_definitions:
                await self._workflow_store.save_workflow(
                    workflow,
                    source_workspace_id=workspace.workspace_id,
                    record_version=False,
                )
        workspace.workflow_definitions = []
        hydrated_workspace = self._hydrate_workspace_strategy_spec(workspace)
        if hydrated_workspace.model_dump(by_alias=True) != created.workspace.model_dump(by_alias=True):
            created = await self._workspace_store.save_workspace(hydrated_workspace)
        self._emit_audit_event(
            "strategy_studio.workspace.created",
            strategy_id=created.workspace.workspace_id,
            params={"workspace_id": created.workspace.workspace_id, "strategy_name": created.workspace.strategy_name},
        )
        return created

    async def select_workspace(self, workspace_id: str) -> StrategyStudioWorkspaceResponse:
        selected = await self._workspace_store.select_workspace(workspace_id)
        self._emit_audit_event(
            "strategy_studio.workspace.selected",
            strategy_id=workspace_id,
            params={"workspace_id": workspace_id},
        )
        return selected

    async def save_workspace(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkspaceResponse:
        if self._workflow_store is not None:
            for workflow in workspace.workflow_definitions:
                await self._workflow_store.save_workflow(
                    workflow,
                    source_workspace_id=workspace.workspace_id,
                    record_version=False,
                )
        workspace.workflow_definitions = []
        hydrated_workspace = self._hydrate_workspace_strategy_spec(workspace)
        saved = await self._workspace_store.save_workspace(hydrated_workspace)
        self._emit_audit_event(
            "strategy_studio.workspace.saved",
            strategy_id=hydrated_workspace.workspace_id,
            params={
                "workspace_id": hydrated_workspace.workspace_id,
                "strategy_name": hydrated_workspace.strategy_name,
                "watchlist_size": len(hydrated_workspace.watchlist_symbols),
                "strategy_spec_hash": hydrated_workspace.strategy_spec_hash,
            },
        )
        return saved

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        source_workspace_id: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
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
        if source_workspace_id:
            workspace = self._workspace_store.get_workspace(source_workspace_id)
        else:
            workspace, _ = self._find_workflow(workflow.workflow_id)
        record_version = existing_workflow is None or _workflow_version_payload(existing_workflow) != _workflow_version_payload(workflow)
        if self._workflow_store is not None:
            await self._workflow_store.save_workflow(
                workflow,
                source_workspace_id=workspace.workspace_id,
                record_version=record_version,
            )
        workspace.selected_workflow_id = workflow.workflow_id
        workspace.workflow_definitions = []
        await self._workspace_store.save_workspace(self._hydrate_workspace_strategy_spec(workspace))
        self._emit_audit_event(
            "strategy_studio.workflow.saved",
            strategy_id=workflow.workflow_id,
            params={"workflow_id": workflow.workflow_id, "source_workspace_id": workspace.workspace_id},
        )
        return await self.get_workflow_detail(workflow.workflow_id)

    async def update_workflow_metadata(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        source_workspace_id: str | None = None,
    ) -> StrategyStudioWorkflowDetailResponse:
        workspace, existing = self._find_workflow(workflow.workflow_id)
        if source_workspace_id:
            workspace = self._workspace_store.get_workspace(source_workspace_id)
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
                source_workspace_id=workspace.workspace_id,
                record_version=False,
            )

        workspace.selected_workflow_id = updated.workflow_id
        workspace.workflow_definitions = []
        await self._workspace_store.save_workspace(self._hydrate_workspace_strategy_spec(workspace))
        self._emit_audit_event(
            "strategy_studio.workflow.metadata_saved",
            strategy_id=updated.workflow_id,
            params={"workflow_id": updated.workflow_id, "source_workspace_id": workspace.workspace_id},
        )
        return await self.get_workflow_detail(updated.workflow_id)

    async def delete_workspace(self, workspace_id: str) -> bool:
        deleted = await self._workspace_store.delete_workspace(workspace_id)
        if deleted:
            self._emit_audit_event(
                "strategy_studio.workspace.deleted",
                strategy_id=workspace_id,
                params={"workspace_id": workspace_id},
            )
        return deleted

    async def delete_workflow(self, workflow_id: str) -> bool:
        source_workspace_id: str | None = None
        if self._workflow_store is not None:
            try:
                _, source_workspace_id = self._workflow_store.get_workflow(workflow_id)
            except KeyError:
                source_workspace_id = None
        workspaces = [
            workspace
            for workspace in self._workspace_store.list_workspace_models()
            if workspace.workspace_id == source_workspace_id or workspace.selected_workflow_id == workflow_id
        ]
        if self._binding_store is not None:
            await self._binding_store.delete_binding(workflow_id)
        if self._run_store is not None:
            await self._run_store.delete_workflow_runs(workflow_id)
        deleted = False
        for workspace in workspaces:
            workspace.workflow_definitions = [
                item for item in workspace.workflow_definitions if item.workflow_id != workflow_id
            ]
            if workspace.selected_workflow_id == workflow_id:
                workspace.selected_workflow_id = None
            await self._workspace_store.save_workspace(self._hydrate_workspace_strategy_spec(workspace))
        if self._workflow_store is not None:
            removed = await self._workflow_store.delete_workflow(workflow_id)
            deleted = deleted or removed
        if deleted:
            self._emit_audit_event(
                "strategy_studio.workflow.deleted",
                strategy_id=workflow_id,
                params={"workflow_id": workflow_id, "source_workspace_id": source_workspace_id},
            )
        return deleted

    async def update_binding(
        self,
        workspace_id: str,
        binding: StrategyStudioBinding,
    ) -> StrategyStudioWorkspaceResponse:
        workspace = self._workspace_store.get_workspace(workspace_id)
        workflow = self._resolve_workflow_definition(workspace=workspace, workflow_id=None, inline_workflow=None)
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
        workspace.binding = binding
        saved = await self._workspace_store.save_workspace(
            self._hydrate_workspace_strategy_spec(workspace)
        )
        self._emit_audit_event(
            "strategy_studio.binding.updated",
            strategy_id=workspace.workspace_id,
            params={
                "workspace_id": workspace.workspace_id,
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
        workspace, workflow = self._find_workflow(workflow_id)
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
        else:
            workspace.binding = binding
            await self._workspace_store.save_workspace(
                self._hydrate_workspace_strategy_spec(workspace)
            )
        self._emit_audit_event(
            "strategy_studio.binding.updated",
            strategy_id=workflow.workflow_id,
            params={
                "workflow_id": workflow.workflow_id,
                "workspace_id": workspace.workspace_id,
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
        return StrategyStudioNodeRegistryResponse(items=self._workflow_engine.list_node_definitions())

    def _resolve_selected_workflow(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkflowDefinition:
        selected_id = _coerce_non_empty_str(workspace.selected_workflow_id)
        if self._workflow_store is not None:
            if selected_id:
                try:
                    workflow, source_workspace_id = self._workflow_store.get_workflow(selected_id)
                    if source_workspace_id == workspace.workspace_id:
                        return workflow
                except KeyError:
                    pass
            for workflow, source_workspace_id in self._workflow_store.list_items():
                if source_workspace_id == workspace.workspace_id:
                    return workflow
        for workflow in workspace.workflow_definitions:
            if selected_id and workflow.workflow_id == selected_id:
                return workflow
        if workspace.workflow_definitions:
            return workspace.workflow_definitions[0]
        return StrategyStudioWorkflowDefinition(
            workflowId=f"wf-{workspace.workspace_id}",
            name=workspace.strategy_name or workspace.name or workspace.workspace_id,
        )

    @staticmethod
    def _migrate_workspace_runtime_binding(
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkspace:
        migrated = workspace.model_copy(deep=True)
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
        workspace: StrategyStudioWorkspace,
        spec: StrategySpecDocument | None,
    ) -> bool:
        if spec is None:
            return True
        workflow = self._resolve_selected_workflow(workspace)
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
        return False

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
    def _normalize_workflow_definition(
        workflow: StrategyStudioWorkflowDefinition,
    ) -> StrategyStudioWorkflowDefinition:
        normalized = StrategyStudioWorkflowDefinition.model_validate(
            workflow.model_dump(by_alias=True, mode="json")
        )
        for edge in normalized.edges:
            edge.from_path = normalize_workflow_edge_from_path(edge.from_path)
        return normalized

    def _build_strategy_spec(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategySpecDocument:
        workflow = self._normalize_workflow_definition(self._resolve_selected_workflow(workspace))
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
                name=(
                    workflow.name
                    if not workflow.origin.preset_version or workflow.origin.preset_version in workflow.name
                    else f"{workflow.name} [{workflow.origin.preset_version}]"
                ),
                sourceWorkspaceId=workspace.workspace_id,
                owner="strategy_studio",
                tags=[
                    *workflow.tags,
                    *(
                        [f"preset:{workflow.origin.preset_id}", f"preset-version:{workflow.origin.preset_version}"]
                        if workflow.origin.preset_id and workflow.origin.preset_version
                        else []
                    ),
                ],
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

    def _hydrate_workspace_strategy_spec(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkspace:
        hydrated = self._migrate_workspace_runtime_binding(workspace)
        hydrated.workflow_definitions = [
            self._normalize_workflow_definition(item)
            for item in hydrated.workflow_definitions
        ]
        if hydrated.selected_workflow_id is None and hydrated.workflow_definitions:
            hydrated.selected_workflow_id = hydrated.workflow_definitions[0].workflow_id
        selected_workflow = self._resolve_selected_workflow(hydrated)
        strategy_spec = hydrated.strategy_spec
        if self._strategy_spec_needs_refresh(hydrated, strategy_spec):
            strategy_spec = self._build_strategy_spec(hydrated)
        strategy_spec.spec_hash = compute_strategy_spec_hash(strategy_spec)
        hydrated.strategy_spec = strategy_spec
        hydrated.strategy_spec_hash = strategy_spec.spec_hash
        hydrated.strategy_spec_updated_at = datetime.now(UTC).isoformat()
        return hydrated

    def _prepare_workspace_for_strategy_spec(
        self,
        *,
        workspace: StrategyStudioWorkspace | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioWorkspace:
        hydrated = self._hydrate_workspace_strategy_spec(
            self._normalize_workspace_request(workspace)
            if workspace is not None
            else self._workspace_store.get_workspace()
        )
        if workflow_id:
            try:
                self._find_workflow(workflow_id)
                matched = True
            except KeyError:
                matched = False
            if matched and hydrated.selected_workflow_id != workflow_id:
                hydrated.selected_workflow_id = workflow_id
                hydrated = self._hydrate_workspace_strategy_spec(hydrated)
        return hydrated

    def list_runtime_profiles(self) -> StrategyStudioRuntimeProfileListResponse:
        items = sorted(self._runtime_profiles.values(), key=lambda item: item.profile_key)
        return StrategyStudioRuntimeProfileListResponse(items=[item.model_copy(deep=True) for item in items])

    def _resolve_runtime_profile(self, runtime_profile_key: str | None) -> StrategySpecRuntimeProfile:
        key = _coerce_non_empty_str(runtime_profile_key) or "algo-trader-local-default"
        profile = self._runtime_profiles.get(key)
        if profile is None:
            raise KeyError(key)
        return profile.model_copy(deep=True)

    @staticmethod
    def _workflow_order_modes(workflow: StrategyStudioWorkflowDefinition) -> list[str]:
        signal_settings = workflow.settings.get("signal") if isinstance(workflow.settings, Mapping) else None
        if isinstance(signal_settings, Mapping):
            raw = signal_settings.get("orderMode") or signal_settings.get("order_mode")
            if isinstance(raw, str) and raw.strip():
                return [raw.strip()]
            raw_modes = signal_settings.get("orderModes") or signal_settings.get("order_modes")
            if isinstance(raw_modes, Sequence) and not isinstance(raw_modes, (str, bytes)):
                modes = [str(item).strip() for item in raw_modes if str(item).strip()]
                if modes:
                    return modes
        return []

    def _build_runtime_compatibility_report(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        spec: StrategySpecDocument,
        runtime_profile: StrategySpecRuntimeProfile,
    ) -> StrategySpecCompatibilityReport:
        issues: list[str] = []
        warnings: list[str] = []

        supported_node_types = set(runtime_profile.supported_node_types)
        if supported_node_types:
            workflow_node_types = sorted({node.type for node in workflow.nodes if node.enabled})
            unsupported_node_types = [node_type for node_type in workflow_node_types if node_type not in supported_node_types]
            if unsupported_node_types:
                issues.append(f"Unsupported node types: {', '.join(unsupported_node_types)}")

        supported_streams = {str(item).strip().lower() for item in runtime_profile.supported_market_streams if str(item).strip()}
        if supported_streams:
            workflow_streams = sorted(
                {
                    str(subscription.stream).strip().lower()
                    for subscription in (spec.data_subscription_spec.subscriptions or [])
                    if str(subscription.stream).strip()
                }
            )
            unsupported_streams = [stream for stream in workflow_streams if stream not in supported_streams]
            if unsupported_streams:
                issues.append(f"Unsupported market streams: {', '.join(unsupported_streams)}")

        supported_risk_spec_types = {str(item).strip().lower() for item in runtime_profile.supported_risk_spec_types if str(item).strip()}
        if supported_risk_spec_types:
            required_risk_spec_types: list[str] = []
            risk_spec = spec.risk_management_spec
            if risk_spec.strategy_rules:
                required_risk_spec_types.append("strategy_rules")
            if risk_spec.asset_rules:
                required_risk_spec_types.append("asset_rules")
            if risk_spec.global_rules:
                required_risk_spec_types.append("global_rules")
            unsupported_risk_types = [item for item in required_risk_spec_types if item not in supported_risk_spec_types]
            if unsupported_risk_types:
                issues.append(f"Unsupported risk spec types: {', '.join(unsupported_risk_types)}")

        supported_order_modes = {str(item).strip().lower() for item in runtime_profile.supported_order_modes if str(item).strip()}
        if supported_order_modes:
            workflow_order_modes = [item.lower() for item in self._workflow_order_modes(workflow)]
            unsupported_order_modes = [item for item in workflow_order_modes if item not in supported_order_modes]
            if unsupported_order_modes:
                issues.append(f"Unsupported order modes: {', '.join(unsupported_order_modes)}")

        if workflow.execution_profile.mode in {"research", "backtest", "replay"}:
            warnings.append(
                f"Workflow execution mode is '{workflow.execution_profile.mode}', which may differ from runtime deployment semantics."
            )

        return StrategySpecCompatibilityReport(
            runtimeFamily=runtime_profile.runtime_family,
            runtimeVersion=runtime_profile.runtime_version,
            compatible=not issues,
            issues=issues,
            warnings=warnings,
        )

    def check_runtime_compatibility(
        self,
        request: StrategyStudioCompatibilityCheckRequest,
    ) -> StrategyStudioCompatibilityCheckResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=request.workspace if request.workspace is not None else self._workspace_store.get_workspace(),
            workflow_id=request.workflow_id,
        )
        workflow = self._resolve_selected_workflow(workspace)
        spec = workspace.strategy_spec
        if spec is None:
            raise ValueError("strategy spec unavailable")
        runtime_profile = self._resolve_runtime_profile(request.runtime_profile_key)
        report = self._build_runtime_compatibility_report(
            workflow=workflow,
            spec=spec,
            runtime_profile=runtime_profile,
        )
        return StrategyStudioCompatibilityCheckResponse(
            workspaceId=workspace.workspace_id,
            workflowId=workflow.workflow_id,
            runtimeProfile=runtime_profile,
            compatible=report.compatible,
            issues=list(report.issues),
            warnings=list(report.warnings),
            reports=[report],
        )

    @staticmethod
    def _latest_spec_deployment(
        workspace: StrategyStudioWorkspace,
        *,
        workflow_id: str | None = None,
    ) -> StrategyStudioSpecDeploymentRecord | None:
        deployments = workspace.spec_deployments
        if workflow_id is not None:
            deployments = [item for item in deployments if item.workflow_id == workflow_id]
        if not deployments:
            return None
        return max(deployments, key=lambda item: item.deploy_version)

    def _find_release_deployments(
        self,
        package_key: str,
    ) -> tuple[StrategyStudioWorkspace, StrategyStudioWorkflowDefinition, list[StrategyStudioSpecDeploymentRecord]]:
        for workspace in self._workspace_store.list_workspace_models():
            for workflow in workspace.workflow_definitions:
                expected_package_key = _release_package_key(workspace.workspace_id, workflow.workflow_id)
                if expected_package_key != package_key:
                    continue
                deployments = sorted(
                    [
                        item
                        for item in workspace.spec_deployments
                        if item.workflow_id == workflow.workflow_id and item.package_key == package_key and item.bundle_payload is not None
                    ],
                    key=lambda item: (item.deploy_version, item.deployed_at),
                    reverse=True,
                )
                if not deployments:
                    raise KeyError(package_key)
                return workspace, workflow, deployments
        raise KeyError(package_key)

    @staticmethod
    def _build_release_version_summary(
        *,
        workspace: StrategyStudioWorkspace,
        workflow: StrategyStudioWorkflowDefinition,
        deployment: StrategyStudioSpecDeploymentRecord,
    ) -> StrategyStudioReleaseVersionSummary:
        return StrategyStudioReleaseVersionSummary(
            packageKey=deployment.package_key,
            packageName=workflow.name,
            workspaceId=workspace.workspace_id,
            workspaceName=workspace.name,
            workflowId=workflow.workflow_id,
            workflowName=workflow.name,
            versionLabel=deployment.version_label,
            specHash=deployment.spec_hash,
            schemaVersion=deployment.schema_version,
            publishedAt=deployment.deployed_at,
            releaseNotes=deployment.change_note,
        )

    def _build_release_bundle_payload(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        workflow: StrategyStudioWorkflowDefinition,
        spec: StrategySpecDocument,
        deployed_at: str,
        version_label: str,
        release_notes: str | None,
    ) -> StrategyPackageBundle:
        package_key = _release_package_key(workspace.workspace_id, workflow.workflow_id)
        runtime_profiles = [item.model_copy(deep=True) for item in self._runtime_profiles.values()]
        compatibility_reports = [
            self._build_runtime_compatibility_report(
                workflow=workflow,
                spec=spec,
                runtime_profile=profile,
            )
            for profile in runtime_profiles
        ]
        manifest_metadata = {
            "name": workflow.name,
            "description": workflow.description,
            "workspaceId": workspace.workspace_id,
            "workspaceName": workspace.name,
            "workflowId": workflow.workflow_id,
            "workflowName": workflow.name,
            "tags": workflow.tags,
            "category": workflow.category,
            "origin": workflow.origin.model_dump(by_alias=True, mode="json"),
        }
        release_metadata = StrategySpecReleaseMetadata(
            packageKey=package_key,
            versionLabel=version_label,
            specHash=spec.spec_hash,
            compilerVersion="strategy-studio-service",
            exportedAt=deployed_at,
            exportedBy="strategy-studio-service",
            releaseNotes=release_notes,
        )
        release_metadata.signature = sign_release_metadata(
            release_metadata,
            key_id=self._bundle_signature_key_id,
            secret=self._bundle_signature_secret,
        )
        return StrategyPackageBundle(
            manifest=StrategyPackageManifest(
                metadata=manifest_metadata,
                workflowConfig=workflow.workflow_config.model_dump(by_alias=True, mode="json"),
                universeSpec=workflow.universe_spec.model_dump(by_alias=True, mode="json"),
                dataSubscriptionSpec=workflow.data_subscription_spec.model_dump(by_alias=True, mode="json"),
                signalGraph=spec.stage_graph_spec.model_dump(by_alias=True, mode="json"),
                runtimeSpecs=workflow.runtime_specs.model_dump(by_alias=True, mode="json"),
                simulationSpec=dict(workflow.simulation_spec),
                metricsSpec=dict(workflow.metrics_spec),
                tradePlan=dict(workflow.trade_plan),
                runtimeBindings=(
                    dict(workflow.runtime_bindings)
                    if workflow.runtime_bindings
                    else spec.execution_wiring_spec.model_dump(by_alias=True, mode="json")
                ),
                uiLayout=(dict(workflow.ui_layout) if workflow.ui_layout else dict(workflow.layout)),
            ),
            normalizedSpec=spec,
            compiledSpec={
                "workspaceId": workspace.workspace_id,
                "workflowId": workflow.workflow_id,
                "specHash": spec.spec_hash,
                "packageKey": package_key,
                "runtimeProfiles": [item.model_dump(by_alias=True, mode="json") for item in runtime_profiles],
            },
            uiLayout=(dict(workflow.ui_layout) if workflow.ui_layout else dict(workflow.layout)),
            compileDiagnostics={"issues": []},
            simulationSummary={},
            releaseMetadata=release_metadata,
            compatibilityReports=compatibility_reports,
        )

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
        workspace: StrategyStudioWorkspace,
        workflow_id: str,
    ) -> StrategyStudioWorkflowRunState | None:
        runs = (
            self._run_store.list_runs(workflow_id)
            if self._run_store is not None
            else {
                run_id: run
                for run_id, run in workspace.workflow_runs.items()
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
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioSpecSummaryResponse:
        hydrated = self._prepare_workspace_for_strategy_spec(workspace=workspace)
        workflow = self._resolve_selected_workflow(hydrated)
        spec = hydrated.strategy_spec
        if spec is None:
            raise ValueError("strategy spec unavailable")
        return StrategyStudioSpecSummaryResponse(
            workspaceId=hydrated.workspace_id,
            workflowId=workflow.workflow_id,
            workflowName=workflow.name,
            schemaVersion=spec.metadata.schema_version,
            specHash=spec.spec_hash or compute_strategy_spec_hash(spec),
            generatedAt=spec.metadata.generated_at,
            mappings={
                "selectedWorkflowId": hydrated.selected_workflow_id,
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
        )

    def _build_runtime_summary(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioRuntimeSummaryResponse:
        hydrated = self._prepare_workspace_for_strategy_spec(workspace=workspace)
        workflow = self._resolve_selected_workflow(hydrated)
        spec = hydrated.strategy_spec
        if spec is None:
            raise ValueError("strategy spec unavailable")
        latest_run = self._select_latest_workflow_run(
            workspace=hydrated,
            workflow_id=workflow.workflow_id,
        )
        latest_deployment = self._latest_spec_deployment(hydrated, workflow_id=workflow.workflow_id)
        if latest_run is None:
            object_summaries = [
                StrategyStudioRuntimeObjectSummary(
                    nodeId=node.node_id,
                    nodeType=node.type,
                    objectType=_node_output_object_type(node.type),
                    status="configured",
                    preview={},
                )
                for node in workflow.nodes
            ]
            status_value = "idle"
            run_id = None
        else:
            object_summaries = []
            for node_run in latest_run.node_runs:
                object_type = _node_output_object_type(node_run.node_type)
                decision_trace_id, sim_run_id, exec_plan_id = self._extract_runtime_trace_ids(node_run.output)
                preview = self._summarize_runtime_value(node_run.output)
                object_summaries.append(
                    StrategyStudioRuntimeObjectSummary(
                        nodeId=node_run.node_id,
                        nodeType=node_run.node_type,
                        objectType=object_type,
                        status=node_run.status,
                        preview=preview,
                        decisionTraceId=decision_trace_id,
                        simRunId=sim_run_id,
                        execPlanId=exec_plan_id,
                        intentId=_coerce_non_empty_str(preview.get("intentId")),
                        exitId=_coerce_non_empty_str(preview.get("exitId")),
                        executionKind=_coerce_non_empty_str(preview.get("executionKind")),
                    )
                )
            status_value = latest_run.status
            run_id = latest_run.run_id
        return StrategyStudioRuntimeSummaryResponse(
            workspaceId=hydrated.workspace_id,
            workflowId=workflow.workflow_id,
            runId=run_id,
            status=status_value,
            dataStatus={
                "subscriptionCount": len(spec.data_subscription_spec.subscriptions),
                "realtimeRequiredCount": sum(
                    1
                    for item in spec.data_subscription_spec.subscriptions
                    if item.realtime_required
                ),
                "subscriptionIds": [
                    item.subscription_id
                    for item in spec.data_subscription_spec.subscriptions
                ],
                "latestRunAt": latest_run.finished_at if latest_run is not None else None,
            },
            latestDeployment=latest_deployment,
            objectSummaries=object_summaries,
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
        source: Literal["inline", "workspace", "derived"]
        if request.spec is not None:
            spec = request.spec.model_copy(deep=True)
            source = "inline"
        elif request.workspace is not None and request.workspace.strategy_spec is not None:
            spec = request.workspace.strategy_spec.model_copy(deep=True)
            source = "workspace"
        elif request.workspace is not None:
            spec = self._build_strategy_spec(request.workspace)
            source = "derived"
        else:
            workspace = self._hydrate_workspace_strategy_spec(self._workspace_store.get_workspace())
            spec = workspace.strategy_spec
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
            items = [{"ruleId": rule_id} for rule_id in sorted(get_risk_rule_registry())]
            return StrategyStudioSpecTemplateListResponse(kind="risk", items=items)
        items = [
            {
                "templateId": template.template_id,
                "rules": list(template.rules),
                "params": dict(template.params),
            }
            for template in get_ee_template_registry().values()
        ]
        items.sort(key=lambda item: str(item.get("templateId") or ""))
        return StrategyStudioSpecTemplateListResponse(kind="ee", items=items)

    def _spec_from_runtime_request(
        self,
        request: StrategyStudioRiskEEValidateRequest | StrategyStudioEffectiveRuntimePreviewRequest,
    ) -> StrategySpecDocument:
        if request.spec is not None:
            spec = request.spec.model_copy(deep=True)
            spec.spec_hash = compute_strategy_spec_hash(spec)
            return spec
        if request.workflow is not None:
            workspace = (
                request.workspace.model_copy(deep=True)
                if request.workspace is not None
                else self._workspace_store.get_workspace().model_copy(deep=True)
            )
            workspace.workflow_definitions = [request.workflow.model_copy(deep=True)]
            workspace.selected_workflow_id = request.workflow.workflow_id
            spec = self._build_strategy_spec(workspace)
            spec.spec_hash = compute_strategy_spec_hash(spec)
            return spec
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=request.workspace,
            workflow_id=request.workflow_id,
        )
        spec = workspace.strategy_spec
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

    async def migrate_workflow_spec_v2(
        self,
        workflow_id: str,
        request: StrategyStudioSpecMigrationRequest,
    ) -> StrategyStudioSpecMigrationResponse:
        workspace, workflow = self._find_workflow(workflow_id)
        before_spec = self._build_strategy_spec(
            workspace.model_copy(deep=True, update={"workflow_definitions": [workflow], "selected_workflow_id": workflow_id})
        )
        migrated, changed_paths, warnings, requires_review = self._migrate_workflow_runtime_specs(workflow)
        after_workspace = workspace.model_copy(deep=True, update={"workflow_definitions": [migrated], "selected_workflow_id": workflow_id})
        after_spec = self._build_strategy_spec(after_workspace)
        applied = False
        if request.apply and changed_paths:
            await self.save_workflow(migrated, source_workspace_id=workspace.workspace_id)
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

    async def migrate_preset_spec_v2(
        self,
        preset_id: str,
        request: StrategyStudioSpecMigrationRequest,
    ) -> StrategyStudioSpecMigrationResponse:
        if self._preset_store is None:
            raise KeyError(preset_id)
        preset = self._preset_store.get_preset(preset_id)
        before_workspace = self._workspace_store.get_workspace().model_copy(deep=True)
        before_workspace.workflow_definitions = [preset.workflow]
        before_workspace.selected_workflow_id = preset.workflow.workflow_id
        before_spec = self._build_strategy_spec(before_workspace)
        migrated_workflow, changed_paths, warnings, requires_review = self._migrate_workflow_runtime_specs(preset.workflow)
        migrated_preset = preset.model_copy(deep=True)
        migrated_preset.workflow = migrated_workflow
        migrated_preset.lifecycle = {
            **(migrated_preset.lifecycle or {}),
            "requires_review": True if requires_review else bool((migrated_preset.lifecycle or {}).get("requires_review", True)),
        }
        migrated_preset = self._normalize_preset_identity(
            migrated_preset,
            existing=preset,
            force_new_version=bool(changed_paths),
        )
        after_workspace = before_workspace.model_copy(deep=True)
        after_workspace.workflow_definitions = [migrated_workflow]
        after_spec = self._build_strategy_spec(after_workspace)
        applied = False
        if request.apply and changed_paths:
            await self._preset_store.save_preset(migrated_preset, force_new_version=True)
            applied = True
        return StrategyStudioSpecMigrationResponse(
            migrationId=f"risk-ee-v2-{uuid4().hex[:12]}",
            sourceVersion=str(preset.workflow.metadata.get("strategy_studio_spec_migration") or "legacy") if isinstance(preset.workflow.metadata, Mapping) else "legacy",
            targetVersion="risk_ee_v2",
            changedPaths=[f"workflow.{path}" for path in changed_paths],
            warnings=warnings,
            requiresReview=requires_review,
            beforeSpecHash=before_spec.spec_hash,
            afterSpecHash=after_spec.spec_hash,
            preset=migrated_preset,
            applied=applied,
        )

    def get_strategy_spec_document(
        self,
        *,
        workspace_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategySpecDocument:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=self._workspace_store.get_workspace(workspace_id),
            workflow_id=workflow_id,
        )
        if workspace.strategy_spec is None:
            raise ValueError("strategy spec unavailable")
        return workspace.strategy_spec

    def get_strategy_spec_summary(
        self,
        *,
        workspace_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioSpecSummaryResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=self._workspace_store.get_workspace(workspace_id),
            workflow_id=workflow_id,
        )
        return self._build_spec_summary(workspace)

    def get_runtime_summary(
        self,
        *,
        workspace_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioRuntimeSummaryResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=self._workspace_store.get_workspace(workspace_id),
            workflow_id=workflow_id,
        )
        return self._build_runtime_summary(workspace)

    def list_spec_deployments(
        self,
        *,
        workspace_id: str | None = None,
        workflow_id: str | None = None,
    ) -> StrategyStudioSpecDeploymentListResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=self._workspace_store.get_workspace(workspace_id)
        )
        items = sorted(
            (
                item
                for item in workspace.spec_deployments
                if workflow_id is None or item.workflow_id == workflow_id
            ),
            key=lambda item: (item.deploy_version, item.deployed_at),
            reverse=True,
        )
        return StrategyStudioSpecDeploymentListResponse(items=items)

    def list_release_packages(self) -> StrategyStudioReleasePackageListResponse:
        items: list[StrategyStudioReleasePackageSummary] = []
        for workspace in self._workspace_store.list_workspace_models():
            deployment_groups: dict[str, list[StrategyStudioSpecDeploymentRecord]] = {}
            for deployment in workspace.spec_deployments:
                if deployment.bundle_payload is None:
                    continue
                deployment_groups.setdefault(deployment.workflow_id, []).append(deployment)
            for workflow in workspace.workflow_definitions:
                deployments = deployment_groups.get(workflow.workflow_id, [])
                if not deployments:
                    continue
                latest = max(deployments, key=lambda item: item.deploy_version)
                items.append(
                    StrategyStudioReleasePackageSummary(
                        packageKey=latest.package_key,
                        packageName=workflow.name,
                        workspaceId=workspace.workspace_id,
                        workspaceName=workspace.name,
                        workflowId=workflow.workflow_id,
                        workflowName=workflow.name,
                        latestVersionLabel=latest.version_label,
                        latestSpecHash=latest.spec_hash,
                        publishedAt=latest.deployed_at,
                        releaseCount=len(deployments),
                    )
                )
        items.sort(key=lambda item: (item.published_at, item.package_key), reverse=True)
        return StrategyStudioReleasePackageListResponse(items=items)

    def list_release_versions(self, package_key: str) -> StrategyStudioReleaseVersionListResponse:
        workspace, workflow, deployments = self._find_release_deployments(package_key)
        items = [
            self._build_release_version_summary(
                workspace=workspace,
                workflow=workflow,
                deployment=deployment,
            )
            for deployment in deployments
        ]
        return StrategyStudioReleaseVersionListResponse(items=items)

    def get_release_package(self, package_key: str) -> StrategyStudioReleasePackageDetailResponse:
        workspace, workflow, deployments = self._find_release_deployments(package_key)
        latest = max(deployments, key=lambda item: item.deploy_version)
        return StrategyStudioReleasePackageDetailResponse(
            package=StrategyStudioReleasePackageSummary(
                packageKey=package_key,
                packageName=workflow.name,
                workspaceId=workspace.workspace_id,
                workspaceName=workspace.name,
                workflowId=workflow.workflow_id,
                workflowName=workflow.name,
                latestVersionLabel=latest.version_label,
                latestSpecHash=latest.spec_hash,
                publishedAt=latest.deployed_at,
                releaseCount=len(deployments),
            ),
            latestVersion=self._build_release_version_summary(
                workspace=workspace,
                workflow=workflow,
                deployment=latest,
            ),
            versionCount=len(deployments),
        )

    def get_release_version(
        self,
        package_key: str,
        *,
        version_label: str | None = None,
    ) -> StrategyStudioReleaseVersionSummary:
        workspace, workflow, deployments = self._find_release_deployments(package_key)
        if version_label is None:
            deployment = max(deployments, key=lambda item: item.deploy_version)
        else:
            deployment = next(
                (
                    item
                    for item in deployments
                    if item.version_label == version_label
                ),
                None,
            )
            if deployment is None:
                raise KeyError(version_label)
        return self._build_release_version_summary(
            workspace=workspace,
            workflow=workflow,
            deployment=deployment,
        )

    def get_release_bundle(
        self,
        package_key: str,
        version_label: str,
    ) -> StrategyPackageBundle:
        _, _, deployments = self._find_release_deployments(package_key)
        deployment = next(
            (
                item
                for item in deployments
                if item.version_label == version_label
            ),
            None,
        )
        if deployment is None:
            raise KeyError(version_label)
        if not isinstance(deployment.bundle_payload, Mapping):
            raise ValueError("release bundle payload unavailable")
        return StrategyPackageBundle.model_validate(deployment.bundle_payload)

    def compare_release_versions(
        self,
        package_key: str,
        left_version_label: str,
        right_version_label: str,
    ) -> StrategyStudioReleaseCompareResponse:
        left_bundle = self.get_release_bundle(package_key, left_version_label)
        right_bundle = self.get_release_bundle(package_key, right_version_label)
        left_bundle_payload = left_bundle.model_dump(by_alias=True, mode="json")
        right_bundle_payload = right_bundle.model_dump(by_alias=True, mode="json")
        manifest_changed_paths = _collect_changed_paths(
            left_bundle_payload.get("manifest"),
            right_bundle_payload.get("manifest"),
            prefix="manifest",
        )
        normalized_spec_changed_paths = _collect_changed_paths(
            left_bundle_payload.get("normalizedSpec"),
            right_bundle_payload.get("normalizedSpec"),
            prefix="normalizedSpec",
        )
        changed_paths = _collect_changed_paths(left_bundle_payload, right_bundle_payload)
        return StrategyStudioReleaseCompareResponse(
            packageKey=package_key,
            leftVersionLabel=left_version_label,
            rightVersionLabel=right_version_label,
            changedPaths=changed_paths,
            manifestChangedPaths=manifest_changed_paths,
            normalizedSpecChangedPaths=normalized_spec_changed_paths,
            leftBundle=left_bundle_payload,
            rightBundle=right_bundle_payload,
        )

    async def deploy_strategy_spec(
        self,
        request: StrategyStudioStrategySpecDeployRequest,
    ) -> StrategyStudioStrategySpecDeployResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=request.workspace
            if request.workspace is not None
            else self._workspace_store.get_workspace(),
            workflow_id=request.workflow_id,
        )
        spec = workspace.strategy_spec
        if spec is None:
            raise ValueError("strategy spec unavailable")
        spec.spec_hash = compute_strategy_spec_hash(spec)
        issues = self._validate_strategy_spec_document(spec)
        blocking_issues = [item for item in issues if item.severity == "error"]
        if blocking_issues:
            message = "; ".join(item.message for item in blocking_issues)
            raise ValueError(f"strategy spec validation failed: {message}")
        workflow = self._resolve_selected_workflow(workspace)
        compatibility = self.check_runtime_compatibility(
            StrategyStudioCompatibilityCheckRequest(
                workspace=workspace,
                workflowId=workflow.workflow_id,
                runtimeProfileKey=request.runtime_profile_key,
            )
        )
        if not compatibility.compatible:
            raise ValueError(
                "runtime compatibility check failed: " + "; ".join(compatibility.issues)
            )
        latest = self._latest_spec_deployment(workspace, workflow_id=workflow.workflow_id)
        deploy_version = (latest.deploy_version + 1) if latest is not None else 1
        deployed_at = datetime.now(UTC).isoformat()
        package_key = _release_package_key(workspace.workspace_id, workflow.workflow_id)
        version_label = _release_version_label(deploy_version)
        workflow.package_binding.package_key = package_key
        workflow.package_binding.version_label = version_label
        bundle = self._build_release_bundle_payload(
            workspace=workspace,
            workflow=workflow,
            spec=spec,
            deployed_at=deployed_at,
            version_label=version_label,
            release_notes=_coerce_non_empty_str(request.change_note),
        )
        deployment = StrategyStudioSpecDeploymentRecord(
            deploymentId=f"spec-deploy-{workspace.workspace_id}-{workflow.workflow_id}-{deploy_version:04d}",
            deployVersion=deploy_version,
            packageKey=package_key,
            versionLabel=version_label,
            workspaceId=workspace.workspace_id,
            workflowId=workflow.workflow_id,
            workflowName=workflow.name,
            schemaVersion=spec.metadata.schema_version,
            specHash=spec.spec_hash,
            deployedAt=deployed_at,
            specDeployTopic=spec.execution_wiring_spec.spec_deploy_topic,
            changeNote=_coerce_non_empty_str(request.change_note),
            bundlePayload=bundle.model_dump(by_alias=True, mode="json"),
            published=self._publisher is not None,
        )
        workspace.spec_deployments = ([deployment] + list(workspace.spec_deployments))[:50]
        saved = await self._workspace_store.save_workspace(workspace)
        if self._publisher is not None:
            await self._publisher.publish(
                spec.execution_wiring_spec.spec_deploy_topic,
                {
                    "deployment": deployment.model_dump(by_alias=True, mode="json"),
                    "spec": spec.model_dump(by_alias=True, mode="json"),
                },
            )
        self._emit_audit_event(
            "strategy_studio.spec.deployed",
            strategy_id=workspace.workspace_id,
            params={
                "workspace_id": workspace.workspace_id,
                "workflow_id": workflow.workflow_id,
                "deploy_version": deploy_version,
                "spec_hash": spec.spec_hash,
                "schema_version": spec.metadata.schema_version,
                "spec_deploy_topic": spec.execution_wiring_spec.spec_deploy_topic,
            },
        )
        hydrated_saved = self._prepare_workspace_for_strategy_spec(
            workspace=saved.workspace,
            workflow_id=workflow.workflow_id,
        )
        return StrategyStudioStrategySpecDeployResponse(
            ok=True,
            deployment=deployment,
            normalizedSpec=hydrated_saved.strategy_spec,
            summary=self._build_spec_summary(hydrated_saved),
        )

    def validate_workflow(
        self,
        request: StrategyStudioWorkflowValidateRequest,
    ) -> StrategyStudioWorkflowValidateResponse:
        workflow = self._resolve_workflow_definition(
            workspace=request.workspace,
            workflow_id=request.workflow_id,
            inline_workflow=request.workflow,
        )
        issues = self._workflow_engine.validate(workflow)
        return StrategyStudioWorkflowValidateResponse(
            ok=not any(item.severity == "error" for item in issues),
            workflowId=workflow.workflow_id,
            issues=issues,
            normalizedWorkflow=workflow,
        )

    def resolve_workflow_bindings(
        self,
        workflow_id: str,
        *,
        inline_workflow: StrategyStudioWorkflowDefinition | None = None,
    ) -> StrategyStudioWorkflowBindingResolutionResponse:
        workflow = inline_workflow or self.get_workflow(workflow_id).workflow
        items: list[dict[str, Any]] = []
        for node in workflow.nodes:
            definition = self._workflow_engine.get_node_definition(node.type)
            input_items = []
            for input_key in definition.input_keys:
                matching_edges = [
                    edge
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id and edge.to_input_key == input_key
                ]
                if matching_edges:
                    edge = matching_edges[0]
                    input_items.append(
                        {
                            "inputKey": input_key,
                            "sourceType": "edge",
                            "sourceValue": f"{edge.from_node_id}.{edge.from_path}",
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
            workspace=request.workspace,
            workflow_id=request.workflow_id,
            inline_workflow=request.workflow,
        )
        try:
            owning_workspace, _ = self._find_workflow(workflow.workflow_id)
        except KeyError:
            if request.workspace is not None:
                owning_workspace = request.workspace.model_copy(deep=True)
            else:
                owning_workspace = self._workspace_store.get_workspace()
        if request.async_mode:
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
            await self._persist_workflow_run(workspace=owning_workspace, run=placeholder_run)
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
                self._execute_workflow_run_task(
                    run_id=run_id,
                    workflow=workflow,
                    owning_workspace=owning_workspace,
                    inputs=request.inputs,
                    variables=request.variables,
                )
            )
            return StrategyStudioWorkflowRunResponse(run=placeholder_run)
        run = await self._workflow_engine.run(
            workflow,
            inputs=request.inputs,
            variables=request.variables,
        )
        await self._finalize_workflow_run(owning_workspace=owning_workspace, run=run)
        return StrategyStudioWorkflowRunResponse(run=run)

    async def _load_workflow_definition_for_engine(self, workflow_id: str) -> StrategyStudioWorkflowDefinition:
        return self.get_workflow(workflow_id).workflow

    async def _record_nested_workflow_run(self, run: StrategyStudioWorkflowRunState) -> None:
        owning_workspace, _ = self._find_workflow(run.workflow_id)
        await self._persist_workflow_run(workspace=owning_workspace, run=run)

    async def _execute_workflow_run_task(
        self,
        *,
        run_id: str,
        workflow: StrategyStudioWorkflowDefinition,
        owning_workspace: StrategyStudioWorkspace,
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
        await self._persist_workflow_run(workspace=owning_workspace, run=running_run)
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
            await self._finalize_workflow_run(owning_workspace=owning_workspace, run=failed_run)
        else:
            await self._finalize_workflow_run(owning_workspace=owning_workspace, run=run)
        finally:
            self._workflow_run_tasks.pop(run_id, None)

    async def _finalize_workflow_run(
        self,
        *,
        owning_workspace: StrategyStudioWorkspace,
        run: StrategyStudioWorkflowRunState,
    ) -> None:
        await self._persist_workflow_run(workspace=owning_workspace, run=run)
        for node_run in run.node_runs:
            self._emit_audit_event(
                "strategy_studio.workflow.node_run",
                strategy_id=owning_workspace.workspace_id,
                level="info" if node_run.status == "completed" else "error",
                params={
                    "workspace_id": owning_workspace.workspace_id,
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
            strategy_id=owning_workspace.workspace_id,
            level="info" if run.status == "completed" else "error",
            params={
                "workspace_id": owning_workspace.workspace_id,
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
        workspace_id: str | None = None,
    ) -> StrategyStudioWorkflowRunState:
        if workspace_id is not None:
            if self._run_store is not None:
                run = self._run_store.get_run(run_id)
                if run.workflow_id:
                    workflow, source_workspace_id = self._workflow_store.get_workflow(run.workflow_id) if self._workflow_store is not None else (None, workspace_id)
                    if source_workspace_id != workspace_id:
                        raise KeyError(run_id)
                return run
            workspace = self._workspace_store.get_workspace(workspace_id)
            run = workspace.workflow_runs.get(run_id)
            if run is None:
                raise KeyError(run_id)
            return run
        if self._run_store is not None:
            return self._run_store.get_run(run_id)
        for workspace in self._workspace_store.list_workspace_models():
            run = workspace.workflow_runs.get(run_id)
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
            for workspace in self._workspace_store.list_workspace_models():
                runs.extend(
                    run.model_copy(deep=True)
                    for run in workspace.workflow_runs.values()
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

    def get_artifact_chart(self, artifact_id: str) -> StrategyStudioArtifactChartResponse:
        artifact_type, payload, run = self._resolve_artifact_payload(artifact_id)
        chart = self._build_artifact_chart(artifact_id, artifact_type, payload, run)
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
        workspace_id: str | None = None,
    ) -> StrategyStudioStrategyDraftResponse:
        workspace = self._prepare_workspace_for_strategy_spec(
            workspace=self._workspace_store.get_workspace(workspace_id)
        )
        workflow = self._resolve_selected_workflow(workspace)
        spec = workspace.strategy_spec
        selected_symbol = self._resolve_primary_symbol(workspace, symbol, workflow=workflow)
        parameters = [
            {
                "name": "workflow_id",
                "type": "str",
                "value": workflow.workflow_id,
            },
            {"name": "default_quantity", "type": "int", "value": workspace.signal.default_quantity},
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
            "name": workspace.strategy_name,
            "symbol": selected_symbol or "",
            "mode": workspace.signal.mode,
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
        if workspace.binding.strategy_id:
            notes.append(f"当前工作台已绑定策略 {workspace.binding.strategy_id}。")
        if workspace.selected_workflow_id:
            notes.append(f"当前工作台默认工作流为 {workspace.selected_workflow_id}。")
        notes.append("该策略草稿将把 StrategySpec 交给 strategy_service 运行，而不是依赖工作台直接持续产出 trade signals。")
        return StrategyStudioStrategyDraftResponse(strategyPayload=payload, notes=notes)

    async def publish_signal(
        self,
        request: StrategyStudioSignalPublishRequest,
    ) -> StrategyStudioSignalPublishResponse:
        if self._publisher is None:
            raise RuntimeError("Redis publisher is not configured")
        workspace = self._workspace_store.get_workspace()
        payload = {
            "id": f"studio-signal-{uuid4().hex[:12]}",
            "created_at": datetime.now(UTC).isoformat(),
            "type": "news_signal",
            "stream": "news_signal",
            "signal_source": "strategy_studio",
            "workflow_id": workspace.workspace_id,
            "strategy": request.strategy_name or workspace.strategy_name,
            "strategy_name": request.strategy_name or workspace.strategy_name,
            "strategy_id": request.strategy_id or workspace.binding.strategy_id,
            "symbol": request.symbol.strip().upper(),
            "action": request.action,
            "quantity": int(max(request.quantity, 1)),
            "reason": request.reason,
            "entry_price": request.entry_price,
            "take_profit": request.take_profit,
            "stop_loss": request.stop_loss,
            "metadata": {
                "workspace_id": workspace.workspace_id,
                "analysis_interval": workspace.technical.primary_interval,
                "execution_interval": workspace.technical.execution_interval,
                "holding_period_days": workspace.technical.holding_period_days,
                **dict(request.metadata),
            },
        }
        await self._publisher.publish(self._signal_channel, payload)
        self._emit_audit_event(
            "strategy_studio.signal.published",
            strategy_id=workspace.workspace_id,
            symbols=[payload["symbol"]],
            params={
                "workspace_id": workspace.workspace_id,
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
        workspace = self._normalize_workspace_request(request.workspace)
        client_request_id = _coerce_non_empty_str(request.variables.get("clientRequestId"))
        node_id = _coerce_non_empty_str(request.variables.get("nodeId"))
        state = _StageJobState(
            job_id=job_id,
            client_request_id=client_request_id,
            workspace_id=workspace.workspace_id,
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
                        workspace=request.workspace,
                        variables=request.variables,
                    )
                )
            else:
                result = await self._run_stage_analyze(
                    StrategyStudioStageRunRequest(
                        stageId=request.stage_id,
                        symbol=request.symbol,
                        templateId=request.template_id,
                        workspace=request.workspace,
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
            "workspaceId": state.workspace_id,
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

    def _normalize_workspace_request(
        self,
        request_workspace: StrategyStudioWorkspace | None,
    ) -> StrategyStudioWorkspace:
        if request_workspace is None:
            return self._workspace_store.get_workspace()
        workspace = request_workspace.model_copy(deep=True)
        try:
            persisted = self._workspace_store.get_workspace(workspace.workspace_id)
        except Exception:
            return workspace
        merged_stage_runs = dict(persisted.stage_runs)
        merged_stage_runs.update(workspace.stage_runs)
        workspace.stage_runs = merged_stage_runs
        return workspace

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
        workspace: StrategyStudioWorkspace,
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
    ) -> tuple[StrategyStudioWorkspace, str | None]:
        audit_event_id = self._emit_audit_event(
            "strategy_studio.stage.ran",
            strategy_id=workspace.workspace_id,
            level="info" if ok else "error",
            params={
                "workspace_id": workspace.workspace_id,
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
        updated_workspace = workspace.model_copy(deep=True)
        stage_runs = dict(updated_workspace.stage_runs)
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
        updated_workspace.stage_runs = stage_runs
        saved = await self._workspace_store.save_workspace(updated_workspace)
        return saved.workspace, audit_event_id

    async def _run_stage_collect(
        self,
        request: StrategyStudioStageRunRequest,
    ) -> StrategyStudioStageRunResponse:
        workspace = self._normalize_workspace_request(request.workspace)
        node, node_index = self._resolve_requested_node(workspace, request)
        node_id = node.node_id if node is not None else str(request.variables.get("nodeId") or request.stage_id).strip()
        previous_stage_results = self._collect_previous_stage_results(workspace, until_index=node_index)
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
                workspace=workspace,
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
                workspace=workspace,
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
                workspace=workspace,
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
        workspace = self._normalize_workspace_request(request.workspace)
        node, node_index = self._resolve_requested_node(workspace, request)
        node_id = node.node_id if node is not None else str(request.variables.get("nodeId") or request.stage_id).strip()
        previous_stage_results = self._collect_previous_stage_results(workspace, until_index=node_index)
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
                workspace=workspace,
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

        existing_state = workspace.stage_runs.get(node_id)
        if existing_state and existing_state.data_context:
            data_context = dict(existing_state.data_context)
        if not data_context and not require_existing_data:
            data_context = await self._build_stage_data_context(
                workspace=workspace,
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
                workspace=workspace,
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
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
                data_context=data_context,
            )
            result = await llm_service.run(
                module=_STAGE_TO_LLM_MODULE[request.stage_id],
                variables=variables,
                template_id=request.template_id or variables.get("prompt_template_id"),
                request_id=f"strategy-studio-{workspace.workspace_id}-{node_id}-{uuid4().hex[:8]}",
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
            workspace=workspace,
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
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
    ) -> tuple[StrategyStudioLegacyWorkflowNode | None, int]:
        requested_node_id = str(request.variables.get("nodeId") or "").strip()
        for index, node in enumerate(workspace.workflow_nodes):
            if requested_node_id and node.node_id == requested_node_id:
                return node, index
        for index, node in enumerate(workspace.workflow_nodes):
            if node.stage_id == request.stage_id:
                return node, index
        return None, len(workspace.workflow_nodes)

    def _resolve_workflow_definition(
        self,
        *,
        workspace: StrategyStudioWorkspace | None,
        workflow_id: str | None,
        inline_workflow: StrategyStudioWorkflowDefinition | None,
    ) -> StrategyStudioWorkflowDefinition:
        if inline_workflow is not None:
            return inline_workflow.model_copy(deep=True)
        normalized_workspace = (
            self._normalize_workspace_request(workspace)
            if workspace is not None
            else None
        )
        if workflow_id:
            if normalized_workspace is not None:
                for workflow in normalized_workspace.workflow_definitions:
                    if workflow.workflow_id == workflow_id:
                        return workflow.model_copy(deep=True)
            _, workflow = self._find_workflow(workflow_id)
            return workflow
        if normalized_workspace is not None:
            selected_id = normalized_workspace.selected_workflow_id
            for workflow in normalized_workspace.workflow_definitions:
                if workflow.workflow_id == selected_id:
                    return workflow.model_copy(deep=True)
            if normalized_workspace.workflow_definitions:
                return normalized_workspace.workflow_definitions[0].model_copy(deep=True)
        list_response = self.list_workflows()
        if list_response.items:
            _, workflow = self._find_workflow(list_response.items[0].workflow_id)
            return workflow
        raise KeyError(workflow_id or "workflow")

    def _find_workflow(
        self,
        workflow_id: str,
    ) -> tuple[StrategyStudioWorkspace, StrategyStudioWorkflowDefinition]:
        if self._workflow_store is not None:
            try:
                workflow, source_workspace_id = self._workflow_store.get_workflow(workflow_id)
                return self._workspace_store.get_workspace(source_workspace_id), workflow
            except KeyError:
                pass
        selected_workspace_id = self._workspace_store.selected_workspace_id
        fallback_match: tuple[StrategyStudioWorkspace, StrategyStudioWorkflowDefinition] | None = None
        for workspace in self._workspace_store.list_workspace_models():
            for workflow in workspace.workflow_definitions:
                if workflow.workflow_id == workflow_id:
                    match = (workspace, workflow.model_copy(deep=True))
                    if workspace.workspace_id == selected_workspace_id:
                        return match
                    if fallback_match is None:
                        fallback_match = match
        if fallback_match is not None:
            return fallback_match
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
    ) -> dict[str, Any]:
        if artifact_type == "bars":
            rows = self._artifact_rows("bars", payload)
            return {
                "chartType": "candles_with_markers",
                "artifactId": artifact_id,
                "bars": rows,
                "markers": [],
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
                {
                    "id": f"{index}",
                    "timestamp": row.get("timestamp") or row.get("time"),
                    "side": "sell" if str(row.get("action") or "").upper() == "SELL" else "buy",
                    "price": row.get("price") or row.get("entryPrice") or row.get("entry_price"),
                }
                for index, row in enumerate(signal_rows)
                if row.get("timestamp") or row.get("time")
            ]
            return {
                "chartType": "candles_with_markers",
                "artifactId": artifact_id,
                "bars": bars,
                "markers": markers,
            }
        return {"chartType": "unsupported", "artifactId": artifact_id}

    async def _persist_workflow_run(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        run: StrategyStudioWorkflowRunState,
    ) -> None:
        if self._run_store is not None:
            await self._run_store.save_run(run)
            return
        updated_workspace = workspace.model_copy(deep=True)
        workflow_runs = dict(updated_workspace.workflow_runs)
        workflow_runs[run.run_id] = run
        updated_workspace.workflow_runs = workflow_runs
        if updated_workspace.selected_workflow_id is None:
            updated_workspace.selected_workflow_id = run.workflow_id
        await self._workspace_store.save_workspace(updated_workspace)

    def _collect_previous_stage_results(
        self,
        workspace: StrategyStudioWorkspace,
        *,
        until_index: int,
    ) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for index, node in enumerate(workspace.workflow_nodes):
            if index >= until_index:
                break
            state = workspace.stage_runs.get(node.node_id)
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
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        if request.stage_id == "screener":
            return await self._build_screener_data_context(
                workspace=workspace,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "technical":
            return await self._build_technical_data_context(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        if request.stage_id == "options":
            return await self._build_options_data_context(
                workspace=workspace,
                request=request,
                node=node,
                previous_stage_results=previous_stage_results,
            )
        return self._build_signal_data_context(
            workspace=workspace,
            request=request,
            previous_stage_results=previous_stage_results,
        )

    async def _build_screener_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        top_candidates = _coerce_int(
            node_config.get("top_candidates", workspace.screener.top_candidates),
            default=workspace.screener.top_candidates,
        )
        shortlist_size = _coerce_int(
            node_config.get("shortlist_size", workspace.screener.shortlist_size),
            default=workspace.screener.shortlist_size,
        )
        threshold = _coerce_float(
            node_config.get("monthly_change_threshold_pct", workspace.screener.monthly_change_threshold_pct)
        )
        monthly_threshold = threshold if threshold is not None else workspace.screener.monthly_change_threshold_pct
        require_abnormal_options_activity = _coerce_bool(
            node_config.get("abnormal_options_activity", workspace.screener.abnormal_options_activity),
            default=workspace.screener.abnormal_options_activity,
        )
        universe_instrument = str(
            node_config.get("instrument")
            or workspace.screener.instrument
            or "STK"
        ).strip() or "STK"
        universe_location = str(
            node_config.get("location_code")
            or node_config.get("locationCode")
            or workspace.screener.location_code
            or "STK.US.MAJOR"
        ).strip() or "STK.US.MAJOR"
        watchlist = _dedupe_symbols(workspace.watchlist_symbols)[: max(top_candidates, 1)]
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
            or _coerce_non_empty_str(getattr(workspace.screener, "scan_code", None))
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
                min_open_interest=workspace.options.min_open_interest,
                min_option_volume=workspace.options.min_volume,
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
                        target_dte_days=workspace.options.target_dte_days,
                        min_dte_days=max(0, workspace.options.target_dte_days - 4),
                        max_dte_days=max(workspace.options.max_dte_days, workspace.options.target_dte_days + 4),
                        strike_count=2,
                    )
                except Exception as exc:
                    option_warning = str(exc)
                    option_chain_summary = None
            try:
                bars = await self._fetch_symbol_bars(
                    symbol,
                    timeframe=workspace.technical.primary_interval,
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
        workspace: StrategyStudioWorkspace,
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
            candidate_symbols = _dedupe_symbols(workspace.watchlist_symbols)[:10]
        top_ranked = _coerce_int(
            node_config.get("top_ranked", workspace.screener.shortlist_size),
            default=workspace.screener.shortlist_size,
        )
        metrics: list[dict[str, Any]] = []
        for symbol in candidate_symbols[:10]:
            bars = await self._fetch_symbol_bars(symbol, timeframe=workspace.technical.primary_interval, lookback_days=220)
            metrics.append(self._build_technical_snapshot(symbol, bars))
        return {
            "stage": "technical",
            "workflowIntent": "calculate_indicators_then_ai_analysis",
            "analysisInterval": workspace.technical.primary_interval,
            "executionInterval": workspace.technical.execution_interval,
            "holdingPeriodDays": workspace.technical.holding_period_days,
            "requestedTopRanked": top_ranked,
            "candidateSymbols": candidate_symbols[:10],
            "technicalSnapshots": metrics,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    async def _build_options_data_context(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        node_config = dict(node.config) if node is not None else {}
        explicit_symbol = _normalize_symbol(request.symbol)
        symbols = [explicit_symbol] if explicit_symbol else self._resolve_symbols_from_previous_results(previous_stage_results)
        if not symbols:
            symbols = _dedupe_symbols(workspace.watchlist_symbols)[:3]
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
            bars = await self._fetch_symbol_bars(symbol, timeframe=workspace.technical.primary_interval, lookback_days=120)
            underlyings.append(self._build_underlying_snapshot(symbol, bars))
            chain_payload = chain_snapshots.get(symbol)
            if chain_payload is None:
                fetched_chain = await self._fetch_option_chain_summary(
                    symbol,
                    target_dte_days=workspace.options.target_dte_days,
                    min_dte_days=max(0, workspace.options.target_dte_days - 3),
                    max_dte_days=max(workspace.options.max_dte_days, workspace.options.target_dte_days + 5),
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
            "targetDteDays": workspace.options.target_dte_days,
            "maxDteDays": workspace.options.max_dte_days,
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
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        selected_setup = self._extract_selected_setup(previous_stage_results)
        explicit_symbol = _normalize_symbol(request.symbol)
        return {
            "stage": "signal",
            "workflowIntent": "normalize_setup_into_trade_signal",
            "symbol": explicit_symbol or _normalize_symbol(selected_setup.get("symbol")) or self._resolve_primary_symbol(workspace, None),
            "selectedSetup": selected_setup,
            "binding": workspace.binding.model_dump(by_alias=True),
            "defaultQuantity": workspace.signal.default_quantity,
            "signalChannel": workspace.signal.channel,
            "mode": workspace.signal.mode,
            "previousStageResults": dict(previous_stage_results),
            "notes": [],
        }

    def _build_stage_variables(
        self,
        *,
        workspace: StrategyStudioWorkspace,
        request: StrategyStudioStageRunRequest,
        node: StrategyStudioLegacyWorkflowNode | None,
        previous_stage_results: Mapping[str, Mapping[str, Any]],
        data_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        base = {
            "workspace": workspace.model_dump(by_alias=True),
            "watchlist_symbols": workspace.watchlist_symbols,
            "holding_period_days": workspace.technical.holding_period_days,
            "analysis_interval": workspace.technical.primary_interval,
            "execution_interval": workspace.technical.execution_interval,
            "target_dte_days": workspace.options.target_dte_days,
            "source_prompt_summary": list(_WORKFLOW_SUMMARY),
            "workflow_summary": list(_WORKFLOW_SUMMARY),
            "workflow_nodes": [workflow_node.model_dump(by_alias=True) for workflow_node in workspace.workflow_nodes],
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
        workspace: StrategyStudioWorkspace,
        preferred: str | None,
        *,
        workflow: StrategyStudioWorkflowDefinition | None = None,
    ) -> str | None:
        if isinstance(preferred, str) and preferred.strip():
            return preferred.strip().upper()
        selected_workflow = workflow or (
            workspace.workflow_definitions[0] if workspace.workflow_definitions else None
        )
        workflow_symbol = (
            _normalize_symbol(selected_workflow.execution_profile.symbol)
            if selected_workflow is not None
            else None
        )
        if workflow_symbol:
            return workflow_symbol
        for symbol in workspace.watchlist_symbols:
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
