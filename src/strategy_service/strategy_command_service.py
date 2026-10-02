"""Strategy intent/command execution service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from ati_shared_sdk.common.strategy.base import BaseStrategy, StrategyManager
from src.strategy.orders_client import StrategyOrderExecutor
from src.strategy.runner import StrategyRunner
from ati_shared_sdk.common.strategy_types import normalize_strategy_identifier

try:  # pragma: no cover - optional typing dependency
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover
    PubSubChannel = Any  # type: ignore[misc, assignment]

__all__ = ["StrategyCommandService", "StrategyCommandResult"]


@dataclass(slots=True)
class StrategyCommandResult:
    command_id: str
    applied: bool
    strategy_id: int | str | None
    strategy_name: str
    intent: str
    details: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "applied": self.applied,
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "intent": self.intent,
            "details": dict(self.details),
        }


class StrategyCommandService:
    """Executes runtime intent commands for strategy instances."""

    def __init__(
        self,
        *,
        manager: StrategyManager,
        runner: StrategyRunner | None,
        order_executor: StrategyOrderExecutor | None,
        publisher: PubSubChannel | None,
        intent_channel: str = "strategy.intent",
        audit_channel: str = "strategy.audit",
        enabled: bool = True,
    ) -> None:
        self._manager = manager
        self._runner = runner
        self._order_executor = order_executor
        self._publisher = publisher
        self._intent_channel = intent_channel
        self._audit_channel = audit_channel
        self._enabled = bool(enabled)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    async def execute(
        self,
        *,
        strategy: BaseStrategy,
        intent: str,
        params: Mapping[str, Any] | None = None,
        actor: Mapping[str, Any] | None = None,
        command_id: str | None = None,
    ) -> StrategyCommandResult:
        command = str(intent or "").strip().upper()
        command_id = command_id or f"cmd-{uuid4().hex[:16]}"
        args = dict(params or {})
        details: dict[str, Any] = {}
        applied = False

        if not self._enabled:
            details["reason"] = "intent_disabled"
        elif command == "FLATTEN":
            applied, details = await self._execute_flatten(
                strategy=strategy,
                params=args,
                command_id=command_id,
            )
        else:
            applied, details = self._execute_guardrail_intent(
                strategy=strategy,
                intent=command,
                params=args,
            )

        strategy_id = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        payload = {
            "event": "strategy.intent.command",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "command_id": command_id,
            "strategy_id": strategy_id,
            "strategy_name": strategy.name,
            "intent": command,
            "params": args,
            "actor": dict(actor or {}),
            "applied": applied,
            "details": details,
        }
        await self._publish(self._intent_channel, payload)
        await self._publish(self._audit_channel, payload)
        return StrategyCommandResult(
            command_id=command_id,
            applied=applied,
            strategy_id=strategy_id,
            strategy_name=strategy.name,
            intent=command,
            details=details,
        )

    def _execute_guardrail_intent(
        self,
        *,
        strategy: BaseStrategy,
        intent: str,
        params: Mapping[str, Any],
    ) -> tuple[bool, dict[str, Any]]:
        runner = self._runner
        if runner is None:
            return False, {"reason": "runner_unavailable"}
        result = runner.apply_intent(strategy, intent=intent, payload=params)
        return bool(result.get("applied")), dict(result)

    async def _execute_flatten(
        self,
        *,
        strategy: BaseStrategy,
        params: Mapping[str, Any],
        command_id: str,
    ) -> tuple[bool, dict[str, Any]]:
        executor = self._order_executor
        if executor is None:
            return False, {"reason": "order_executor_unavailable"}
        position = await self._resolve_position(strategy)
        if abs(position) <= 1e-9:
            if self._runner is not None:
                self._runner.apply_intent(
                    strategy,
                    intent="LOCKOUT",
                    payload={
                        "cooldown_seconds": params.get("cooldown_seconds"),
                        "reason": "intent_flatten_no_position",
                    },
                )
            return True, {"reason": "already_flat"}
        side = "SELL" if position > 0 else "BUY"
        symbol = getattr(strategy, "symbol", None)
        if not isinstance(symbol, str) or not symbol.strip():
            return False, {"reason": "symbol_missing"}
        order = {
            "symbol": symbol.strip().upper(),
            "side": side,
            "quantity": abs(float(position)),
            "type": "MARKET",
            "reduce_only": True,
            "close_position": True,
            "command_id": command_id,
            "reason": "intent_flatten",
            "metadata": {
                "close_position": True,
                "intent": "FLATTEN",
                "command_id": command_id,
            },
        }
        await executor.handle_orders(strategy, [order])
        if self._runner is not None:
            self._runner.apply_intent(
                strategy,
                intent="LOCKOUT",
                payload={
                    "cooldown_seconds": params.get("cooldown_seconds"),
                    "reason": "intent_flatten",
                },
            )
        return True, {"reason": "flatten_submitted", "side": side, "quantity": abs(float(position))}

    @staticmethod
    async def _resolve_position(strategy: BaseStrategy) -> float:
        resolver = getattr(strategy, "_resolve_position_state", None)
        if callable(resolver):
            try:
                resolved_position, _ = resolver()
                if resolved_position is not None:
                    return float(resolved_position)
            except Exception:
                pass

        current_position = getattr(strategy, "current_position", None)
        if callable(current_position):
            try:
                result = current_position()
                if hasattr(result, "__await__"):
                    result = await result
                return float(result or 0.0)
            except Exception:
                pass

        position = getattr(strategy, "_position", 0.0)
        try:
            return float(position or 0.0)
        except (TypeError, ValueError):
            return 0.0

    async def _publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        try:
            await publisher.publish(channel, dict(payload))
        except Exception:
            return
