from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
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

    _spec_document: StrategySpecDocument | None = field(default=None, init=False, repr=False)
    _workflow_definition: StrategyStudioWorkflowDefinition | None = field(default=None, init=False, repr=False)
    _workflow_engine: StrategyStudioWorkflowEngine | None = field(default=None, init=False, repr=False)
    _trigger_intervals: set[str] = field(default_factory=set, init=False, repr=False)
    _last_signal_fingerprint: str | None = field(default=None, init=False, repr=False)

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
    }

    def __post_init__(self) -> None:
        super().__post_init__()
        self.default_quantity = max(1, int(self.default_quantity))
        self.exit_config.mode = ExitMode.NONE
        self._workflow_engine = StrategyStudioWorkflowEngine()
        self._refresh_spec_runtime()

    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        if name == "default_quantity":
            return max(1, int(value))
        if name == "strategy_spec" and isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return value
        return super()._normalise_parameter_value(name, value)

    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        applied = super().apply_parameter_updates(updates)
        if any(key in applied for key in {"strategy_spec", "workflow_id", "default_quantity"}):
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
        self._force_runtime_intervals(interval=primary_interval, intervals=intervals)

        self._workflow_definition = self._build_workflow_definition(spec, bar_subscriptions)
        self._trigger_intervals = {
            normalize_interval_token(item.timeframe) or str(item.timeframe)
            for item in bar_subscriptions
        }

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

    def _build_runtime_inputs(self) -> dict[str, Any]:
        workflow = self._workflow_definition
        if workflow is None:
            return {}
        inputs: dict[str, Any] = {}
        for node in workflow.nodes:
            if node.type != "source.market_bars":
                continue
            timeframe = normalize_interval_token(node.config.get("timeframe")) or self.interval
            lookback = max(int(node.config.get("lookbackBars") or self.history_limit), 1)
            with self._candles_lock:
                rows = list(self.get_candles(timeframe))[-lookback:]
            inputs[node.node_id] = [self._serialise_bar(row, timeframe=timeframe) for row in rows]
        return inputs

    def _serialise_bar(self, row: Mapping[str, Any], *, timeframe: str) -> dict[str, Any]:
        payload = dict(row)
        payload.setdefault("symbol", self.symbol)
        payload.setdefault("timeframe", timeframe)
        payload.setdefault("interval", timeframe)
        for field_name in ("start", "end", "timestamp", "open_time", "close_time"):
            value = payload.get(field_name)
            if isinstance(value, datetime):
                payload[field_name] = value.astimezone(UTC).isoformat()
        if "timestamp" not in payload and isinstance(row.get("end"), datetime):
            payload["timestamp"] = row["end"].astimezone(UTC).isoformat()
        return payload

    async def on_candle(self, candle: Mapping[str, Any]) -> None:
        if self._workflow_definition is None or self._workflow_engine is None:
            return
        if not bool(candle.get("is_closed", False)):
            return
        interval = normalize_interval_token(candle.get("interval") or candle.get("timeframe"))
        if interval not in self._trigger_intervals:
            return
        runtime_inputs = self._build_runtime_inputs()
        if not runtime_inputs:
            return
        run = await self._workflow_engine.run(
            self._workflow_definition,
            inputs=runtime_inputs,
            variables={"symbol": self.symbol, "timeframe": interval},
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

    async def _emit_trade_signals(
        self,
        output: Mapping[str, Any],
        *,
        candle: Mapping[str, Any],
    ) -> None:
        signals = output.get("signals")
        if not isinstance(signals, Sequence) or isinstance(signals, (str, bytes, bytearray)):
            return
        candle_end = candle.get("end")
        candle_end_iso = candle_end.astimezone(UTC).isoformat() if isinstance(candle_end, datetime) else ""
        for signal in signals:
            if not isinstance(signal, Mapping):
                continue
            action = _coerce_non_empty_str(signal.get("action"))
            if action is None:
                continue
            action = action.upper()
            if action not in {"BUY", "SELL"}:
                continue
            symbol = (_coerce_non_empty_str(signal.get("symbol")) or self.symbol).upper()
            fingerprint = hashlib.sha1(
                json.dumps(
                    {
                        "workflow_id": self.workflow_id,
                        "symbol": symbol,
                        "action": action,
                        "reason": signal.get("reason"),
                        "timestamp": signal.get("timestamp"),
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
                "strategy_type": self.strategy_type,
            }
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
