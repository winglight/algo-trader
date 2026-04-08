"""Strategy template used by Strategy Studio to consume published trade signals."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from src.common.orders import OrderSide
from src.strategies.templates import StrategySignal, StrategyTemplate


class StrategyStudioSignalStrategy(StrategyTemplate):
    """Consume Strategy Studio signals and convert them into executable orders."""

    name: str = "Strategy Studio Signal Strategy"
    description: str = "Consume Strategy Studio trade signals and emit strategy orders."
    strategy_type: str = "strategy_studio_signal"
    data_feed_mode: str = "news_signal"
    required_market_data_streams: Sequence[str] = ("news_signal",)

    symbol: str = ""
    workflow_id: str = "strategy-studio-default"
    signal_source: str = "strategy_studio"
    default_quantity: int = 1
    holding_period_days: int = 5
    execution_interval: str = "1h"
    analysis_interval: str = "1d"
    symbol_whitelist: Sequence[str] = ()
    allowed_actions: Sequence[str] = ("BUY", "SELL", "CLOSE")
    target_strategy_id: str | None = None

    parameter_definitions = {
        "symbol": {
            "type": "str",
            "allow_null": True,
            "label": "Default Symbol",
            "description": "Fallback symbol when the incoming Strategy Studio signal omits symbol.",
        },
        "workflow_id": {
            "type": "str",
            "default": "strategy-studio-default",
            "label": "Workflow ID",
            "description": "Only accept signals from the matching Strategy Studio workflow.",
        },
        "signal_source": {
            "type": "str",
            "default": "strategy_studio",
            "label": "Signal Source",
            "description": "Expected signal source value.",
        },
        "default_quantity": {
            "type": "int",
            "default": 1,
            "min": 1,
            "label": "Default Quantity",
            "description": "Fallback quantity used when the signal omits size.",
        },
        "holding_period_days": {
            "type": "int",
            "default": 5,
            "min": 1,
            "label": "Holding Period Days",
            "description": "Reference holding cycle carried in the emitted metadata.",
        },
        "execution_interval": {
            "type": "str",
            "default": "1h",
            "label": "Execution Interval",
            "description": "Execution timeframe for the setup.",
        },
        "analysis_interval": {
            "type": "str",
            "default": "1d",
            "label": "Analysis Interval",
            "description": "Primary thesis timeframe for the setup.",
        },
        "symbol_whitelist": {
            "type": "list",
            "allow_null": True,
            "default": None,
            "label": "Symbol Whitelist",
            "description": "Allowed symbols for Strategy Studio signals.",
        },
        "target_strategy_id": {
            "type": "str",
            "allow_null": True,
            "default": None,
            "label": "Target Strategy ID",
            "description": "Only accept signals explicitly targeting this strategy identifier.",
        },
    }

    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        if name in {"symbol_whitelist", "allowed_actions"}:
            return self._normalise_token_list(value)
        if name == "default_quantity":
            return self._normalise_order_quantity(value)
        return super()._normalise_parameter_value(name, value)

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        await self.handle_trade_signal(event)

    async def handle_trade_signal(self, payload: Mapping[str, Any]) -> None:
        source = str(payload.get("signal_source") or payload.get("source") or "").strip().lower()
        expected_source = str(getattr(self, "signal_source", "") or "").strip().lower()
        if expected_source and source and source != expected_source:
            return

        payload_metadata = payload.get("metadata")
        if not isinstance(payload_metadata, Mapping):
            payload_metadata = {}
        signal_workflow_id = str(
            payload.get("workflow_id")
            or payload.get("workflowId")
            or payload_metadata.get("workspace_id")
            or ""
        ).strip()
        configured_workflow_id = str(getattr(self, "workflow_id", "") or "").strip()
        if configured_workflow_id and signal_workflow_id and signal_workflow_id != configured_workflow_id:
            return

        configured_target_strategy_id = str(getattr(self, "target_strategy_id", "") or "").strip()
        payload_strategy_id = str(payload.get("strategy_id") or "").strip()
        current_identifier = str(getattr(self, "identifier", "") or "").strip()
        if configured_target_strategy_id and payload_strategy_id and payload_strategy_id != configured_target_strategy_id:
            return
        if payload_strategy_id and current_identifier and payload_strategy_id != current_identifier:
            return

        action = self._resolve_action(payload)
        symbol = self._resolve_symbol(payload)
        quantity = self._resolve_quantity(payload)
        metadata = self._build_metadata(payload)

        if not symbol or not action or quantity <= 0:
            return

        whitelist = set(self._normalise_token_list(self.symbol_whitelist))
        if whitelist and symbol not in whitelist:
            return

        if action not in set(self._normalise_token_list(self.allowed_actions)):
            return

        if action == "CLOSE":
            metadata["close_position"] = True

        signal = StrategySignal(
            side=self._action_to_side(action),
            quantity=quantity,
            reason=self._resolve_reason(payload, action),
            metadata=metadata,
        )
        self.produce_signal(signal, is_exit_like=(action == "CLOSE"))

    def _resolve_action(self, payload: Mapping[str, Any]) -> str | None:
        value = payload.get("action") or payload.get("side")
        if isinstance(value, str):
            token = value.strip().upper()
            if token in {"BUY", "SELL", "CLOSE"}:
                return token
        return None

    def _resolve_symbol(self, payload: Mapping[str, Any]) -> str | None:
        value = payload.get("symbol")
        if isinstance(value, str) and value.strip():
            return value.strip().upper()
        symbol = getattr(self, "symbol", None)
        if isinstance(symbol, str) and symbol.strip():
            return symbol.strip().upper()
        return None

    def _resolve_quantity(self, payload: Mapping[str, Any]) -> int:
        if "quantity" in payload:
            return self._normalise_order_quantity(payload.get("quantity"))
        return self._normalise_order_quantity(getattr(self, "default_quantity", 0))

    def _resolve_reason(self, payload: Mapping[str, Any], action: str) -> str:
        reason = payload.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
        return f"strategy_studio_{action.lower()}"

    def _action_to_side(self, action: str) -> str:
        if action == "SELL":
            return OrderSide.SELL.value
        return OrderSide.BUY.value

    def _build_metadata(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        metadata = dict(payload.get("metadata") or {})
        metadata.setdefault("signal_source", "strategy_studio")
        metadata.setdefault("workflow_id", payload.get("workflow_id"))
        metadata.setdefault("analysis_interval", getattr(self, "analysis_interval", None))
        metadata.setdefault("execution_interval", getattr(self, "execution_interval", None))
        metadata.setdefault("holding_period_days", getattr(self, "holding_period_days", None))
        metadata.setdefault("entry_price_hint", payload.get("entry_price"))
        metadata.setdefault("take_profit", payload.get("take_profit"))
        metadata.setdefault("stop_loss", payload.get("stop_loss"))
        return metadata

    @staticmethod
    def _normalise_token_list(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items = [item.strip() for item in value.split(",")]
        else:
            try:
                raw_items = [str(item).strip() for item in value]
            except TypeError:
                raw_items = [str(value).strip()]
        return [item.upper() for item in raw_items if item]
