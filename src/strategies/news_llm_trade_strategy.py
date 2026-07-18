"""Strategy template for handling news LLM trade signals."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.orders import OrderSide
from src.strategies.templates import StrategySignal, StrategyTemplate


class NewsLlmTradeStrategy(StrategyTemplate):
    """Consume news-driven trade signals and emit orders."""

    name: str = "News LLM Trade Strategy"
    description: str = "Consume trade signals from the news service and execute orders."
    strategy_type: str = "news_llm_trade"
    data_feed_mode: str = "news_signal"
    required_market_data_streams: Sequence[str] = ("news_signal",)

    symbol: str = ""
    default_quantity: int = 1
    allowed_actions: Sequence[str] = ("BUY", "SELL", "CLOSE")
    symbol_whitelist: Sequence[str] = ()
    max_slippage_bps: float = 0.0
    cooldown_seconds: float = 0.0

    parameter_definitions = {
        "symbol": {
            "type": "str",
            "allow_null": True,
            "label": "Default Symbol",
            "description": "Fallback symbol if the signal does not include one.",
        },
        "symbol_whitelist": {
            "type": "list",
            "allow_null": True,
            "default": None,
            "label": "Symbol Whitelist",
            "description": "Symbols allowed to execute from incoming signals.",
        },
        "default_quantity": {
            "type": "int",
            "default": 1,
            "min": 1,
            "label": "Default Quantity",
            "description": "Quantity used when incoming signals omit size.",
        },
        "allowed_actions": {
            "type": "list",
            "allow_null": True,
            "default": ["BUY", "SELL", "CLOSE"],
            "label": "Allowed Actions",
            "description": "Allowed actions from incoming signals.",
        },
        "max_slippage_bps": {
            "type": "float",
            "default": 0.0,
            "min": 0.0,
            "label": "Max Slippage (bps)",
            "description": "Reject signals that exceed the slippage threshold (bps).",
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
        action = self._resolve_action(payload)
        symbol = self._resolve_symbol(payload)
        quantity = self._resolve_quantity(payload)
        slippage_bps = self._resolve_slippage(payload)
        metadata = self._build_metadata(payload)

        if not symbol:
            await self._record_rejection(
                payload,
                reason="missing_symbol",
                metadata=metadata,
            )
            return

        whitelist = set(self._normalise_token_list(self.symbol_whitelist))
        if whitelist and symbol not in whitelist:
            await self._record_rejection(
                payload,
                reason="symbol_not_allowed",
                metadata={**metadata, "symbol": symbol},
            )
            return

        if not action:
            await self._record_rejection(
                payload,
                reason="missing_action",
                metadata={**metadata, "symbol": symbol},
            )
            return

        allowed = set(self._normalise_token_list(self.allowed_actions))
        if allowed and action not in allowed:
            await self._record_rejection(
                payload,
                reason="action_not_allowed",
                metadata={**metadata, "symbol": symbol, "action": action},
            )
            return

        if (
            slippage_bps is not None
            and self.max_slippage_bps
            and slippage_bps > float(self.max_slippage_bps)
        ):
            await self._record_rejection(
                payload,
                reason="slippage_exceeded",
                metadata={
                    **metadata,
                    "symbol": symbol,
                    "action": action,
                    "slippage_bps": slippage_bps,
                },
            )
            return

        if quantity <= 0:
            await self._record_rejection(
                payload,
                reason="invalid_quantity",
                metadata={**metadata, "symbol": symbol, "action": action},
            )
            return

        side = self._action_to_side(action)
        reason = self._resolve_reason(payload, action)
        metadata.update(
            {
                "symbol": symbol,
                "action": action,
                "slippage_bps": slippage_bps,
            }
        )
        if action == "CLOSE":
            metadata["close_position"] = True

        signal = StrategySignal(
            side=side,
            quantity=quantity,
            reason=reason,
            metadata=metadata,
        )
        accepted = self.produce_signal(signal, is_exit_like=(action == "CLOSE"))
        if accepted:
            self.logger.info(
                "News signal accepted and queued",
                extra={
                    "symbol": symbol,
                    "action": action,
                    "quantity": quantity,
                    "reason": reason
                }
            )
        else:
            await self._record_rejection(
                payload,
                reason="signal_guard_blocked",
                metadata=metadata,
            )

    def _resolve_action(self, payload: Mapping[str, Any]) -> str | None:
        for key in ("action", "side", "signal", "trade_action"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                token = value.strip().upper()
                if token in {"LONG"}:
                    return "BUY"
                if token in {"SHORT"}:
                    return "SELL"
                if token in {"BUY", "SELL", "CLOSE"}:
                    return token
        return None

    def _resolve_symbol(self, payload: Mapping[str, Any]) -> str | None:
        for key in ("symbol", "ticker", "instrument"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
        symbol = getattr(self, "symbol", None)
        if isinstance(symbol, str) and symbol.strip():
            return symbol.strip().upper()
        return None

    def _resolve_quantity(self, payload: Mapping[str, Any]) -> int:
        for key in ("quantity", "qty", "size"):
            if key in payload:
                return self._normalise_order_quantity(payload.get(key))
        return self._normalise_order_quantity(getattr(self, "default_quantity", 0))

    def _resolve_slippage(self, payload: Mapping[str, Any]) -> float | None:
        for key in ("slippage_bps", "slippage"):
            value = payload.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return None

    def _resolve_reason(self, payload: Mapping[str, Any], action: str) -> str:
        reason = payload.get("reason") or payload.get("title") or payload.get("headline")
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
        return f"news_signal_{action.lower()}"

    def _action_to_side(self, action: str) -> str:
        if action == "SELL":
            return OrderSide.SELL.value
        return OrderSide.BUY.value

    def _build_metadata(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        metadata = dict(payload)
        metadata.setdefault("signal_source", "news_service")
        metadata.setdefault("signal_type", "news_signal")
        return metadata

    async def _record_rejection(
        self,
        payload: Mapping[str, Any],
        *,
        reason: str,
        metadata: Mapping[str, Any],
    ) -> None:
        repository = getattr(self, "feedback_repository", None)
        if repository is None:
            return
        side = payload.get("side") or payload.get("action")
        if isinstance(side, str) and side.strip():
            side_value = side.strip().upper()
        else:
            side_value = None
        symbol = metadata.get("symbol")
        if not isinstance(symbol, str):
            symbol = None
        try:
            await repository.record_signal(
                strategy_id=(
                    self.identifier if isinstance(self.identifier, int) else None
                ),
                strategy_name=self.name,
                order_id=None,
                symbol=symbol,
                side=side_value,
                model_version=None,
                prediction_probability=None,
                policy_score=None,
                news_confidence=None,
                signal_payload={
                    **dict(metadata),
                    "execution_status": "rejected",
                    "execution_reason": reason,
                },
                signal_timestamp=None,
            )
        except Exception:
            self.logger.debug("Failed to record rejection for %s", self.name, exc_info=True)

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
