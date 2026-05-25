from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import math
from typing import Any, Mapping, Sequence

from src.common.schemas import StrategySpecDocument, compute_strategy_spec_hash
from src.common.market_data.aggregation import normalize_interval_token
from src.strategy.exit import ExitMode
from src.strategy.types import normalize_strategy_identifier
from src.strategy_studio_service.schemas import (
    StrategyStudioSubscriptionTarget,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowExecutionProfile,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowOutputContract,
)
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine

from .candle import CandleSubscriptionStrategy
from .templates import StrategySignal, StrategyTemplate


def _coerce_non_empty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _extract_signal_entries(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    signals: list[dict[str, Any]] = []
    for candidate in candidates:
        raw_signals = candidate.get("signals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes, bytearray)):
            for item in raw_signals:
                if isinstance(item, Mapping):
                    signals.append(dict(item))
        latest_signal = candidate.get("latestSignal")
        if not signals and isinstance(latest_signal, Mapping):
            signals.append(dict(latest_signal))
    return signals


def _extract_runtime_signal_entries(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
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
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes, bytearray)):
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
    return _extract_signal_entries(payload)


def _coerce_positive_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _normalise_option_right(value: Any) -> str | None:
    text = _coerce_non_empty_str(value)
    if text is None:
        return None
    token = text.upper()
    if token in {"C", "CALL"}:
        return "C"
    if token in {"P", "PUT"}:
        return "P"
    return None


def _normalise_execution_target(
    contract: Mapping[str, Any] | None,
    *,
    fallback_symbol: str,
) -> dict[str, Any] | None:
    if not isinstance(contract, Mapping):
        return None
    explicit_underlying = _coerce_non_empty_str(contract.get("underlyingSymbol") or contract.get("underlying_symbol"))
    raw_symbol = _coerce_non_empty_str(contract.get("symbol"))
    symbol = explicit_underlying or raw_symbol
    if symbol is not None:
        token = symbol.strip().upper()
        if any(ch.isdigit() for ch in token) or " " in token:
            symbol = fallback_symbol
    if symbol is None:
        symbol = fallback_symbol
    expiry = (
        _coerce_non_empty_str(contract.get("lastTradeDateOrContractMonth"))
        or _coerce_non_empty_str(contract.get("expiry"))
        or _coerce_non_empty_str(contract.get("expiration"))
        or _coerce_non_empty_str(contract.get("expiryDate"))
    )
    strike = _coerce_positive_float(contract.get("strike"))
    right = _normalise_option_right(contract.get("right") or contract.get("putCall") or contract.get("type"))
    local_symbol = _coerce_non_empty_str(
        contract.get("localSymbol") or contract.get("local_symbol") or contract.get("contractSymbol")
    )
    trading_class = _coerce_non_empty_str(contract.get("tradingClass") or contract.get("trading_class"))
    exchange = _coerce_non_empty_str(contract.get("exchange")) or "SMART"
    currency = _coerce_non_empty_str(contract.get("currency")) or "USD"
    multiplier = _coerce_non_empty_str(contract.get("multiplier")) or "100"
    if local_symbol is None and (expiry is None or strike is None or right is None):
        return None
    fingerprint = "|".join(
        str(part or "")
        for part in (
            symbol.upper(),
            expiry,
            strike,
            right,
            local_symbol,
        )
    )
    return {
        "sec_type": "OPT",
        "symbol": symbol.upper(),
        "underlying_symbol": symbol.upper(),
        "expiry": expiry,
        "lastTradeDateOrContractMonth": expiry,
        "strike": strike,
        "right": right,
        "local_symbol": local_symbol,
        "trading_class": trading_class or fallback_symbol.upper(),
        "exchange": exchange.upper(),
        "currency": currency.upper(),
        "multiplier": multiplier,
        "contract_fingerprint": fingerprint,
    }


def _infer_underlying_contract_defaults(symbol: str | None) -> dict[str, str]:
    token = _coerce_non_empty_str(symbol)
    if token is None:
        return {}
    defaults = {
        "ES": {"exchange": "CME", "sec_type": "FUT"},
        "MES": {"exchange": "CME", "sec_type": "FUT"},
        "NQ": {"exchange": "CME", "sec_type": "FUT"},
        "MNQ": {"exchange": "CME", "sec_type": "FUT"},
        "YM": {"exchange": "CBOT", "sec_type": "FUT"},
        "MYM": {"exchange": "CBOT", "sec_type": "FUT"},
        "RTY": {"exchange": "CME", "sec_type": "FUT"},
        "M2K": {"exchange": "CME", "sec_type": "FUT"},
        "VX": {"exchange": "CFE", "sec_type": "FUT"},
    }
    return dict(defaults.get(token.upper(), {}))


@dataclass
class StageGraphSpecStrategy(CandleSubscriptionStrategy, StrategyTemplate):
    """Runtime strategy that executes a deployed StrategySpec inside strategy_service."""

    name: str = "StageGraph Spec Strategy"
    strategy_type: str = "stage_graph_spec"
    description: str = "Execute deployed Strategy Studio StrategySpec in strategy_service."
    symbol: str = ""
    interval: str = "5m"
    history_limit: int = 720
    default_quantity: int = 1
    workflow_id: str = ""
    spec_hash: str = ""
    strategy_spec: dict[str, Any] | str | None = None
    underlying_symbol: str | None = None
    execution_target: dict[str, Any] | None = None
    execution_target_sync_enabled: bool = True

    _spec_document: StrategySpecDocument | None = field(default=None, init=False, repr=False)
    _workflow_definition: StrategyStudioWorkflowDefinition | None = field(default=None, init=False, repr=False)
    _workflow_engine: StrategyStudioWorkflowEngine | None = field(default=None, init=False, repr=False)
    _trigger_intervals: set[str] = field(default_factory=set, init=False, repr=False)
    _last_signal_fingerprint: str | None = field(default=None, init=False, repr=False)
    _last_run_end_by_interval: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    parameter_definitions = {
        "workflow_id": {
            "type": "str",
            "default": "",
            "label": "Workflow ID",
        },
        "strategy_spec": {
            "type": "dict",
            "default": None,
            "label": "Strategy Spec",
        },
        "default_quantity": {
            "type": "int",
            "default": 1,
            "min": 1,
            "label": "Default Quantity",
        },
        "execution_target": {
            "type": "dict",
            "default": None,
            "label": "Execution Target",
        },
        "underlying_symbol": {
            "type": "str",
            "default": "",
            "label": "Underlying Symbol",
        },
        "execution_target_sync_enabled": {
            "type": "bool",
            "default": True,
            "label": "Execution Target Sync Enabled",
        },
    }

    def __post_init__(self) -> None:
        super().__post_init__()
        self.default_quantity = max(1, int(self.default_quantity))
        self.exit_config.mode = ExitMode.NONE
        self._workflow_engine = StrategyStudioWorkflowEngine(
            market_data_client=self._resolve_market_data_client()
        )
        self._refresh_spec_runtime()

    def _ensure_workflow_engine(self) -> StrategyStudioWorkflowEngine:
        market_data_client = self._resolve_market_data_client()
        if self._workflow_engine is None or getattr(self._workflow_engine, "_market_data_client", None) is not market_data_client:
            self._workflow_engine = StrategyStudioWorkflowEngine(
                market_data_client=market_data_client
            )
        return self._workflow_engine

    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        if name == "default_quantity":
            return max(1, int(value))
        if name == "execution_target_sync_enabled":
            return bool(value)
        if name == "underlying_symbol":
            text = str(value or "").strip().upper()
            return text or None
        if name == "strategy_spec" and isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return value
        if name == "execution_target" and isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return value
        return super()._normalise_parameter_value(name, value)

    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        applied = super().apply_parameter_updates(updates)
        if any(
            key in applied
            for key in {
                "strategy_spec",
                "workflow_id",
                "default_quantity",
                "underlying_symbol",
                "execution_target",
                "execution_target_sync_enabled",
            }
        ):
            self._refresh_spec_runtime()
            if self.active and self._use_unified_data:
                self._schedule_coroutine(self._resubscribe_unified(reason="strategy_spec_updated"))
        return applied

    def _refresh_spec_runtime(self) -> None:
        payload = self.strategy_spec
        if payload is None:
            self._spec_document = None
            self._workflow_definition = None
            self._trigger_intervals = set()
            self._last_run_end_by_interval = {}
            return
        if isinstance(payload, str):
            payload = json.loads(payload)
        spec = StrategySpecDocument.model_validate(payload)
        spec.spec_hash = spec.spec_hash or compute_strategy_spec_hash(spec)
        self._spec_document = spec
        self.workflow_id = spec.metadata.workflow_id
        self.spec_hash = spec.spec_hash or ""

        bar_subscriptions = [
            item
            for item in spec.data_subscription_spec.subscriptions
            if item.stream == "bars" and item.timeframe
        ]
        if not bar_subscriptions:
            raise ValueError("StageGraph spec strategy requires at least one bars subscription")

        primary_symbol = _coerce_non_empty_str(bar_subscriptions[0].symbol)
        if primary_symbol is None:
            raise ValueError("StageGraph spec bars subscription symbol is missing")
        symbols = {
            str(item.symbol).strip().upper()
            for item in bar_subscriptions
            if _coerce_non_empty_str(item.symbol)
        }
        if len(symbols) != 1:
            raise ValueError("StageGraph spec strategy currently supports exactly one bars symbol")

        intervals = list(
            dict.fromkeys(
                normalize_interval_token(item.timeframe) or str(item.timeframe)
                for item in bar_subscriptions
            )
        )
        primary_interval = intervals[0] if intervals else "5m"
        self.symbol = primary_symbol.upper()
        if not self.underlying_symbol:
            self.underlying_symbol = self.symbol
        self._force_runtime_intervals(interval=primary_interval, intervals=intervals)

        self._workflow_definition = self._build_workflow_definition(spec, bar_subscriptions)
        self._trigger_intervals = {
            normalize_interval_token(item.timeframe) or str(item.timeframe)
            for item in bar_subscriptions
        }
        self._last_run_end_by_interval = {}

    def _build_workflow_definition(
        self,
        spec: StrategySpecDocument,
        bar_subscriptions: Sequence[Any],
    ) -> StrategyStudioWorkflowDefinition:
        primary = bar_subscriptions[0]
        duration = _coerce_non_empty_str(primary.history_lookback)
        targets = [
            StrategyStudioSubscriptionTarget(
                subscriptionId=item.subscription_id,
                symbol=item.symbol,
                stream=item.stream,
                timeframe=item.timeframe,
                historyLookback=item.history_lookback,
                realtimeRequired=item.realtime_required,
                metadata=dict(item.metadata or {}),
            )
            for item in spec.data_subscription_spec.subscriptions
        ]
        output_type = "trade_signal_batch"
        if spec.stage_graph_spec.output_node_id:
            output_node = next(
                (
                    node
                    for node in spec.stage_graph_spec.nodes
                    if node.node_id == spec.stage_graph_spec.output_node_id
                ),
                None,
            )
            if output_node is not None:
                output_type = output_node.output_object_type or output_type
        return StrategyStudioWorkflowDefinition(
            workflowId=spec.metadata.workflow_id,
            name=spec.metadata.name,
            description=f"StrategySpec runtime for {spec.metadata.name}",
            status="active",
            executionProfile=StrategyStudioWorkflowExecutionProfile(
                mode="live",
                symbol=primary.symbol,
                timeframe=primary.timeframe,
                duration=duration,
                subscriptionTargets=targets,
            ),
            outputContract=StrategyStudioWorkflowOutputContract(
                type=output_type,
                publishable=True,
            ),
            nodes=[
                StrategyStudioWorkflowNode(
                    nodeId=node.node_id,
                    type=node.type,
                    title=node.title,
                    enabled=node.enabled,
                    config=dict(node.config or {}),
                )
                for node in spec.stage_graph_spec.nodes
            ],
            edges=[
                StrategyStudioWorkflowEdge(
                    fromNodeId=edge.from_node_id,
                    toNodeId=edge.to_node_id,
                    toInputKey=edge.to_input_key,
                    fromPath=edge.from_path,
                )
                for edge in spec.stage_graph_spec.edges
            ],
            outputNodeId=spec.stage_graph_spec.output_node_id,
            metadata={"specHash": spec.spec_hash},
        )

    async def on_candle(self, candle: Mapping[str, Any]) -> None:
        if self._workflow_definition is None:
            return
        workflow_engine = self._ensure_workflow_engine()
        if not bool(candle.get("is_closed", False)):
            return
        interval = normalize_interval_token(candle.get("interval") or candle.get("timeframe"))
        if interval not in self._trigger_intervals:
            return
        candle_end_iso = (
            _coerce_non_empty_str(candle.get("end"))
            or _coerce_non_empty_str(candle.get("timestamp"))
            or _coerce_non_empty_str(candle.get("time"))
        )
        if candle_end_iso is not None:
            previous_end = self._last_run_end_by_interval.get(interval)
            if previous_end == candle_end_iso:
                return
        run = await workflow_engine.run(
            self._workflow_definition,
            inputs={},
            variables={
                "symbol": self.underlying_symbol or self.symbol,
                "timeframe": interval,
                "eventTimestamp": candle_end_iso,
            },
        )
        if run.status != "completed" or not isinstance(run.output, Mapping):
            self.logger.warning(
                "StageGraph spec execution failed",
                extra={
                    "workflow_id": self.workflow_id,
                    "status": run.status,
                    "error": run.error,
                },
            )
            return
        await self._emit_trade_signals(run.output, candle=candle)
        if candle_end_iso is not None:
            self._last_run_end_by_interval[interval] = candle_end_iso

    async def _emit_trade_signals(
        self,
        output: Mapping[str, Any],
        *,
        candle: Mapping[str, Any],
    ) -> None:
        signals = _extract_runtime_signal_entries(output)
        if not signals:
            return
        candle_end = candle.get("end")
        candle_end_iso = candle_end.astimezone(UTC).isoformat() if isinstance(candle_end, datetime) else ""
        for signal in signals:
            action = _coerce_non_empty_str(signal.get("action"))
            if action is None:
                continue
            action = action.upper()
            if action not in {"BUY", "SELL"}:
                continue
            symbol = (_coerce_non_empty_str(signal.get("symbol")) or self.symbol).upper()
            raw_contract = signal.get("contract")
            if not isinstance(raw_contract, Mapping):
                raw_contract = signal.get("executionTarget")
            underlying_symbol = self.underlying_symbol or self.symbol
            execution_target = _normalise_execution_target(
                raw_contract if isinstance(raw_contract, Mapping) else None,
                fallback_symbol=underlying_symbol,
            )
            target_symbol = (
                _coerce_non_empty_str(execution_target.get("symbol")) if execution_target else None
            ) or self.symbol
            fingerprint = hashlib.sha1(
                json.dumps(
                    {
                        "workflow_id": self.workflow_id,
                        "symbol": symbol,
                        "target_symbol": target_symbol,
                        "action": action,
                        "reason": signal.get("reason"),
                        "candle_end": candle_end_iso,
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            if fingerprint == self._last_signal_fingerprint:
                continue
            self._last_signal_fingerprint = fingerprint
            metadata = {
                "workflow_id": self.workflow_id,
                "spec_hash": self.spec_hash,
                "signal_source": "stage_graph_spec",
                "confidence": signal.get("confidence"),
                "entry_price_hint": signal.get("entryPrice"),
                "symbol": symbol,
                "underlying_symbol": underlying_symbol,
                "strategy_type": self.strategy_type,
            }
            if execution_target is not None:
                metadata["execution_target"] = execution_target
                metadata["sec_type"] = execution_target.get("sec_type")
                metadata["symbol"] = execution_target.get("symbol") or target_symbol
                metadata["underlying_symbol"] = execution_target.get("underlying_symbol") or underlying_symbol
                metadata["last_trade_date"] = (
                    execution_target.get("lastTradeDateOrContractMonth") or execution_target.get("expiry")
                )
                metadata["strike"] = execution_target.get("strike")
                metadata["right"] = execution_target.get("right")
                metadata["local_symbol"] = execution_target.get("local_symbol")
                metadata["trading_class"] = execution_target.get("trading_class")
                metadata["exchange"] = execution_target.get("exchange")
                metadata["currency"] = execution_target.get("currency")
                metadata["multiplier"] = execution_target.get("multiplier")
                metadata["contract_fingerprint"] = execution_target.get("contract_fingerprint")
                if self.execution_target_sync_enabled:
                    self.execution_target = dict(execution_target)
            else:
                defaults = _infer_underlying_contract_defaults(target_symbol)
                if defaults:
                    metadata.setdefault("symbol", target_symbol)
                    metadata.setdefault("exchange", defaults.get("exchange"))
                    metadata.setdefault("sec_type", defaults.get("sec_type"))
            strategy_id = normalize_strategy_identifier(getattr(self, "identifier", None))
            if strategy_id is not None:
                metadata["strategy_id"] = strategy_id
            self.produce_signal(
                StrategySignal(
                    side=action,
                    quantity=max(1, int(self.default_quantity)),
                    reason=str(signal.get("reason") or "stage_graph_spec_signal"),
                    metadata=metadata,
                )
            )

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        await super().on_market_event(event)
