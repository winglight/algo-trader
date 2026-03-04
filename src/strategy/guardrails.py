"""Guardrails supervisor for DOM strategy order gating."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from enum import Enum
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .base import BaseStrategy
from .types import StrategyIdentifier, normalize_strategy_identifier

__all__ = [
    "GuardrailState",
    "StrategyGuardrailsConfig",
    "StrategyGuardrails",
]


class GuardrailState(str, Enum):
    IDLE = "IDLE"
    COOLDOWN = "COOLDOWN"
    MANUAL_LOCKOUT = "MANUAL_LOCKOUT"
    SUSPENDED = "SUSPENDED"


@dataclass(slots=True)
class GuardrailRuntimeState:
    state: GuardrailState = GuardrailState.IDLE
    cooldown_until: datetime | None = None
    manual_lock_until: datetime | None = None
    last_reason: str | None = None
    in_position: bool = False
    entry_time: datetime | None = None
    entry_price: float | None = None
    direction: float = 0.0
    position_size: float = 0.0
    tick_size: float = 1.0
    mfe_ticks: float = 0.0
    mae_ticks: float = 0.0
    adaptive_sl_ticks: float | None = None
    adaptive_tp_ticks: float | None = None
    adaptive_seeded: bool = False
    pending_exit_reason: str | None = None
    partial_tp_levels_done: set[int] | None = None
    blocked_reason: str | None = None
    blocked_at: datetime | None = None
    blocked_until: datetime | None = None


@dataclass(slots=True, frozen=True)
class StrategyGuardrailsConfig:
    enabled: bool = True
    dom_enabled: bool = True
    candle_enabled: bool = False
    entry_enabled: bool = True
    entry_timezone: str = "America/New_York"
    allowed_windows: tuple[str, ...] = ("07:00-16:00",)
    min_entry_vol_ticks: float = 0.8
    max_spread_ticks: float = 2.0
    min_total_depth: float = 0.0
    manual_enabled: bool = True
    manual_cooldown_seconds: float = 300.0
    post_exit_cooldown_seconds: float = 30.0
    data_quality_enabled: bool = True
    block_on_data_quality_red: bool = True
    adaptive_sltp_enabled: bool = True
    adaptive_sltp_k_sl: float = 2.0
    adaptive_sltp_min_sl_ticks: float = 4.0
    adaptive_sltp_max_sl_ticks: float = 40.0
    adaptive_rr: float = 2.0
    progress_enabled: bool = True
    progress_min_hold_seconds: float = 120.0
    progress_grace_seconds: float = 30.0
    progress_min_ticks: float = 2.0
    progress_max_hold_seconds: float = 300.0
    partial_tp_enabled: bool = True
    partial_tp_levels_r: tuple[float, ...] = (1.0, 2.0)
    partial_tp_fractions: tuple[float, ...] = (0.5, 0.5)
    manage_position_exits: bool = False


class StrategyGuardrails:
    """Apply shared guardrails before strategy order submission."""

    def __init__(self, config: StrategyGuardrailsConfig | None = None) -> None:
        self._config = config or StrategyGuardrailsConfig()
        self._states: dict[str, GuardrailRuntimeState] = {}
        self._windows_cache: tuple[tuple[dt_time, dt_time], ...] | None = None

    @property
    def config(self) -> StrategyGuardrailsConfig:
        return self._config

    def set_config(self, config: StrategyGuardrailsConfig) -> None:
        self._config = config
        self._windows_cache = None

    def filter_orders(
        self,
        strategy: BaseStrategy,
        event: Mapping[str, Any],
        orders: Sequence[Mapping[str, Any]],
    ) -> list[Mapping[str, Any]]:
        if not self._is_guardrails_enabled_for_strategy(strategy):
            return list(orders)
        now = datetime.now(timezone.utc)
        state = self._state_for(strategy)
        self._refresh_runtime_state(state, now)
        self._sync_position_state(strategy, event, state, now)
        blocked_reason = self._entry_block_reason(event, state, now)
        self._update_block_state(state, blocked_reason, event, now_utc=now)
        filtered: list[Mapping[str, Any]] = []
        has_exit_order = False
        for order in orders:
            if self._is_exit_like(order):
                filtered.append(order)
                has_exit_order = True
                self._apply_post_exit_cooldown(strategy, state, now)
                continue
            if blocked_reason is not None:
                state.last_reason = blocked_reason
                self._log_block(strategy, blocked_reason, event)
                continue
            filtered.append(order)
        if self._config.manage_position_exits and not has_exit_order:
            synthetic_orders = self._build_position_management_orders(
                strategy, event, state, now
            )
            if synthetic_orders:
                filtered.extend(synthetic_orders)
                self._apply_post_exit_cooldown(strategy, state, now)
        return filtered

    def describe_strategy(self, strategy: BaseStrategy) -> Mapping[str, Any] | None:
        if not self._is_guardrails_enabled_for_strategy(strategy):
            return None
        state = self._state_for(strategy)
        now = datetime.now(timezone.utc)
        self._refresh_runtime_state(state, now)

        # Keep window-based blocking state observable even when a strategy does not
        # emit candidate orders for the current loop (for example, due to upstream
        # data issues). This keeps runtime UI guardrail messaging consistent.
        reference_event: Mapping[str, Any] = {"timestamp": now.isoformat()}
        blocked_reason = self._entry_block_reason(reference_event, state, now)
        self._update_block_state(state, blocked_reason, reference_event, now_utc=now)

        blocked_reason = state.blocked_reason
        blocked_until = state.blocked_until
        active = False
        if blocked_reason:
            if blocked_until is None or blocked_until > now:
                active = True
            elif state.blocked_at is not None:
                # Keep non-time-based reasons visible briefly for runtime popup feedback.
                active = (now - state.blocked_at).total_seconds() <= 30.0

        remaining_seconds: float | None = None
        if blocked_until is not None:
            remaining_seconds = max(0.0, (blocked_until - now).total_seconds())
        return {
            "enabled": True,
            "state": state.state.value,
            "is_blocking": active,
            "reason_code": blocked_reason,
            "reason": self._reason_display(blocked_reason),
            "blocked_at": state.blocked_at.isoformat() if state.blocked_at else None,
            "blocked_until": blocked_until.isoformat() if blocked_until else None,
            "remaining_seconds": remaining_seconds,
        }

    def _strategy_family(self, strategy: BaseStrategy) -> str | None:
        data_mode = getattr(strategy, "data_feed_mode", None)
        if not isinstance(data_mode, str):
            return None
        token = data_mode.strip().lower()
        if token == "dom":
            return "dom"
        if token in {"kline", "candle", "bar"} or token.startswith("bar_"):
            return "candle"
        return None

    def _is_guardrails_enabled_for_strategy(self, strategy: BaseStrategy) -> bool:
        if not self._config.enabled:
            return False
        family = self._strategy_family(strategy)
        if family == "dom":
            return bool(self._config.dom_enabled)
        if family == "candle":
            return bool(self._config.candle_enabled)
        return False

    def handle_manual_intervention(self, payload: Mapping[str, Any]) -> None:
        if not (self._config.dom_enabled or self._config.candle_enabled) or not self._config.manual_enabled:
            return
        strategy_identifier = normalize_strategy_identifier(payload.get("strategy_id"))
        strategy_name = payload.get("strategy_name")
        if not isinstance(strategy_name, str):
            strategy_name = None
        symbol_raw = payload.get("symbol")
        symbol = str(symbol_raw).strip().upper() if symbol_raw is not None else None
        now = datetime.now(timezone.utc)
        candidates = self._state_keys(strategy_identifier, strategy_name)
        for key in candidates:
            state = self._states.setdefault(key, GuardrailRuntimeState())
            state.state = GuardrailState.MANUAL_LOCKOUT
            state.last_reason = "manual_intervention"
            state.manual_lock_until = now + timedelta(
                seconds=max(0.0, self._config.manual_cooldown_seconds)
            )
            state.blocked_reason = "manual_lockout"
            state.blocked_at = now
            state.blocked_until = state.manual_lock_until
        if candidates:
            # reset signals only for current runtime strategy instances handled by runner callbacks
            return
        if symbol:
            key = f"symbol:{symbol}"
            state = self._states.setdefault(key, GuardrailRuntimeState())
            state.state = GuardrailState.MANUAL_LOCKOUT
            state.last_reason = "manual_intervention"
            state.manual_lock_until = now + timedelta(
                seconds=max(0.0, self._config.manual_cooldown_seconds)
            )
            state.blocked_reason = "manual_lockout"
            state.blocked_at = now
            state.blocked_until = state.manual_lock_until

    def on_manual_intervention_for_strategy(self, strategy: BaseStrategy, reason: str) -> None:
        if not self._is_guardrails_enabled_for_strategy(strategy) or not self._config.manual_enabled:
            return
        now = datetime.now(timezone.utc)
        state = self._state_for(strategy)
        state.state = GuardrailState.MANUAL_LOCKOUT
        state.last_reason = reason
        state.manual_lock_until = now + timedelta(
            seconds=max(0.0, self._config.manual_cooldown_seconds)
        )
        state.blocked_reason = "manual_lockout"
        state.blocked_at = now
        state.blocked_until = state.manual_lock_until
        self._reset_strategy_signals(strategy, reason)

    def apply_intent(
        self,
        strategy: BaseStrategy,
        *,
        intent: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        command = str(intent or "").strip().upper()
        details = dict(payload or {})
        state = self._state_for(strategy)
        now = datetime.now(timezone.utc)
        self._refresh_runtime_state(state, now)
        if command in {"PAUSE_ENTRY", "PAUSE"}:
            state.state = GuardrailState.SUSPENDED
            state.last_reason = "intent_pause"
            state.blocked_reason = "intent_pause"
            state.blocked_at = now
            state.blocked_until = None
            return {"applied": True, "state": state.state.value, "reason": state.last_reason}
        if command in {"RESUME_ENTRY", "RESUME"}:
            state.state = GuardrailState.IDLE
            state.cooldown_until = None
            state.manual_lock_until = None
            state.last_reason = "intent_resume"
            state.blocked_reason = None
            state.blocked_at = None
            state.blocked_until = None
            return {"applied": True, "state": state.state.value, "reason": state.last_reason}
        if command in {"LOCKOUT", "SET_LOCKOUT"}:
            seconds = _coerce_float(details.get("cooldown_seconds"))
            if seconds is None:
                seconds = self._config.manual_cooldown_seconds
            state.state = GuardrailState.MANUAL_LOCKOUT
            state.manual_lock_until = now + timedelta(seconds=max(0.0, seconds))
            state.last_reason = "intent_lockout"
            state.blocked_reason = "manual_lockout"
            state.blocked_at = now
            state.blocked_until = state.manual_lock_until
            self._reset_strategy_signals(strategy, "intent_lockout")
            return {
                "applied": True,
                "state": state.state.value,
                "reason": state.last_reason,
                "manual_lock_until": state.manual_lock_until.isoformat(),
            }
        if command in {"SET_COOLDOWN", "COOLDOWN"}:
            seconds = _coerce_float(details.get("cooldown_seconds"))
            if seconds is None:
                seconds = self._config.post_exit_cooldown_seconds
            state.state = GuardrailState.COOLDOWN
            state.cooldown_until = now + timedelta(seconds=max(0.0, seconds))
            state.last_reason = "intent_cooldown"
            state.blocked_reason = "cooldown_active"
            state.blocked_at = now
            state.blocked_until = state.cooldown_until
            return {
                "applied": True,
                "state": state.state.value,
                "reason": state.last_reason,
                "cooldown_until": state.cooldown_until.isoformat(),
            }
        if command in {"RESET", "RESET_SIGNALS"}:
            state.state = GuardrailState.IDLE
            state.cooldown_until = None
            state.manual_lock_until = None
            state.last_reason = "intent_reset"
            state.blocked_reason = None
            state.blocked_at = None
            state.blocked_until = None
            self._reset_strategy_signals(strategy, "intent_reset")
            return {"applied": True, "state": state.state.value, "reason": state.last_reason}
        return {"applied": False, "state": state.state.value, "reason": "unsupported_intent"}

    def _state_for(self, strategy: BaseStrategy) -> GuardrailRuntimeState:
        key = self._strategy_key(strategy)
        return self._states.setdefault(key, GuardrailRuntimeState())

    def _strategy_key(self, strategy: BaseStrategy) -> str:
        identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        if identifier is not None:
            return f"id:{identifier}"
        return f"name:{strategy.name}"

    def _state_keys(
        self,
        strategy_identifier: StrategyIdentifier | None,
        strategy_name: str | None,
    ) -> tuple[str, ...]:
        keys: list[str] = []
        if strategy_identifier is not None:
            keys.append(f"id:{strategy_identifier}")
        if strategy_name:
            keys.append(f"name:{strategy_name}")
        return tuple(dict.fromkeys(keys))

    def _refresh_runtime_state(self, state: GuardrailRuntimeState, now: datetime) -> None:
        if state.manual_lock_until is not None and now >= state.manual_lock_until:
            state.manual_lock_until = None
            if state.state == GuardrailState.MANUAL_LOCKOUT:
                state.state = GuardrailState.COOLDOWN
                state.last_reason = "manual_lockout_expired"
        if state.cooldown_until is not None and now >= state.cooldown_until:
            state.cooldown_until = None
            if state.state == GuardrailState.COOLDOWN:
                state.state = GuardrailState.IDLE
                state.last_reason = "cooldown_expired"

    def _sync_position_state(
        self,
        strategy: BaseStrategy,
        event: Mapping[str, Any],
        state: GuardrailRuntimeState,
        now: datetime,
    ) -> None:
        position, entry_price = self._resolve_position_and_entry_price(strategy)
        if abs(position) <= 1e-9:
            state.in_position = False
            state.entry_time = None
            state.entry_price = None
            state.direction = 0.0
            state.position_size = 0.0
            state.mfe_ticks = 0.0
            state.mae_ticks = 0.0
            state.adaptive_sl_ticks = None
            state.adaptive_tp_ticks = None
            state.adaptive_seeded = False
            state.pending_exit_reason = None
            state.partial_tp_levels_done = None
            return
        direction = 1.0 if position > 0 else -1.0
        if not state.in_position or state.direction != direction:
            state.in_position = True
            state.entry_time = now
            state.entry_price = entry_price
            state.direction = direction
            state.position_size = abs(position)
            state.mfe_ticks = 0.0
            state.mae_ticks = 0.0
            state.pending_exit_reason = None
            state.partial_tp_levels_done = set()
            state.tick_size = self._resolve_tick_size(strategy, event)
            state.adaptive_sl_ticks = None
            state.adaptive_tp_ticks = None
            state.adaptive_seeded = False
        else:
            state.position_size = abs(position)
            if state.entry_price is None and entry_price is not None:
                state.entry_price = entry_price
        price = self._resolve_price(event)
        if (
            state.in_position
            and state.entry_price is not None
            and price is not None
            and state.tick_size > 0
        ):
            pnl_ticks = (price - state.entry_price) * state.direction / state.tick_size
            state.mfe_ticks = max(state.mfe_ticks, pnl_ticks)
            state.mae_ticks = min(state.mae_ticks, pnl_ticks)
        if self._config.adaptive_sltp_enabled and not state.adaptive_seeded:
            vol_ticks = _coerce_float(event.get("vol_ticks"))
            if vol_ticks is None:
                vol_ticks = _coerce_float(event.get("volatility_scale"))
            if vol_ticks is not None and vol_ticks > 0:
                sl_ticks = max(
                    self._config.adaptive_sltp_min_sl_ticks,
                    min(
                        self._config.adaptive_sltp_max_sl_ticks,
                        self._config.adaptive_sltp_k_sl * vol_ticks,
                    ),
                )
                state.adaptive_sl_ticks = sl_ticks
                state.adaptive_tp_ticks = max(0.0, self._config.adaptive_rr * sl_ticks)
                state.adaptive_seeded = True

    def _entry_block_reason(
        self,
        event: Mapping[str, Any],
        state: GuardrailRuntimeState,
        now_utc: datetime,
    ) -> str | None:
        if state.state == GuardrailState.MANUAL_LOCKOUT and state.manual_lock_until is not None:
            return "manual_lockout"
        if state.state == GuardrailState.SUSPENDED:
            return "intent_pause"
        if state.state == GuardrailState.COOLDOWN and state.cooldown_until is not None:
            return "cooldown_active"
        if not self._config.entry_enabled:
            return None
        if not self._is_within_allowed_window(event, now_utc):
            return "outside_allowed_window"
        if self._config.data_quality_enabled and self._config.block_on_data_quality_red:
            dq = event.get("data_quality")
            if isinstance(dq, Mapping):
                status = str(dq.get("status") or "").upper()
                if status == "RED":
                    return "data_quality_red"
        vol = _coerce_float(event.get("vol_ticks"))
        if vol is None:
            vol = _coerce_float(event.get("volatility_scale"))
        if vol is not None and vol < max(0.0, self._config.min_entry_vol_ticks):
            return "low_volatility"
        max_spread_ticks = max(0.0, float(self._config.max_spread_ticks))
        if max_spread_ticks > 0.0:
            spread_ticks = self._resolve_spread_ticks(event, state)
            if spread_ticks is not None and spread_ticks > max_spread_ticks:
                return "wide_spread"
        min_total_depth = max(0.0, float(self._config.min_total_depth))
        if min_total_depth > 0.0:
            total_depth = self._resolve_total_depth(event)
            if total_depth is not None and total_depth < min_total_depth:
                return "thin_depth"
        return None

    def _is_within_allowed_window(
        self, event: Mapping[str, Any], now_utc: datetime
    ) -> bool:
        windows = self._parse_allowed_windows()
        if not windows:
            return True
        try:
            tz = ZoneInfo(self._config.entry_timezone)
        except Exception:
            tz = timezone.utc
        timestamp = _parse_timestamp(event.get("timestamp")) or now_utc
        local_time = timestamp.astimezone(tz).time()
        for start, end in windows:
            if start <= end:
                if start <= local_time <= end:
                    return True
            else:
                if local_time >= start or local_time <= end:
                    return True
        return False

    def _build_position_management_orders(
        self,
        strategy: BaseStrategy,
        event: Mapping[str, Any],
        state: GuardrailRuntimeState,
        now: datetime,
    ) -> list[Mapping[str, Any]]:
        if not state.in_position:
            return []
        if state.pending_exit_reason is not None:
            return []
        price = self._resolve_price(event)
        if price is None or state.entry_price is None or state.tick_size <= 0:
            return []
        pnl_ticks = (price - state.entry_price) * state.direction / state.tick_size
        if self._config.adaptive_sltp_enabled:
            sl_ticks = state.adaptive_sl_ticks
            tp_ticks = state.adaptive_tp_ticks
            if sl_ticks is not None and pnl_ticks <= -sl_ticks:
                state.pending_exit_reason = "adaptive_stop_loss"
                return [self._build_exit_order(strategy, state, "dom_guardrails_exit_sl")]
            if tp_ticks is not None and pnl_ticks >= tp_ticks:
                state.pending_exit_reason = "adaptive_take_profit"
                return [self._build_exit_order(strategy, state, "dom_guardrails_exit_tp")]

        partial_orders = self._build_partial_tp_orders(strategy, state, pnl_ticks)
        if partial_orders:
            return partial_orders

        if self._config.progress_enabled and state.entry_time is not None:
            age_seconds = max(0.0, (now - state.entry_time).total_seconds())
            if age_seconds >= max(0.0, self._config.progress_max_hold_seconds):
                state.pending_exit_reason = "max_hold_reached"
                return [self._build_exit_order(strategy, state, "dom_guardrails_time_stop")]
            min_hold_seconds = max(0.0, self._config.progress_min_hold_seconds)
            if (
                age_seconds >= max(min_hold_seconds, max(0.0, self._config.progress_grace_seconds))
                and state.mfe_ticks < max(0.0, self._config.progress_min_ticks)
            ):
                state.pending_exit_reason = "no_progress"
                return [self._build_exit_order(strategy, state, "dom_guardrails_no_progress")]
        return []

    def _build_partial_tp_orders(
        self,
        strategy: BaseStrategy,
        state: GuardrailRuntimeState,
        pnl_ticks: float,
    ) -> list[Mapping[str, Any]]:
        if not self._config.partial_tp_enabled:
            return []
        if not self._config.adaptive_sltp_enabled:
            return []
        sl_ticks = state.adaptive_sl_ticks
        if sl_ticks is None or sl_ticks <= 0:
            return []
        levels = self._config.partial_tp_levels_r
        fractions = self._config.partial_tp_fractions
        if not levels or not fractions:
            return []
        if state.partial_tp_levels_done is None:
            state.partial_tp_levels_done = set()
        orders: list[Mapping[str, Any]] = []
        side = "SELL" if state.direction > 0 else "BUY"
        for index, level_r in enumerate(levels):
            if index >= len(fractions):
                break
            if index in state.partial_tp_levels_done:
                continue
            threshold = level_r * sl_ticks
            if pnl_ticks < threshold:
                continue
            fraction = max(0.0, min(1.0, fractions[index]))
            qty = state.position_size * fraction
            if qty <= 0:
                state.partial_tp_levels_done.add(index)
                continue
            orders.append(
                {
                    "side": side,
                    "quantity": qty,
                    "type": "MARKET",
                    "reduce_only": True,
                    "reason": f"dom_guardrails_partial_tp_{index + 1}",
                    "metadata": {
                        "close_position": False,
                        "exit_label": "Guardrails-PartialTP",
                        "partial_tp_level_r": float(level_r),
                        "partial_tp_fraction": float(fraction),
                        "guardrail_state": state.state.value,
                    },
                }
            )
            state.partial_tp_levels_done.add(index)
        return orders

    def _build_exit_order(
        self, strategy: BaseStrategy, state: GuardrailRuntimeState, reason: str
    ) -> Mapping[str, Any]:
        side = "SELL" if state.direction > 0 else "BUY"
        metadata: dict[str, Any] = {
            "close_position": True,
            "exit_label": "Guardrails-Exit",
            "guardrail_state": state.state.value,
        }
        if state.adaptive_sl_ticks is not None:
            metadata["adaptive_sl_ticks"] = float(state.adaptive_sl_ticks)
        if state.adaptive_tp_ticks is not None:
            metadata["adaptive_tp_ticks"] = float(state.adaptive_tp_ticks)
        return {
            "symbol": self._resolve_symbol(strategy),
            "side": side,
            "quantity": state.position_size,
            "type": "MARKET",
            "reduce_only": True,
            "close_position": True,
            "reason": reason,
            "metadata": metadata,
        }

    @staticmethod
    def _resolve_symbol(strategy: BaseStrategy) -> str | None:
        symbol = getattr(strategy, "symbol", None)
        if isinstance(symbol, str) and symbol.strip():
            return symbol.strip().upper()
        return None

    def _resolve_position_and_entry_price(
        self, strategy: BaseStrategy
    ) -> tuple[float, float | None]:
        position: float | None = None
        entry_price: float | None = None

        resolver = getattr(strategy, "_resolve_position_state", None)
        if callable(resolver):
            try:
                resolved_position, resolved_entry = resolver()
            except Exception:
                resolved_position, resolved_entry = None, None
            position = _coerce_float(resolved_position)
            entry_price = _coerce_float(resolved_entry)

        if position is None:
            direct_position = getattr(strategy, "_position", None)
            position = _coerce_float(direct_position)
        if position is None or abs(float(position)) <= 1e-9:
            maybe_position = getattr(strategy, "current_position", None)
            if not callable(maybe_position):
                maybe_value = _coerce_float(maybe_position)
                if maybe_value is not None:
                    position = maybe_value
        if entry_price is None:
            direct_entry = getattr(strategy, "_entry_price", None)
            entry_price = _coerce_float(direct_entry)
        if entry_price is None:
            explicit_entry = getattr(strategy, "entry_price", None)
            entry_price = _coerce_float(explicit_entry)

        identifier_candidates: list[Any] = []
        raw_identifier = getattr(strategy, "identifier", None)
        normalized_identifier = normalize_strategy_identifier(raw_identifier)
        if normalized_identifier is not None:
            identifier_candidates.append(normalized_identifier)
        if isinstance(raw_identifier, str) and raw_identifier.strip():
            identifier_candidates.append(raw_identifier.strip())
        strategy_name = getattr(strategy, "name", None)
        if isinstance(strategy_name, str) and strategy_name.strip():
            identifier_candidates.append(strategy_name.strip())

        risk_manager = getattr(strategy, "risk_manager", None)
        if risk_manager is not None:
            for candidate in identifier_candidates:
                try:
                    state = risk_manager.current_state(candidate)
                except Exception:
                    state = None
                if not isinstance(state, Mapping):
                    continue
                state_position = _coerce_float(state.get("net_position"))
                if state_position is not None:
                    position = state_position
                state_entry = _coerce_float(state.get("avg_entry_price"))
                if state_entry is None:
                    state_entry = _coerce_float(state.get("entry_price"))
                if state_entry is not None:
                    entry_price = state_entry
                break

        return float(position or 0.0), entry_price

    def _resolve_tick_size(
        self,
        strategy: BaseStrategy,
        event: Mapping[str, Any],
    ) -> float:
        event_tick_size = _coerce_float(event.get("tick_size"))
        if event_tick_size is not None and event_tick_size > 0:
            return event_tick_size
        direct_tick_size = _coerce_float(getattr(strategy, "tick_size", None))
        if direct_tick_size is not None and direct_tick_size > 0:
            return direct_tick_size
        symbol = self._resolve_symbol(strategy) or str(event.get("symbol") or "").upper()
        tick_map = getattr(strategy, "_TICK_SIZES", None)
        if isinstance(tick_map, Mapping) and symbol:
            if symbol in tick_map:
                value = _coerce_float(tick_map.get(symbol))
                if value is not None and value > 0:
                    return value
            for key, value in tick_map.items():
                if isinstance(key, str) and symbol.startswith(key.upper()):
                    tick_value = _coerce_float(value)
                    if tick_value is not None and tick_value > 0:
                        return tick_value
        return 1.0

    @staticmethod
    def _resolve_price(event: Mapping[str, Any]) -> float | None:
        for key in (
            "mid_price",
            "price",
            "last",
            "last_price",
            "close",
            "best_bid",
            "best_ask",
        ):
            price = _coerce_float(event.get(key))
            if price is not None:
                return price
        return None

    @staticmethod
    def _resolve_total_depth(event: Mapping[str, Any]) -> float | None:
        bid = _coerce_float(event.get("total_bid_size"))
        ask = _coerce_float(event.get("total_ask_size"))
        if bid is None and ask is None:
            return None
        return max(0.0, float(bid or 0.0) + float(ask or 0.0))

    @staticmethod
    def _resolve_spread_ticks(
        event: Mapping[str, Any], state: GuardrailRuntimeState
    ) -> float | None:
        spread = _coerce_float(event.get("spread"))
        if spread is None:
            best_bid = _coerce_float(event.get("best_bid"))
            best_ask = _coerce_float(event.get("best_ask"))
            if best_bid is not None and best_ask is not None:
                spread = max(0.0, best_ask - best_bid)
        if spread is None:
            return None
        tick = max(1e-9, float(state.tick_size or 1.0))
        if spread < 0:
            spread = abs(spread)
        if spread <= 0:
            return 0.0
        return float(spread) / tick

    def _parse_allowed_windows(self) -> tuple[tuple[dt_time, dt_time], ...]:
        cached = self._windows_cache
        if cached is not None:
            return cached
        windows: list[tuple[dt_time, dt_time]] = []
        for raw in self._config.allowed_windows:
            if not isinstance(raw, str):
                continue
            text = raw.strip()
            if not text or "-" not in text:
                continue
            start_raw, end_raw = text.split("-", 1)
            try:
                start = _parse_hhmm(start_raw)
                end = _parse_hhmm(end_raw)
            except ValueError:
                continue
            windows.append((start, end))
        self._windows_cache = tuple(windows)
        return self._windows_cache

    def _apply_post_exit_cooldown(
        self, strategy: BaseStrategy, state: GuardrailRuntimeState, now: datetime
    ) -> None:
        seconds = max(0.0, self._config.post_exit_cooldown_seconds)
        if seconds <= 0:
            return
        state.state = GuardrailState.COOLDOWN
        state.cooldown_until = now + timedelta(seconds=seconds)
        state.last_reason = "post_exit_cooldown"
        state.blocked_reason = "cooldown_active"
        state.blocked_at = now
        state.blocked_until = state.cooldown_until
        self._reset_strategy_signals(strategy, "exit")

    def _update_block_state(
        self,
        state: GuardrailRuntimeState,
        blocked_reason: str | None,
        event: Mapping[str, Any],
        *,
        now_utc: datetime,
    ) -> None:
        if blocked_reason is None:
            if state.state == GuardrailState.COOLDOWN and state.cooldown_until is not None:
                state.blocked_reason = "cooldown_active"
                state.blocked_at = now_utc
                state.blocked_until = state.cooldown_until
                return
            if state.state == GuardrailState.MANUAL_LOCKOUT and state.manual_lock_until is not None:
                state.blocked_reason = "manual_lockout"
                state.blocked_at = now_utc
                state.blocked_until = state.manual_lock_until
                return
            if state.state == GuardrailState.SUSPENDED:
                state.blocked_reason = "intent_pause"
                state.blocked_at = now_utc
                state.blocked_until = None
                return
            return
        state.blocked_reason = blocked_reason
        state.blocked_at = now_utc
        if blocked_reason == "cooldown_active":
            state.blocked_until = state.cooldown_until
            return
        if blocked_reason == "manual_lockout":
            state.blocked_until = state.manual_lock_until
            return
        if blocked_reason == "outside_allowed_window":
            state.blocked_until = self._next_allowed_window_start(event, now_utc)
            return
        state.blocked_until = None

    def _next_allowed_window_start(
        self, event: Mapping[str, Any], now_utc: datetime
    ) -> datetime | None:
        windows = self._parse_allowed_windows()
        if not windows:
            return None
        try:
            tz = ZoneInfo(self._config.entry_timezone)
        except Exception:
            tz = timezone.utc
        timestamp = _parse_timestamp(event.get("timestamp")) or now_utc
        local_now = timestamp.astimezone(tz)
        for offset_days in range(0, 8):
            candidate_date = (local_now + timedelta(days=offset_days)).date()
            for start, _ in windows:
                candidate_local = datetime.combine(candidate_date, start, tz)
                if candidate_local > local_now:
                    return candidate_local.astimezone(timezone.utc)
        return None

    @staticmethod
    def _reason_display(reason: str | None) -> str | None:
        if not reason:
            return None
        mapping = {
            "manual_lockout": "Manual lockout active",
            "intent_pause": "Entry paused by intent",
            "cooldown_active": "Cooldown active",
            "outside_allowed_window": "Outside allowed trading window",
            "data_quality_red": "Blocked by data quality",
            "low_volatility": "Volatility below threshold",
            "wide_spread": "Spread above threshold",
            "thin_depth": "Market depth below threshold",
        }
        return mapping.get(reason, reason)

    @staticmethod
    def _is_exit_like(order: Mapping[str, Any]) -> bool:
        if order.get("close_position") is True:
            return True
        metadata = order.get("metadata")
        if isinstance(metadata, Mapping):
            if metadata.get("close_position") is True:
                return True
        if order.get("reduce_only") is True:
            return True
        reason = order.get("reason")
        if isinstance(reason, str) and "_exit_" in reason:
            return True
        return False

    @staticmethod
    def _reset_strategy_signals(strategy: BaseStrategy, reason: str) -> None:
        resetter = getattr(strategy, "reset_signals", None)
        if callable(resetter):
            resetter(reason)

    @staticmethod
    def _log_block(
        strategy: BaseStrategy,
        reason: str,
        event: Mapping[str, Any],
    ) -> None:
        strategy.logger.info(
            "Order blocked by guardrails",
            extra={
                "event": "strategy.guardrail.block",
                "reason_code": reason,
                "symbol": event.get("symbol"),
            },
        )


def _parse_hhmm(value: str) -> dt_time:
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid hh:mm value: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError(f"Invalid hh:mm value: {value!r}")
    return dt_time(hour=hour, minute=minute)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, (int, float)):
        try:
            timestamp = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            timestamp = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None
