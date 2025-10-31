"""Per-strategy risk supervision helpers mirroring the demo manager."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Mapping, Protocol, Sequence

from src.strategy.types import StrategyIdentifier, normalize_strategy_identifier

from ..orders.models import OrderSide

ACCOUNT_POSITION_UNAVAILABLE_CODE = "account_position_unavailable"
ACCOUNT_POSITION_UNAVAILABLE_MESSAGE = (
    "Account position unavailable for {symbol}; order rejected"
)


__all__ = [
    "ACCOUNT_POSITION_UNAVAILABLE_CODE",
    "ACCOUNT_POSITION_UNAVAILABLE_MESSAGE",
    "StrategyRiskConfig",
    "StrategyOrderRequest",
    "StrategyRiskEvaluationResult",
    "StrategyRiskDecision",
    "StrategyViolation",
    "StrategyRiskManager",
    "StopHandler",
]


class StopHandler(Protocol):  # pragma: no cover - typing helper
    async def trigger_stop(
        self, strategy_id: StrategyIdentifier, symbol: str, reason: str
    ) -> None:  # noqa: D401
        """Trigger a protective stop for the supplied strategy."""


@dataclass(slots=True)
class StrategyRiskConfig:
    """Configuration applied to a single strategy instance."""

    strategy_id: StrategyIdentifier
    max_position: float | None = None
    max_trade_quantity: float | None = None
    max_unrealized_loss: float | None = None
    allow_add_ons: bool = True
    stop_timeout: float | None = None  # maximum loss duration in seconds before forcing a stop
    stop_reason: str = "scheduled_stop_timeout"


@dataclass(slots=True)
class StrategyOrderRequest:
    """Order level information required for risk checks."""

    symbol: str
    side: OrderSide
    quantity: float
    current_position: float = 0.0
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    floating_loss: float | None = None
    loss_duration: float | None = None
    position_source: str | None = None


@dataclass(slots=True)
class StrategyViolation:
    """Individual rule violation returned to callers."""

    code: str
    message: str


@dataclass(slots=True)
class StrategyRiskEvaluationResult:
    """Structured details describing a single risk check."""

    code: str
    passed: bool
    message: str
    current_value: float | None = None
    threshold: float | None = None
    details: Mapping[str, Any] | None = None


@dataclass(slots=True)
class StrategyRiskDecision:
    """Outcome of evaluating a strategy order request."""

    permitted: bool
    violations: Sequence[StrategyViolation] = field(default_factory=tuple)
    evaluations: Sequence[StrategyRiskEvaluationResult] = field(default_factory=tuple)
    config_snapshot: Mapping[str, Any] | None = None

    @property
    def reason(self) -> str | None:
        if not self.violations:
            return None
        return "; ".join(violation.message for violation in self.violations)


@dataclass(slots=True)
class _StrategyState:
    """Mutable runtime state tracked for stop monitoring."""

    symbol: str | None = None
    net_position: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    loss_duration: float = 0.0
    last_update: datetime | None = None
    stop_task: asyncio.Task[None] | None = None
    loss_stop_requested: bool = False
    duration_stop_requested: bool = False
    position_stop_requested: bool = False
    loss_breach_started_at: datetime | None = None
    last_unrealized_pnl: float = 0.0
    suspended: bool = False

    def cancel_stop(self) -> None:
        task = self.stop_task
        if task is not None and not task.done():
            task.cancel()
        self.stop_task = None


_LOGGER = logging.getLogger(__name__)


class StrategyRiskManager:
    """Lightweight strategy risk supervisor matching the demo capabilities."""

    def __init__(self) -> None:
        self._configs: dict[StrategyIdentifier, StrategyRiskConfig] = {}
        self._state: dict[StrategyIdentifier, _StrategyState] = {}
        self._stop_handler: StopHandler | None = None
        self._lock = asyncio.Lock()

    def register_strategy(self, config: StrategyRiskConfig) -> None:
        """Register or update the configuration for a strategy."""

        key = self._normalise_id(config.strategy_id)
        config.strategy_id = key
        self._configs[key] = config
        if key not in self._state:
            self._state[key] = _StrategyState()

    def unregister_strategy(self, strategy_id: StrategyIdentifier) -> None:
        """Remove the configuration for ``strategy_id`` if it exists."""

        key = self._normalise_id(strategy_id)
        self._configs.pop(key, None)
        state = self._state.pop(key, None)
        if state is not None:
            state.cancel_stop()

    def configure_strategies(self, configs: Sequence[StrategyRiskConfig]) -> None:
        """Replace all configured strategies with ``configs``."""

        normalised = []
        for config in configs:
            key = self._normalise_id(config.strategy_id)
            config.strategy_id = key
            normalised.append(config)
        self._configs = {config.strategy_id: config for config in normalised}
        for strategy_id in self._state.keys() - self._configs.keys():
            self._state[strategy_id].cancel_stop()
            self._state.pop(strategy_id, None)
        for strategy_id in self._configs.keys() - self._state.keys():
            self._state[strategy_id] = _StrategyState()

    def set_stop_handler(self, handler: StopHandler | None) -> None:
        """Inject the async handler used for scheduled protective stops."""

        self._stop_handler = handler

    def inherit_strategy(
        self,
        child_strategy_id: StrategyIdentifier,
        parent_strategy_id: StrategyIdentifier,
    ) -> StrategyRiskConfig | None:
        """Clone ``parent_strategy_id`` configuration for ``child_strategy_id``."""

        parent_key = self._normalise_id(parent_strategy_id)
        parent_config = self._configs.get(parent_key)
        if parent_config is None:
            return None
        child_key = self._normalise_id(child_strategy_id)
        cloned = replace(parent_config, strategy_id=child_key)
        self.register_strategy(cloned)
        return cloned

    async def suspend_strategy(self, strategy_id: StrategyIdentifier) -> None:
        """Temporarily disable automated stop handling for ``strategy_id``."""

        key = self._normalise_id(strategy_id)
        async with self._lock:
            state = self._state.setdefault(key, _StrategyState())
            if not state.suspended:
                state.suspended = True
                self._reset_loss_state(state)

    async def resume_strategy(self, strategy_id: StrategyIdentifier) -> None:
        """Re-enable automated stop handling for ``strategy_id``."""

        key = self._normalise_id(strategy_id)
        async with self._lock:
            state = self._state.setdefault(key, _StrategyState())
            state.suspended = False

    def assess_order(
        self, strategy_id: StrategyIdentifier, request: StrategyOrderRequest
    ) -> StrategyRiskDecision:
        """Validate an order request against per-strategy limits."""

        key = self._normalise_id(strategy_id)
        config = self._configs.get(key)

        config_snapshot: Mapping[str, Any] | None = None
        if config is not None:
            config_snapshot = {
                "strategy_id": config.strategy_id,
                "max_position": config.max_position,
                "max_trade_quantity": config.max_trade_quantity,
                "max_unrealized_loss": config.max_unrealized_loss,
                "allow_add_ons": config.allow_add_ons,
                "stop_timeout": config.stop_timeout,
                "stop_reason": config.stop_reason,
            }

        violations: list[StrategyViolation] = []
        evaluations: list[StrategyRiskEvaluationResult] = []
        state = self._state.setdefault(key, _StrategyState())
        state.symbol = request.symbol
        try:
            state.net_position = float(request.current_position)
        except (TypeError, ValueError):
            pass
        if request.realized_pnl is not None:
            try:
                state.realized_pnl = float(request.realized_pnl)
            except (TypeError, ValueError):
                pass
        tolerance = 1e-9

        quantity = max(float(request.quantity), 0.0)

        if request.position_source == "unavailable":
            message = ACCOUNT_POSITION_UNAVAILABLE_MESSAGE.format(symbol=request.symbol)
            evaluations.append(
                StrategyRiskEvaluationResult(
                    code=ACCOUNT_POSITION_UNAVAILABLE_CODE,
                    passed=False,
                    message=message,
                    details={
                        "symbol": request.symbol,
                        "quantity": quantity,
                        "position_source": request.position_source,
                    },
                )
            )
            violations.append(
                StrategyViolation(
                    code=ACCOUNT_POSITION_UNAVAILABLE_CODE,
                    message=message,
                )
            )
            return StrategyRiskDecision(
                permitted=False,
                violations=tuple(violations),
                evaluations=tuple(evaluations),
                config_snapshot=config_snapshot,
            )

        if config is None:
            return StrategyRiskDecision(permitted=True)

        if quantity <= 0.0:
            return StrategyRiskDecision(
                permitted=True,
                evaluations=tuple(evaluations),
                config_snapshot=config_snapshot,
            )

        if config.max_trade_quantity is not None:
            limit = float(config.max_trade_quantity)
            passed = quantity <= limit + tolerance
            message = (
                f"Order quantity {quantity:.4f} within max trade quantity {limit:.4f}"
                if passed
                else f"Order quantity {quantity:.4f} exceeds trade limit {limit:.4f}"
            )
            evaluations.append(
                StrategyRiskEvaluationResult(
                    code="max_trade_quantity",
                    passed=passed,
                    message=message,
                    current_value=quantity,
                    threshold=limit,
                    details={"quantity": quantity, "limit": limit},
                )
            )
            if not passed:
                violations.append(StrategyViolation(code="max_trade_quantity", message=message))

        projected = request.current_position
        if request.side is OrderSide.BUY:
            projected += quantity
        else:
            projected -= quantity

        if config.max_position is not None:
            limit = float(config.max_position)
            projected_abs = abs(projected)
            passed = projected_abs <= limit + tolerance
            message = (
                f"Projected position {projected:.4f} within limit {limit:.4f}"
                if passed
                else f"Projected position {projected:.4f} exceeds limit {limit:.4f}"
            )
            evaluations.append(
                StrategyRiskEvaluationResult(
                    code="max_position",
                    passed=passed,
                    message=message,
                    current_value=projected_abs,
                    threshold=limit,
                    details={
                        "projected_position": projected,
                        "current_position": request.current_position,
                        "position_source": request.position_source,
                    },
                )
            )
            if not passed:
                violations.append(StrategyViolation(code="max_position", message=message))

        current_position = float(request.current_position)
        same_direction = False
        if current_position > 0 and request.side is OrderSide.BUY:
            same_direction = True
        elif current_position < 0 and request.side is OrderSide.SELL:
            same_direction = True
        projected_abs = abs(projected)
        current_abs = abs(current_position)
        add_on_guard_active = not config.allow_add_ons
        add_on_passed = True
        add_on_message: str
        if add_on_guard_active and current_position != 0.0 and same_direction:
            if projected_abs > current_abs + tolerance:
                add_on_passed = False
                add_on_message = "Add-on orders are disabled while position is open"
                violations.append(
                    StrategyViolation(code="add_on_blocked", message=add_on_message)
                )
            else:
                add_on_message = (
                    "Add-on guard active; order does not increase existing exposure"
                )
        elif add_on_guard_active:
            add_on_message = "Add-on guard active but no existing position"
        else:
            add_on_message = "Add-on guard disabled; additional exposure permitted"
        evaluations.append(
            StrategyRiskEvaluationResult(
                code="add_on_guard",
                passed=add_on_passed,
                message=add_on_message,
                current_value=projected_abs if add_on_guard_active else None,
                threshold=current_abs if add_on_guard_active else None,
                details={
                    "allow_add_ons": config.allow_add_ons,
                    "current_position": current_position,
                    "projected_position": projected,
                    "same_direction": same_direction,
                    "position_source": request.position_source,
                },
            )
        )

        loss_duration: float | None = None
        if request.loss_duration is not None:
            try:
                loss_duration = max(float(request.loss_duration), 0.0)
            except (TypeError, ValueError):
                loss_duration = None
        if loss_duration is None:
            try:
                if state.loss_duration:
                    loss_duration = max(float(state.loss_duration), 0.0)
            except (TypeError, ValueError):
                loss_duration = None
        if loss_duration is None and state.loss_breach_started_at is not None:
            now = datetime.now(timezone.utc)
            loss_duration = max(
                (now - state.loss_breach_started_at).total_seconds(),
                0.0,
            )
        if loss_duration is not None:
            state.loss_duration = loss_duration

        breach = False
        unrealized_value = 0.0

        max_loss = config.max_unrealized_loss
        if max_loss is not None:
            unrealized_value = 0.0
            candidate_value: float | None = None
            for candidate in (
                request.unrealized_pnl,
                request.floating_loss,
                state.unrealized_pnl,
            ):
                if candidate is None:
                    continue
                try:
                    candidate_value = float(candidate)
                except (TypeError, ValueError):
                    continue
                else:
                    break
            if candidate_value is not None:
                unrealized_value = candidate_value

            unrealized_loss = min(unrealized_value, 0.0)

            limit = -abs(max_loss)
            breach = unrealized_loss <= limit - tolerance
            block_new_exposure = False

            if state is not None:
                state.unrealized_pnl = unrealized_value

            if breach:
                block_new_exposure = True
                if projected_abs > current_abs + tolerance:
                    message = (
                        f"Unrealized loss {unrealized_loss:.2f} breaches unrealized loss limit {limit:.2f}"
                    )
                    violations.append(
                        StrategyViolation(code="max_unrealized_loss", message=message)
                    )
                    loss_passed = False
                else:
                    message = (
                        "Unrealized loss breach active; order does not increase exposure"
                    )
                    loss_passed = True
            else:
                message = (
                    f"Unrealized loss {unrealized_loss:.2f} within unrealized loss limit {limit:.2f}"
                )
                loss_passed = True

            evaluations.append(
                StrategyRiskEvaluationResult(
                    code="max_unrealized_loss",
                    passed=loss_passed,
                    message=message,
                    current_value=unrealized_loss,
                    threshold=limit,
                    details={
                        "realized_pnl": request.realized_pnl,
                        "unrealized_pnl": request.unrealized_pnl,
                        "unrealized_loss": unrealized_loss,
                        "loss_duration": loss_duration,
                        "block_new_exposure": block_new_exposure,
                        "breached": breach,
                        "current_position_abs": current_abs,
                        "projected_position_abs": projected_abs,
                    },
                )
            )

            if (
                breach
                and state is not None
                and abs(current_position) >= tolerance
                and request.symbol
            ):
                if state.loss_breach_started_at is None:
                    state.loss_breach_started_at = datetime.now(timezone.utc)
                state.loss_stop_requested = False
                self._request_loss_stop_from_assessment(
                    key,
                    config,
                    symbol=request.symbol,
                    net_position=current_position,
                    unrealized_pnl=unrealized_value,
                    realized_pnl=request.realized_pnl,
                    loss_duration_hint=loss_duration,
                )

        duration_limit = config.stop_timeout
        duration_violated = False
        if duration_limit is not None and duration_limit > 0:
            duration_seconds = float(duration_limit)
            duration_value = loss_duration
            duration_passed = True
            if duration_value is None:
                duration_message = (
                    "Loss duration unavailable; cannot evaluate loss duration limit"
                )
            else:
                if duration_value >= duration_seconds - tolerance:
                    duration_violated = True
                    if projected_abs > current_abs + tolerance:
                        duration_message = (
                            f"Loss duration {duration_value:.2f}s exceeds loss duration limit {duration_seconds:.2f}s"
                        )
                        violations.append(
                            StrategyViolation(code="loss_duration", message=duration_message)
                        )
                        duration_passed = False
                    else:
                        duration_message = (
                            f"Loss duration {duration_value:.2f}s exceeds loss duration limit {duration_seconds:.2f}s; order does not increase exposure"
                        )
                else:
                    duration_message = (
                        f"Loss duration {duration_value:.2f}s within loss duration limit {duration_seconds:.2f}s"
                    )

            evaluations.append(
                StrategyRiskEvaluationResult(
                    code="loss_duration",
                    passed=duration_passed,
                    message=duration_message,
                    current_value=duration_value,
                    threshold=duration_seconds,
                    details={
                        "loss_duration": duration_value,
                        "limit_seconds": duration_seconds,
                        "breached": duration_violated,
                        "current_position_abs": current_abs,
                        "projected_position_abs": projected_abs,
                    },
                )
            )

            if (
                duration_violated
                and state is not None
                and abs(current_position) >= tolerance
                and request.symbol
            ):
                self._request_duration_stop_from_assessment(
                    key,
                    config,
                    symbol=request.symbol,
                    net_position=current_position,
                    loss_duration=duration_value,
                )

        permitted = not violations
        return StrategyRiskDecision(
            permitted=permitted,
            violations=tuple(violations),
            evaluations=tuple(evaluations),
            config_snapshot=config_snapshot,
        )

    async def record_execution(
        self,
        strategy_id: StrategyIdentifier,
        *,
        symbol: str,
        net_position: float,
        realized_pnl: float | None = None,
        unrealized_pnl: float | None = None,
        loss_duration: float | None = None,
    ) -> None:
        """Record the latest strategy position snapshot and manage scheduled stops."""

        key = self._normalise_id(strategy_id)
        config = self._configs.get(key)
        if config is None:
            return None

        trigger: tuple[StopHandler, StrategyIdentifier, str, str] | None = None

        async with self._lock:
            state = self._state.setdefault(key, _StrategyState())
            state.symbol = symbol
            state.net_position = float(net_position)
            if realized_pnl is not None:
                state.realized_pnl = float(realized_pnl)
            if unrealized_pnl is not None:
                state.unrealized_pnl = float(unrealized_pnl)
            state.last_update = datetime.now(timezone.utc)
            state.last_unrealized_pnl = state.unrealized_pnl
            state.loss_duration = max(float(loss_duration or 0.0), 0.0)

            handler = self._stop_handler

            if state.suspended:
                self._reset_loss_state(state)
                return None

            # Temporarily disable auto close requests when the max position limit is breached.
            state.position_stop_requested = False
            max_position = config.max_position
            if max_position is not None and abs(state.net_position) > abs(max_position) + 1e-9:
                # Previously a stop handler trigger was scheduled here. Keep the branch in
                # place so we can re-enable the behaviour without rediscovering the touchpoint.
                pass

            if abs(state.net_position) < 1e-9:
                state.position_stop_requested = False
                state.loss_duration = 0.0
                self._reset_loss_state(state)
                return None

            max_loss = config.max_unrealized_loss
            if max_loss is not None:
                combined_loss = state.unrealized_pnl + (state.realized_pnl or 0.0)
                if combined_loss <= -abs(max_loss) - 1e-9:
                    loss_trigger = self._schedule_loss_stop_locked(
                        key,
                        config,
                        state,
                        symbol=symbol,
                        now=datetime.now(timezone.utc),
                        loss_duration_hint=loss_duration,
                    )
                    if loss_trigger is not None:
                        trigger = trigger or loss_trigger
                else:
                    self._reset_loss_state(state)
            else:
                state.cancel_stop()
                state.loss_stop_requested = False
                state.loss_breach_started_at = None

            duration_limit = config.stop_timeout
            if duration_limit is not None and duration_limit > 0:
                if (
                    state.loss_duration >= duration_limit - 1e-9
                    and abs(state.net_position) >= 1e-9
                ):
                    if (
                        handler is not None
                        and symbol
                        and not state.duration_stop_requested
                    ):
                        state.duration_stop_requested = True
                        trigger = trigger or (handler, key, symbol, "loss_duration_breach")
                else:
                    state.duration_stop_requested = False
            else:
                state.duration_stop_requested = False

        if trigger is not None:
            handler, strategy_key, stop_symbol, reason = trigger
            await self._trigger_stop_safely(handler, strategy_key, stop_symbol, reason)

    def _request_loss_stop_from_assessment(
        self,
        strategy_id: StrategyIdentifier,
        config: StrategyRiskConfig,
        *,
        symbol: str,
        net_position: float,
        unrealized_pnl: float,
        realized_pnl: float | None,
        loss_duration_hint: float | None,
    ) -> None:
        key = self._normalise_id(strategy_id)
        state = self._state.get(key)
        if state is not None and state.suspended:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        loop.create_task(
            self._schedule_loss_stop_from_assessment(
                key,
                config,
                symbol=symbol,
                net_position=net_position,
                unrealized_pnl=unrealized_pnl,
                realized_pnl=realized_pnl,
                loss_duration_hint=loss_duration_hint,
            )
        )

    async def _schedule_loss_stop_from_assessment(
        self,
        strategy_id: StrategyIdentifier,
        config: StrategyRiskConfig,
        *,
        symbol: str,
        net_position: float,
        unrealized_pnl: float,
        realized_pnl: float | None,
        loss_duration_hint: float | None,
    ) -> None:
        trigger: tuple[StopHandler, StrategyIdentifier, str, str] | None = None
        now = datetime.now(timezone.utc)

        async with self._lock:
            state = self._state.setdefault(strategy_id, _StrategyState())
            state.symbol = symbol
            try:
                state.net_position = float(net_position)
            except (TypeError, ValueError):
                pass
            try:
                state.unrealized_pnl = float(unrealized_pnl)
            except (TypeError, ValueError):
                pass
            if realized_pnl is not None:
                try:
                    state.realized_pnl = float(realized_pnl)
                except (TypeError, ValueError):
                    pass
            state.last_unrealized_pnl = state.unrealized_pnl
            state.last_update = now

            if state.suspended:
                self._reset_loss_state(state)
                return

            trigger = self._schedule_loss_stop_locked(
                strategy_id,
                config,
                state,
                symbol=symbol,
                now=now,
                loss_duration_hint=loss_duration_hint,
            )

        if trigger is not None:
            handler, strategy_key, stop_symbol, reason = trigger
            await self._trigger_stop_safely(handler, strategy_key, stop_symbol, reason)

    def _request_duration_stop_from_assessment(
        self,
        strategy_id: StrategyIdentifier,
        config: StrategyRiskConfig,
        *,
        symbol: str,
        net_position: float,
        loss_duration: float | None,
    ) -> None:
        key = self._normalise_id(strategy_id)
        state = self._state.get(key)
        if state is not None and state.suspended:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        loop.create_task(
            self._schedule_duration_stop(
                key,
                config,
                symbol=symbol,
                net_position=net_position,
                loss_duration=loss_duration,
            )
        )

    async def _schedule_duration_stop(
        self,
        strategy_id: StrategyIdentifier,
        config: StrategyRiskConfig,
        *,
        symbol: str,
        net_position: float,
        loss_duration: float | None,
    ) -> None:
        trigger: tuple[StopHandler, StrategyIdentifier, str, str] | None = None

        async with self._lock:
            state = self._state.setdefault(strategy_id, _StrategyState())
            state.symbol = symbol
            try:
                state.net_position = float(net_position)
            except (TypeError, ValueError):
                pass
            if loss_duration is not None:
                try:
                    state.loss_duration = max(float(loss_duration), 0.0)
                except (TypeError, ValueError):
                    pass

            if state.suspended:
                self._reset_loss_state(state)
                return

            handler = self._stop_handler
            if (
                handler is not None
                and symbol
                and abs(state.net_position) >= 1e-9
            ):
                if not state.duration_stop_requested:
                    state.duration_stop_requested = True
                    trigger = (handler, strategy_id, symbol, "loss_duration_breach")
            else:
                state.duration_stop_requested = False

        if trigger is not None:
            handler, strategy_key, stop_symbol, reason = trigger
            await self._trigger_stop_safely(handler, strategy_key, stop_symbol, reason)

    async def _trigger_stop_safely(
        self,
        handler: StopHandler,
        strategy_id: StrategyIdentifier,
        symbol: str,
        reason: str,
    ) -> None:
        try:
            await handler.trigger_stop(strategy_id, symbol, reason)
        except Exception:  # pragma: no cover - defensive
            _LOGGER.exception(
                "Stop handler failed for strategy %s (%s)", strategy_id, reason
            )

    def _schedule_loss_stop_locked(
        self,
        strategy_id: StrategyIdentifier,
        config: StrategyRiskConfig,
        state: _StrategyState,
        *,
        symbol: str,
        now: datetime,
        loss_duration_hint: float | None,
    ) -> tuple[StopHandler, StrategyIdentifier, str, str] | None:
        handler = self._stop_handler

        if state.suspended:
            self._reset_loss_state(state)
            return None

        if loss_duration_hint is not None:
            try:
                state.loss_duration = max(float(loss_duration_hint), 0.0)
            except (TypeError, ValueError):
                pass

        if state.loss_breach_started_at is None:
            state.loss_breach_started_at = now

        if abs(state.net_position) < 1e-9 or handler is None or not symbol:
            state.cancel_stop()
            state.loss_stop_requested = False
            return None

        state.cancel_stop()
        if not state.loss_stop_requested:
            state.loss_stop_requested = True
            state.last_unrealized_pnl = state.unrealized_pnl
            return (handler, strategy_id, symbol, "loss_breach")
        return None

    @staticmethod
    def _reset_loss_state(state: _StrategyState) -> None:
        state.cancel_stop()
        state.loss_stop_requested = False
        state.duration_stop_requested = False
        state.loss_breach_started_at = None

    def current_state(
        self, strategy_id: StrategyIdentifier
    ) -> Mapping[str, object] | None:
        """Return a serialisable snapshot of the tracked state for observability."""

        key = self._normalise_id(strategy_id)
        state = self._state.get(key)
        if state is None:
            return None
        return {
            "strategy_id": key,
            "symbol": state.symbol,
            "net_position": state.net_position,
            "realized_pnl": state.realized_pnl,
            "unrealized_pnl": state.unrealized_pnl,
            "loss_duration": state.loss_duration,
            "last_update": state.last_update.isoformat() if state.last_update else None,
            "stop_pending": state.stop_task is not None and not state.stop_task.done(),
            "loss_stop_requested": state.loss_stop_requested,
            "duration_stop_requested": state.duration_stop_requested,
            "loss_breach_started_at": state.loss_breach_started_at.isoformat()
            if state.loss_breach_started_at
            else None,
            "last_unrealized_pnl": state.last_unrealized_pnl,
            "suspended": state.suspended,
        }

    @staticmethod
    def _normalise_id(strategy_id: StrategyIdentifier) -> StrategyIdentifier:
        normalised = normalize_strategy_identifier(strategy_id)
        if normalised is None:
            raise ValueError("strategy identifier cannot be empty")
        return normalised
