"""Dynamic Opening Range Breakout strategy built on candle subscriptions."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

try:  # pragma: no cover - Python 3.8 fallback
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - fallback for systems without zoneinfo
    from backports.zoneinfo import ZoneInfo  # type: ignore[assignment]

from .candle import CandleSubscriptionStrategy
from .templates import StrategyTemplate

SESSION_PRESETS: Mapping[str, tuple[str, str]] = {
    "Auto-Detect": ("0930-1600", "America/New_York"),
    "New-York": ("0930-1600", "America/New_York"),
    "London": ("0800-1630", "Europe/London"),
    "Tokyo": ("0900-1500", "Asia/Tokyo"),
    "Sydney": ("1000-1600", "Australia/Sydney"),
    "Frankfurt": ("0900-1730", "Europe/Berlin"),
    "Custom": ("0930-1600", "America/New_York"),
}

STAGE_CONFIG: tuple[tuple[str, int, str], ...] = (
     ("ORB5", 5, "enable_orb5_signals"),
     ("ORB15", 15, "enable_orb15_signals"),
     ("ORB30", 30, "enable_orb30_signals"),
     ("ORB60", 60, "enable_orb60_signals"),
 )

INPUT_PARAMETER_METADATA = [
    (
        "enable_orb5_signals",
        "bool",
        "Enable ORB 5",
        {},
    ),
    (
        "enable_orb15_signals",
        "bool",
        "Enable ORB15",
        {},
    ),
    (
        "enable_orb30_signals",
        "bool",
        "Enable ORB30",
        {},
    ),
    (
        "enable_orb60_signals",
        "bool",
        "Enable ORB60",
        {},
    ),
    (
        "session_mode",
        "string",
        "Session Mode",
        {
            "options": [
                "Auto-Detect",
                "New-York",
                "London",
                "Tokyo",
                "Sydney",
                "Frankfurt",
                "Custom",
            ],
        },
    ),
    (
        "custom_session",
        "session",
        "Custom Session Hours",
        {},
    ),
    (
        "enable_extended_hours",
        "bool",
        "Include Extended Hours",
        {},
    ),
    (
        "extended_pre_market",
        "session",
        "Pre-Market",
        {},
    ),
    (
        "extended_after_hours",
        "session",
        "After-Hours",
        {},
    ),
    (
        "enable_breakout",
        "bool",
        "Enable Breakout Detection",
        {},
    ),
    (
        "enable_retest",
        "bool",
        "Enable Retest Gating",
        {},
    ),
    (
        "signal_mode",
        "string",
        "Signal Mode",
        {
            "options": ["First Only", "Track Cycles"],
        },
    ),
    (
        "max_cycles",
        "int",
        "Max Cycles",
        {
            "min": 1,
            "max": 10,
        },
    ),
    (
        "breakout_buffer",
        "float",
        "Breakout Buffer (%)",
        {
            "min": 0,
            "max": 5,
            "step": 0.1,
        },
    ),
    (
        "retest_buffer",
        "float",
        "Retest Buffer (%)",
        {
            "min": 0,
            "max": 5,
            "step": 0.1,
        },
    ),
    (
        "min_retest_distance_pct",
        "float",
        "Min Distance for Retest (%)",
        {
            "min": 0.5,
            "max": 10,
            "step": 0.5,
        },
    ),
    (
        "min_bars_outside",
        "int",
        "Min Bars Outside ORB",
        {
            "min": 1,
            "max": 10,
        },
    ),
    (
        "min_pullback_pct",
        "float",
        "Min Pullback for Re-break (%)",
        {
            "min": 0.1,
            "max": 2,
            "step": 0.1,
        },
    ),
    (
        "pullback_percent",
        "float",
        "Pullback Confirm (%)",
        {
            "min": 0.1,
            "max": 2,
            "step": 0.1,
        },
    ),
    (
        "pullback_timeout",
        "int",
        "Pullback Timeout (min)",
        {
            "min": 1,
            "max": 60,
        },
    ),
    (
        "enable_pullback_filter",
        "bool",
        "Enable Pullback Filter",
        {},
    ),
    (
        "enable_volume_filter",
        "bool",
        "Enable Volume Filter",
        {},
    ),
    (
        "volume_ma_length",
        "int",
        "| MA Length",
        {
            "min": 1,
        },
    ),
    (
        "volume_multiplier",
        "float",
        "Min Volume ×",
        {
            "min": 0.5,
            "step": 0.1,
        },
    ),
    (
        "strong_volume_multiplier",
        "float",
        "Strong ×",
        {
            "min": 1.0,
            "step": 0.1,
        },
    ),
    (
        "enable_trend_filter",
        "bool",
        "Enable Trend Filter",
        {},
    ),
    (
        "trend_mode",
        "string",
        "| Trend Mode",
        {
            "options": [
                "VWAP",
                "EMA",
                "Custom EMA",
                "SuperTrend",
                "VWAP+EMA",
                "VWAP+SuperTrend",
            ],
        },
    ),
    (
        "custom_ema_length",
        "int",
        "Custom EMA Length",
        {
            "min": 1,
        },
    ),
    (
        "supertrend_period",
        "int",
        "SuperTrend Period",
        {
            "min": 1,
        },
    ),
    (
        "supertrend_mult",
        "float",
        "Mult",
        {
            "min": 0.1,
            "step": 0.1,
        },
    ),
    (
        "enable_targets",
        "bool",
        "Enable Targets & Stop-Loss",
        {},
    ),
    (
        "stop_mode",
        "string",
        "Stop Method",
        {
            "options": ["ATR", "ORB %", "Swing", "Safer"],
        },
    ),
    (
        "atr_length",
        "int",
        "ATR",
        {
            "min": 5,
            "max": 50,
        },
    ),
    (
        "atr_multiplier",
        "float",
        "×",
        {
            "min": 0.5,
            "max": 3,
            "step": 0.1,
        },
    ),
    (
        "stop_orb_fraction",
        "float",
        "ORB Stop %",
        {
            "min": 10,
            "max": 50,
            "step": 5,
        },
    ),
    (
        "swing_bars",
        "int",
        "Swing Bars",
        {
            "min": 1,
            "max": 10,
        },
    ),
    (
        "enable_pos_sizing",
        "bool",
        "Calculate Position Size",
        {},
    ),
    (
        "risk_mode",
        "string",
        "Risk",
        {
            "options": ["$ Amount", "% of Account"],
        },
    ),
    (
        "fixed_risk",
        "float",
        "$",
        {
            "min": 10,
            "max": 10000,
        },
    ),
    (
        "account_size",
        "float",
        "Account $",
        {
            "min": 1000,
        },
    ),
    (
        "risk_pct",
        "float",
        "Risk %",
        {
            "min": 0.1,
            "max": 5,
            "step": 0.1,
        },
    ),
    (
        "max_position_pct",
        "float",
        "Max Position %",
        {
            "min": 5,
            "max": 100,
            "step": 5,
        },
    ),
    (
        "enable_htf",
        "bool",
        "Check Daily Trend",
        {},
    ),
    (
        "htf_tf",
        "string",
        "Timeframe",
        {
            "options": ["15", "30", "60", "120", "240", "D", "W", "M"],
        },
    ),
    (
        "htf_method",
        "string",
        "Method",
        {
            "options": ["Price vs MA", "Candle Direction"],
        },
    ),
    (
        "htf_ema",
        "int",
        "MA",
        {
            "min": 5,
            "max": 200,
        },
    ),
    (
        "htf_min_strength",
        "float",
        "Min Distance %",
        {
            "min": 0.0,
            "max": 10.0,
            "step": 0.5,
        },
    ),
]


@dataclass
class ORBStageState:
    """State container for a single ORB stage."""

    name: str
    minutes: int
    enabled: bool = True
    range_high: float | None = None
    range_low: float | None = None
    completed_at: datetime | None = None
    deadline: datetime | None = None
    breakout_direction: str | None = None
    last_breakout_time: datetime | None = None
    last_breakout_price: float | None = None
    cycles: int = 0
    # Gating counters and state
    outside_up_bars: int = 0
    outside_down_bars: int = 0
    retest_ready: bool = False
    # Persist the last breakout side even when breakout_direction is reset on re-entry
    last_breakout_side: str | None = None

    def reset(self, *, enabled: bool, deadline: datetime | None) -> None:
        self.enabled = bool(enabled)
        self.deadline = deadline
        self.range_high = None
        self.range_low = None
        self.completed_at = None
        self.breakout_direction = None
        self.last_breakout_time = None
        self.last_breakout_price = None
        self.cycles = 0
        self.outside_up_bars = 0
        self.outside_down_bars = 0
        self.retest_ready = False
        # Do not clear last_breakout_side across sessions unless reinitialised
        self.last_breakout_side = None

    def update_range(self, high: float, low: float) -> None:
        if not math.isfinite(high) or not math.isfinite(low):
            return
        self.range_high = (
            high if self.range_high is None else max(self.range_high, high)
        )
        self.range_low = (
            low if self.range_low is None else min(self.range_low, low)
        )

    @property
    def is_complete(self) -> bool:
        return self.completed_at is not None

    @property
    def range_mid(self) -> float | None:
        if self.range_high is None or self.range_low is None:
            return None
        return (self.range_high + self.range_low) / 2.0


@dataclass
class DynamicORBStrategy(CandleSubscriptionStrategy, StrategyTemplate):
    """Opening Range Breakout strategy with configurable multi-stage levels."""

    name: str = "Dynamic ORB Breakout"
    strategy_type: str = "dynamic_orb_breakout"
    description: str = (
        "跟踪5/15/30/60分钟开盘区间，监控突破方向并同步多种风控参数"
    )
    symbol: str = "SPY"
    interval: str = "5m"
    history_limit: int = 400
    default_quantity: int = 1
    cooldown_seconds: float = 60.0
    signal_frequency_seconds: float = 180.0
    max_loss_streak: int = 3
    enable_orb5_signals: bool = True
    enable_orb15_signals: bool = True
    enable_orb30_signals: bool = True
    enable_orb60_signals: bool = True
    session_mode: str = "Auto-Detect"
    custom_session: str = "0930-1600"
    enable_extended_hours: bool = False
    extended_pre_market: str = "0400-0930"
    extended_after_hours: str = "1600-2000"
    enable_breakout: bool = True
    enable_retest: bool = True
    signal_mode: str = "Track Cycles"
    max_cycles: int = 6
    breakout_buffer: float = 0.2
    retest_buffer: float = 0.0
    min_retest_distance_pct: float = 0.5
    min_bars_outside: int = 2
    min_pullback_pct: float = 0.3
    pullback_percent: float = 0.3
    enable_pullback_filter: bool = False
    pullback_timeout: int = 10
    enable_volume_filter: bool = False
    volume_ma_length: int = 20
    volume_multiplier: float = 1.5
    strong_volume_multiplier: float = 2.0
    enable_trend_filter: bool = False
    trend_mode: str = "VWAP"
    custom_ema_length: int = 50
    supertrend_period: int = 10
    supertrend_mult: float = 3.0
    enable_targets: bool = True
    stop_mode: str = "ATR"
    atr_length: int = 14
    atr_multiplier: float = 1.5
    stop_orb_fraction: float = 20.0
    swing_bars: int = 3
    enable_pos_sizing: bool = True
    risk_mode: str = "$ Amount"
    fixed_risk: float = 150.0
    account_size: float = 25000.0
    risk_pct: float = 0.5
    max_position_pct: float = 25.0
    enable_htf: bool = True
    htf_tf: str = "D"
    htf_method: str = "Price vs MA"
    htf_ema: int = 20
    htf_min_strength: float = 2.0
    _session_tz: ZoneInfo = field(init=False, repr=False)
    _session_start: datetime | None = field(default=None, init=False, repr=False)
    _session_end: datetime | None = field(default=None, init=False, repr=False)
    _stage_states: Dict[str, ORBStageState] = field(
        default_factory=dict, init=False, repr=False
    )
    _latest_levels: Dict[str, Dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self.interval = (self.interval or "5m").lower()
        self.default_quantity = max(1, int(self.default_quantity))
        self.history_limit = max(50, int(self.history_limit))
        self._session_tz = self._load_timezone(
            SESSION_PRESETS["Auto-Detect"][1]
        )
        self._stage_states = {}
        self._latest_levels = {}
        if self.signal_mode not in {"First Only", "Track Cycles"}:
            self.signal_mode = "Track Cycles"
        self._sync_numeric_parameters()
        self.summary_points = [
            "订阅5分钟K线并实时维护多阶段开盘区间", 
            "区间完成后按缓冲百分比跟踪突破方向和循环次数", 
            "输出最新高低中位价供风控与前端展示", 
        ]
        self.file_path = "src/strategies/orb_dynamic.py"
        self._initialise_session_state()
        self._register_parameters()

    def _register_parameters(self) -> None:
        definitions: Dict[str, Dict[str, Any]] = {
            "symbol": {
                "type": "str",
                "allow_null": True,
                "default": (self.symbol or "").upper(),
                "label": "Symbol",
            },
            "interval": {
                "type": "str",
                "default": self.interval,
                "label": "Subscription Interval",
            },
            "history_limit": {
                "type": "int",
                "default": int(self.history_limit),
                "min": 50,
                "label": "History Limit",
            },
            "default_quantity": {
                "type": "int",
                "default": int(self.default_quantity),
                "min": 1,
                "label": "Order Quantity",
            },
        }
        type_map = {
            "string": "str",
            "bool": "bool",
            "int": "int",
            "float": "float",
            "color": "str",
            "session": "str",
        }
        for name, param_type, label, extras in INPUT_PARAMETER_METADATA:
            entry: Dict[str, Any] = {
                "type": type_map.get(param_type, "str"),
                "default": getattr(self, name),
                "label": label,
            }
            entry.update(extras)
            definitions[name] = entry
        self.set_parameter_definitions(definitions)

    def _sync_numeric_parameters(self) -> None:
        def _coerce_int(value: Any, default: int, minimum: int | None = None) -> int:
            try:
                integer = int(value)
            except (TypeError, ValueError):
                return default
            if minimum is not None:
                integer = max(minimum, integer)
            return integer

        def _coerce_float(value: Any, default: float, minimum: float | None = None) -> float:
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return default
            if not math.isfinite(numeric):
                return default
            if minimum is not None:
                numeric = max(minimum, numeric)
            return numeric

        self.max_cycles = _coerce_int(self.max_cycles, 6, 1)
        self.min_bars_outside = _coerce_int(self.min_bars_outside, 2, 1)
        self.pullback_timeout = _coerce_int(self.pullback_timeout, 10, 1)
        self.volume_ma_length = _coerce_int(self.volume_ma_length, 20, 1)
        self.custom_ema_length = _coerce_int(self.custom_ema_length, 50, 1)
        self.supertrend_period = _coerce_int(self.supertrend_period, 10, 1)
        self.atr_length = _coerce_int(self.atr_length, 14, 1)
        self.swing_bars = _coerce_int(self.swing_bars, 3, 1)
        self.breakout_buffer = _coerce_float(self.breakout_buffer, 0.2, 0.0)
        self.retest_buffer = _coerce_float(self.retest_buffer, 0.0, 0.0)
        self.min_retest_distance_pct = _coerce_float(
            self.min_retest_distance_pct, 0.5, 0.0
        )
        self.min_pullback_pct = _coerce_float(self.min_pullback_pct, 0.3, 0.0)
        self.pullback_percent = _coerce_float(self.pullback_percent, 0.3, 0.0)
        self.volume_multiplier = _coerce_float(self.volume_multiplier, 1.5, 0.0)
        self.strong_volume_multiplier = max(
            self.volume_multiplier,
            _coerce_float(self.strong_volume_multiplier, 2.0, 0.0),
        )
        self.atr_multiplier = _coerce_float(self.atr_multiplier, 1.5, 0.0)
        self.stop_orb_fraction = _coerce_float(self.stop_orb_fraction, 20.0, 0.0)
        self.fixed_risk = _coerce_float(self.fixed_risk, 150.0, 0.0)
        self.account_size = _coerce_float(self.account_size, 25000.0, 0.0)
        self.risk_pct = _coerce_float(self.risk_pct, 0.5, 0.0)
        self.max_position_pct = _coerce_float(self.max_position_pct, 25.0, 0.0)
        self.htf_ema = _coerce_int(self.htf_ema, 20, 1)
        self.htf_min_strength = _coerce_float(self.htf_min_strength, 2.0, 0.0)

    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        applied = super().apply_parameter_updates(updates)
        if any(
            key in applied
            for key in {
                "enable_orb5_signals",
                "enable_orb15_signals",
                "enable_orb30_signals",
                "enable_orb60_signals",
            }
        ):
            self._initialise_session_state()
        if any(
            key in applied
            for key in {
                "session_mode",
                "custom_session",
                "enable_extended_hours",
                "extended_pre_market",
                "extended_after_hours",
            }
        ):
            self._session_start = None
            self._session_end = None
        if applied:
            self._sync_numeric_parameters()
            self._register_parameters()
        return applied

    def on_candle(self, candle: Mapping[str, Any]) -> None:  # noqa: D401 - event hook
        # Flow marker: entry
        try:
            self.logger.debug(
                "on_candle entry",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "entry",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "is_closed": bool(candle.get("is_closed", True)),
                    "keys": list(candle.keys()),
                },
            )
        except Exception:
            pass
        if not bool(candle.get("is_closed", True)):
            self._telemetry_log(
                "Skipping open candle; waiting for close",
                tone="neutral",
                details={"is_closed": bool(candle.get("is_closed", True))},
            )
            try:
                self.logger.info(
                    "Open candle skipped",
                    extra={
                        "event": "strategy.orb.flow",
                        "phase": "skip_open",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "interval": self.interval,
                        "is_closed": bool(candle.get("is_closed", True)),
                    },
                )
            except Exception:
                pass
            return
        close_time = self._extract_close_time(candle)
        if close_time is None:
            self._telemetry_log(
                "Skipping candle with missing close_time",
                tone="warning",
                details={"candle_keys": list(candle.keys())},
            )
            try:
                self.logger.warning(
                    "Candle missing close_time",
                    extra={
                        "event": "strategy.orb.flow",
                        "phase": "missing_close_time",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "interval": self.interval,
                    },
                )
            except Exception:
                pass
            return
        try:
            self.logger.debug(
                "Closed candle parsed",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "parsed_close_time",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "close_time": close_time.isoformat(),
                },
            )
        except Exception:
            pass
        self.logger.info(
            "Closed candle received",
            extra={
                "event": "strategy.orb.candle",
                "strategy": self.name,
                "symbol": self.symbol,
                "interval": self.interval,
                "close_time": close_time.isoformat(),
            },
        )
        try:
            self.logger.debug(
                "Ensuring session",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "ensure_session_begin",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "close_time": close_time.isoformat(),
                },
            )
        except Exception:
            pass
        self._ensure_session(close_time)
        try:
            self.logger.debug(
                "Session ensured",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "ensure_session_end",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "session_start": self._session_start.isoformat() if self._session_start else None,
                    "session_end": self._session_end.isoformat() if self._session_end else None,
                    "interval_delta_seconds": float(getattr(getattr(self, "_interval_delta", None), "total_seconds", lambda: 0.0)()),
                },
            )
        except Exception:
            pass
        high = self._coerce_price(candle.get("high"))
        low = self._coerce_price(candle.get("low"))
        close = self._coerce_price(candle.get("close"))
        if high is None or low is None or close is None:
            self._telemetry_log(
                "Skipping candle with invalid price fields",
                tone="warning",
                details={"high": high, "low": low, "close": close},
            )
            self.logger.warning(
                "Invalid candle price fields; skipping",
                extra={
                    "event": "strategy.orb.candle_invalid",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "high": high,
                    "low": low,
                    "close": close,
                },
            )
            return
        tolerance_seconds = max(5.0, self._interval_delta.total_seconds() / 12.0)
        tolerance = timedelta(seconds=tolerance_seconds)
        try:
            self.logger.debug(
                "Stage loop starting",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "stage_loop_begin",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "close_time": close_time.isoformat(),
                    "tolerance_seconds": round(tolerance_seconds, 6),
                    "high": high,
                    "low": low,
                    "close": close,
                },
            )
        except Exception:
            pass
        for state in self._stage_states.values():
            if not state.enabled:
                self._telemetry_log(
                    "Stage disabled; skipping updates",
                    tone="neutral",
                    details={"stage": state.name, "minutes": state.minutes},
                )
                self.logger.info(
                    "Stage disabled; skipping updates",
                    extra={
                        "event": "strategy.orb.stage_disabled",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "minutes": state.minutes,
                    },
                )
                continue
            if state.deadline is None and self._session_start is not None:
                state.deadline = self._session_start + timedelta(minutes=state.minutes)
            include = (
                state.deadline is None
                or close_time <= state.deadline + tolerance
            )
            try:
                self.logger.debug(
                    "Stage pre-update",
                    extra={
                        "event": "strategy.orb.flow",
                        "phase": "stage_pre_update",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "minutes": state.minutes,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "include": bool(include),
                        "range_high_before": state.range_high,
                        "range_low_before": state.range_low,
                    },
                )
            except Exception:
                pass
            if include:
                state.update_range(high, low)
                self._telemetry_log(
                    "Stage range updated",
                    tone="neutral",
                    details={
                        "stage": state.name,
                        "high": state.range_high,
                        "low": state.range_low,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "close_time": close_time.isoformat(),
                    },
                )
                self.logger.debug(
                    "Stage range updated",
                    extra={
                        "event": "strategy.orb.range_update",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "high": state.range_high,
                        "low": state.range_low,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "close_time": close_time.isoformat(),
                    },
                )
            else:
                self._telemetry_log(
                    "Stage update skipped (past deadline tolerance)",
                    tone="neutral",
                    details={
                        "stage": state.name,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "tolerance_seconds": round(tolerance_seconds, 3),
                        "close_time": close_time.isoformat(),
                    },
                )
                self.logger.info(
                    "Stage update skipped (past deadline tolerance)",
                    extra={
                        "event": "strategy.orb.stage_update_skipped",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "tolerance_seconds": round(tolerance_seconds, 3),
                        "close_time": close_time.isoformat(),
                    },
                )
                # If we missed the update window (e.g., strategy started mid-session),
                # try to backfill the stage range using stored historical candles.
                if (
                    state.range_high is None
                    or state.range_low is None
                ) and self._session_start is not None and state.deadline is not None:
                    if self._backfill_stage_range_from_history(state):
                        self._telemetry_log(
                            "Stage range backfilled from history",
                            tone="neutral",
                            details={
                                "stage": state.name,
                                "high": state.range_high,
                                "low": state.range_low,
                                "deadline": state.deadline.isoformat(),
                            },
                        )
                        self.logger.info(
                            "Stage range backfilled from history",
                            extra={
                                "event": "strategy.orb.range_backfilled",
                                "strategy": self.name,
                                "symbol": self.symbol,
                                "stage": state.name,
                                "high": state.range_high,
                                "low": state.range_low,
                                "deadline": state.deadline.isoformat(),
                            },
                        )
            if (
                state.deadline is not None
                and not state.is_complete
                and close_time >= state.deadline
            ):
                state.completed_at = state.deadline
                self.logger.info(
                    "%s range confirmed high=%.4f low=%.4f",
                    state.name,
                    state.range_high or float("nan"),
                    state.range_low or float("nan"),
                    extra={
                        "event": "strategy.orb.range_complete",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "session_start": self._session_start.isoformat()
                        if self._session_start
                        else None,
                    },
                )
            self._update_stage_levels(state)
        if self.enable_breakout:
            try:
                completed = sum(1 for s in self._stage_states.values() if s.is_complete)
                self.logger.debug(
                    "Breakout evaluation starting",
                    extra={
                        "event": "strategy.orb.flow",
                        "phase": "breakout_eval_start",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "interval": self.interval,
                        "close_time": close_time.isoformat(),
                        "close": close,
                        "completed_stages": completed,
                    },
                )
            except Exception:
                pass
            self._evaluate_breakouts(close_time, close)
            try:
                self.logger.debug(
                    "Breakout evaluation finished",
                    extra={
                        "event": "strategy.orb.flow",
                        "phase": "breakout_eval_end",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "interval": self.interval,
                        "close_time": close_time.isoformat(),
                    },
                )
            except Exception:
                pass
        else:
            self._telemetry_log(
                "Breakout detection disabled",
                tone="neutral",
                details={"enable_breakout": self.enable_breakout},
            )
            self.logger.info(
                "Breakout detection disabled",
                extra={
                    "event": "strategy.orb.breakout_disabled",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                },
            )
        try:
            self.logger.debug(
                "on_candle exit",
                extra={
                    "event": "strategy.orb.flow",
                    "phase": "exit",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "close_time": close_time.isoformat(),
                },
            )
        except Exception:
            pass

    def _update_stage_levels(self, state: ORBStageState) -> None:
        if state.range_high is None or state.range_low is None:
            return
        entry: Dict[str, Any] = {
            "high": float(state.range_high),
            "low": float(state.range_low),
            "mid": float(state.range_mid) if state.range_mid is not None else None,
            "complete": state.is_complete,
            "enabled": state.enabled,
            "deadline": state.deadline.isoformat() if state.deadline else None,
            "cycles": state.cycles,
        }
        if state.breakout_direction:
            entry["last_breakout_direction"] = state.breakout_direction
        if state.last_breakout_time is not None:
            entry["last_breakout_time"] = state.last_breakout_time.isoformat()
        if state.last_breakout_price is not None:
            entry["last_breakout_price"] = float(state.last_breakout_price)
        self._latest_levels[state.name] = entry

    def get_latest_levels(self) -> Mapping[str, Mapping[str, Any]]:
        return {key: dict(value) for key, value in self._latest_levels.items()}

    def _backfill_stage_range_from_history(self, state: ORBStageState) -> bool:
        """Fill missing stage range from historical candles within the stage window.

        This is used when the strategy starts mid-session and the ORB window has
        already passed, so live candles no longer update the range.

        Returns True if range was successfully backfilled.
        """
        try:
            if self._session_start is None or state.deadline is None:
                return False
            candles = list(self.get_candles())
            if not candles:
                return False
            window_start = self._session_start
            window_end = state.deadline
            agg_high: float | None = None
            agg_low: float | None = None
            for c in candles:
                if not bool(c.get("is_closed", True)):
                    continue
                ct = self._extract_close_time(c)
                if ct is None:
                    continue
                if ct < window_start or ct > window_end:
                    continue
                ch = self._coerce_price(c.get("high"))
                cl = self._coerce_price(c.get("low"))
                if ch is None or cl is None:
                    continue
                agg_high = ch if agg_high is None else max(agg_high, ch)
                agg_low = cl if agg_low is None else min(agg_low, cl)
            if agg_high is not None and agg_low is not None:
                state.update_range(agg_high, agg_low)
                # If we are at/after deadline, mark complete to allow breakouts.
                if not state.is_complete and candles:
                    latest_ct = self._extract_close_time(candles[-1])
                    if latest_ct is not None and latest_ct >= window_end:
                        state.completed_at = window_end
                return True
            return False
        except Exception:
            # Defensive: never block signal path if backfill fails
            return False

    def _evaluate_breakouts(self, close_time: datetime, close_price: float) -> None:
        buffer_ratio = max(0.0, float(self.breakout_buffer)) / 100.0
        retest_ratio = max(0.0, float(self.retest_buffer)) / 100.0
        min_retest_dist_ratio = max(0.0, float(self.min_retest_distance_pct)) / 100.0
        for state in self._stage_states.values():
            if not state.enabled:
                self._telemetry_log(
                    "Breakout suppressed: stage disabled",
                    tone="neutral",
                    details={"stage": state.name},
                )
                self.logger.info(
                    "Breakout suppressed: stage disabled",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "reason": "stage_disabled",
                    },
                )
                continue
            if not state.is_complete:
                self._telemetry_log(
                    "Breakout suppressed: stage not complete",
                    tone="neutral",
                    details={"stage": state.name, "deadline": state.deadline.isoformat() if state.deadline else None},
                )
                self.logger.info(
                    "Breakout suppressed: stage not complete",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "deadline": state.deadline.isoformat() if state.deadline else None,
                        "reason": "stage_not_complete",
                    },
                )
                continue
            if state.range_high is None or state.range_low is None:
                self._telemetry_log(
                    "Breakout suppressed: missing range",
                    tone="warning",
                    details={"stage": state.name, "high": state.range_high, "low": state.range_low},
                )
                self.logger.warning(
                    "Breakout suppressed: missing range",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "high": state.range_high,
                        "low": state.range_low,
                        "reason": "missing_range",
                    },
                )
                continue
            # Track inside-range behaviour for retest gating and direction reset
            in_orb_range = state.range_low <= close_price <= state.range_high
            if in_orb_range:
                # Reset consecutive outside counters when price is back inside the ORB range
                state.outside_up_bars = 0
                state.outside_down_bars = 0
                # Mark retest readiness if enabled and price has moved sufficiently back inside
                if self.enable_retest and (state.last_breakout_side is not None):
                    if state.last_breakout_side == "UP":
                        # Require price to retrace below the high by both retest buffer and min distance
                        threshold = state.range_high * (1.0 - (retest_ratio + min_retest_dist_ratio))
                        if close_price <= threshold:
                            state.retest_ready = True
                    elif state.last_breakout_side == "DOWN":
                        # Require price to retrace above the low by both retest buffer and min distance
                        threshold = state.range_low * (1.0 + (retest_ratio + min_retest_dist_ratio))
                        if close_price >= threshold:
                            state.retest_ready = True
                # Reset current breakout direction on re-entry when tracking cycles
                if self.signal_mode == "Track Cycles" and state.breakout_direction is not None:
                    state.breakout_direction = None
                    self._telemetry_log(
                        "Breakout direction reset: price re-entered range",
                        tone="neutral",
                        details={
                            "stage": state.name,
                            "close": close_price,
                            "range_low": state.range_low,
                            "range_high": state.range_high,
                            "retest_ready": bool(state.retest_ready),
                        },
                    )
                    self.logger.info(
                        "Breakout direction reset: price re-entered range",
                        extra={
                            "event": "strategy.orb.direction_reset",
                            "strategy": self.name,
                            "symbol": self.symbol,
                            "stage": state.name,
                            "close": close_price,
                            "range_low": state.range_low,
                            "range_high": state.range_high,
                            "retest_ready": bool(state.retest_ready),
                        },
                    )
            upper = state.range_high * (1.0 + buffer_ratio)
            lower = state.range_low * (1.0 - buffer_ratio)
            direction: Optional[str] = None
            if close_price >= upper:
                # Track consecutive bars outside on the upside
                state.outside_up_bars = int(state.outside_up_bars) + 1
                state.outside_down_bars = 0
                direction = "UP"
            elif close_price <= lower:
                # Track consecutive bars outside on the downside
                state.outside_down_bars = int(state.outside_down_bars) + 1
                state.outside_up_bars = 0
                direction = "DOWN"
            else:
                # Inside buffered range resets outside counters
                state.outside_up_bars = 0
                state.outside_down_bars = 0
            if direction is None:
                self._telemetry_log(
                    "Breakout not detected: inside buffered range",
                    tone="neutral",
                    details={
                        "stage": state.name,
                        "close": close_price,
                        "upper": upper,
                        "lower": lower,
                        "buffer_pct": float(self.breakout_buffer),
                    },
                )
                self.logger.info(
                    "Breakout not detected: inside buffered range",
                    extra={
                        "event": "strategy.orb.breakout_check",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "close": close_price,
                        "upper": upper,
                        "lower": lower,
                        "buffer_pct": float(self.breakout_buffer),
                        "result": "no_breakout",
                    },
                )
                continue
            # Enforce minimum outside bars before considering a breakout
            if direction == "UP" and int(state.outside_up_bars) < int(self.min_bars_outside):
                self._telemetry_log(
                    "Breakout suppressed: insufficient bars outside (UP)",
                    tone="neutral",
                    details={
                        "stage": state.name,
                        "outside_up_bars": int(state.outside_up_bars),
                        "required": int(self.min_bars_outside),
                    },
                )
                self.logger.info(
                    "Breakout suppressed: insufficient bars outside (UP)",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "outside_up_bars": int(state.outside_up_bars),
                        "required": int(self.min_bars_outside),
                        "reason": "outside_bars_filter",
                    },
                )
                continue
            if direction == "DOWN" and int(state.outside_down_bars) < int(self.min_bars_outside):
                self._telemetry_log(
                    "Breakout suppressed: insufficient bars outside (DOWN)",
                    tone="neutral",
                    details={
                        "stage": state.name,
                        "outside_down_bars": int(state.outside_down_bars),
                        "required": int(self.min_bars_outside),
                    },
                )
                self.logger.info(
                    "Breakout suppressed: insufficient bars outside (DOWN)",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "outside_down_bars": int(state.outside_down_bars),
                        "required": int(self.min_bars_outside),
                        "reason": "outside_bars_filter",
                    },
                )
                continue
            if self.signal_mode == "First Only" and state.cycles >= 1:
                self._telemetry_log(
                    "Breakout suppressed: First Only mode (already broken)",
                    tone="neutral",
                    details={"stage": state.name, "cycles": state.cycles},
                )
                self.logger.info(
                    "Breakout suppressed: First Only mode (already broken)",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "cycles": state.cycles,
                        "reason": "first_only",
                    },
                )
                continue
            if state.cycles >= self.max_cycles:
                self._telemetry_log(
                    "Breakout suppressed: reached max cycles",
                    tone="warning",
                    details={"stage": state.name, "cycles": state.cycles, "max_cycles": self.max_cycles},
                )
                self.logger.warning(
                    "Breakout suppressed: reached max cycles",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "cycles": state.cycles,
                        "max_cycles": self.max_cycles,
                        "reason": "max_cycles",
                    },
                )
                continue
            if direction == state.breakout_direction:
                self._telemetry_log(
                    "Breakout suppressed: duplicate consecutive direction",
                    tone="neutral",
                    details={"stage": state.name, "direction": direction, "cycles": state.cycles},
                )
                self.logger.info(
                    "Breakout suppressed: duplicate consecutive direction",
                    extra={
                        "event": "strategy.orb.breakout_suppressed",
                        "strategy": self.name,
                        "symbol": self.symbol,
                        "stage": state.name,
                        "direction": direction,
                        "cycles": state.cycles,
                        "reason": "duplicate_direction",
                    },
                )
                continue
            # If attempting a re-break in the opposite direction, enforce retest and pullback gating
            if state.last_breakout_side is not None and direction != state.last_breakout_side:
                if self.enable_retest and not state.retest_ready:
                    self._telemetry_log(
                        "Breakout suppressed: waiting for retest",
                        tone="neutral",
                        details={"stage": state.name, "last_side": state.last_breakout_side},
                    )
                    self.logger.info(
                        "Breakout suppressed: waiting for retest",
                        extra={
                            "event": "strategy.orb.breakout_suppressed",
                            "strategy": self.name,
                            "symbol": self.symbol,
                            "stage": state.name,
                            "last_side": state.last_breakout_side,
                            "reason": "retest_gating",
                        },
                    )
                    continue
                # Enforce pullback confirmation within a timeout window if enabled
                if (
                    self.enable_pullback_filter
                    and (state.last_breakout_price is not None)
                    and (state.last_breakout_time is not None)
                    and float(self.pullback_percent) > 0.0
                ):
                    minutes_since_break = (
                        (close_time - state.last_breakout_time).total_seconds() / 60.0
                    )
                    if minutes_since_break <= float(self.pullback_timeout):
                        if state.last_breakout_side == "UP":
                            move_pct = (
                                (state.last_breakout_price - close_price)
                                / state.last_breakout_price
                            ) * 100.0
                        else:
                            move_pct = (
                                (close_price - state.last_breakout_price)
                                / state.last_breakout_price
                            ) * 100.0
                        if move_pct < float(self.pullback_percent):
                            self._telemetry_log(
                                "Breakout suppressed: insufficient pullback",
                                tone="neutral",
                                details={
                                    "stage": state.name,
                                    "required_pct": float(self.pullback_percent),
                                    "move_pct": float(move_pct),
                                    "minutes_since_break": float(minutes_since_break),
                                    "timeout_min": int(self.pullback_timeout),
                                },
                            )
                            self.logger.info(
                                "Breakout suppressed: insufficient pullback",
                                extra={
                                    "event": "strategy.orb.breakout_suppressed",
                                    "strategy": self.name,
                                    "symbol": self.symbol,
                                    "stage": state.name,
                                    "required_pct": float(self.pullback_percent),
                                    "move_pct": float(move_pct),
                                    "minutes_since_break": float(minutes_since_break),
                                    "timeout_min": int(self.pullback_timeout),
                                    "reason": "pullback_gating",
                                },
                            )
                            continue
            state.cycles += 1
            state.breakout_direction = direction
            state.last_breakout_side = direction
            state.last_breakout_time = close_time
            state.last_breakout_price = close_price
            # After a new breakout, reset retest readiness until price re-enters sufficiently
            state.retest_ready = False
            self.logger.info(
                "Breakout detected",
                extra={
                    "event": "strategy.orb.breakout_detected",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "stage": state.name,
                    "direction": direction,
                    "price": close_price,
                    "cycles": state.cycles,
                    "timestamp": close_time.isoformat(),
                },
            )
            self._handle_breakout(state, direction, close_price, close_time)
            self._update_stage_levels(state)

    def _handle_breakout(
        self,
        state: ORBStageState,
        direction: str,
        price: float,
        close_time: datetime,
    ) -> None:
        self.logger.info(
            "%s breakout %s @ %.4f",
            state.name,
            direction.lower(),
            price,
            extra={
                "event": "strategy.orb.breakout",
                "strategy": self.name,
                "symbol": self.symbol,
                "stage": state.name,
                "direction": direction,
                "price": price,
                "cycles": state.cycles,
                "timestamp": close_time.isoformat(),
            },
        )

        side = "BUY" if direction.upper() == "UP" else "SELL"
        try:
            quantity = float(self.default_quantity)
        except Exception:
            quantity = 0.0

        if quantity <= 0:
            self.logger.warning(
                "ORB breakout signal skipped due to non-positive quantity",
                extra={"default_quantity": getattr(self, "default_quantity", None)},
            )
            return

        order_payload = {
            "side": side,
            "quantity": quantity,
            "reason": f"orb-{state.name.lower()}-{direction.lower()}-breakout",
            "metadata": {
                "strategy": self.name,
                "stage": state.name,
                "breakout_direction": direction,
                "price": float(price),
                "symbol": self.symbol,
                "interval": self.interval,
                "cycles": int(state.cycles),
            },
        }

        queued = self.queue_order(order_payload)
        if not queued:
            self.logger.warning(
                "ORB breakout order not queued due to guards",
                extra={
                    "cooldown_seconds": getattr(self, "cooldown_seconds", None),
                    "signal_frequency_seconds": getattr(self, "signal_frequency_seconds", None),
                    "breaker_tripped": getattr(self, "breaker_tripped", None),
                },
            )
            return

        try:
            self._signals_generated = getattr(self, "_signals_generated", 0) + 1
            self._telemetry_set_phase_status("signals", status="ready", status_code="signal_generated")
            self._telemetry_update_phase_metrics(
                "signals",
                signals_generated=self._signals_generated,
                last_signal_side=side,
                last_signal_quantity=quantity,
            )
            self._telemetry_log(
                "Dynamic ORB breakout signal queued",
                tone="positive",
                level="INFO",
                phase="signals",
                details={"stage": state.name, "direction": direction, "quantity": quantity},
            )
        except Exception:
            pass

    def _initialise_session_state(self) -> None:
        session_start = self._session_start
        for name, minutes, flag_attr in STAGE_CONFIG:
            enabled = bool(getattr(self, flag_attr, False))
            state = self._stage_states.get(name)
            if state is None:
                state = ORBStageState(name=name, minutes=minutes)
                self._stage_states[name] = state
            deadline = None
            if session_start is not None:
                deadline = session_start + timedelta(minutes=minutes)
            state.reset(enabled=enabled, deadline=deadline)
            if not enabled and name in self._latest_levels:
                self._latest_levels.pop(name, None)
        self.logger.info(
            "Session state initialised",
            extra={
                "event": "strategy.orb.session_init",
                "strategy": self.name,
                "symbol": self.symbol,
                "interval": self.interval,
                "session_start": self._session_start.isoformat() if self._session_start else None,
            },
        )

    def _ensure_session(self, close_time: datetime) -> None:
        start_clock, end_clock, tz_name = self._determine_session_template()
        tz = self._load_timezone(tz_name)
        local_dt = close_time.astimezone(tz)
        base_date = local_dt.date()
        start_local = datetime.combine(base_date, self._parse_clock(start_clock), tz)
        end_local = datetime.combine(base_date, self._parse_clock(end_clock), tz)
        if end_local <= start_local:
            end_local += timedelta(days=1)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)
        if (
            self._session_start is None
            or self._session_end is None
            or close_time < self._session_start
            or close_time >= self._session_end
            or tz != self._session_tz
        ):
            self._session_tz = tz
            self._session_start = start_utc
            self._session_end = end_utc
            self._initialise_session_state()
            self.logger.info(
                "Session window set",
                extra={
                    "event": "strategy.orb.session_window",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "interval": self.interval,
                    "tz": tz.key if hasattr(tz, "key") else str(tz),
                    "start": self._session_start.isoformat(),
                    "end": self._session_end.isoformat(),
                },
            )

    def _determine_session_template(self) -> tuple[str, str, str]:
        mode = (self.session_mode or "Auto-Detect").strip() or "Auto-Detect"
        range_str, tz_name = SESSION_PRESETS.get(
            mode, SESSION_PRESETS["Auto-Detect"]
        )
        if mode == "Custom":
            custom = (self.custom_session or range_str).strip()
            if custom and "-" in custom:
                range_str = custom
        start_clock, _, end_clock = range_str.partition("-")
        start_clock = start_clock or "0930"
        end_clock = end_clock or "1600"
        if self.enable_extended_hours:
            pre_market = (self.extended_pre_market or "0400-0930").split("-", 1)[0]
            after_hours = (self.extended_after_hours or "1600-2000").split("-", 1)[-1]
            if pre_market:
                start_clock = pre_market
            if after_hours:
                end_clock = after_hours
        return start_clock, end_clock, tz_name

    def _parse_clock(self, clock: str) -> dtime:
        text = clock.replace(":", "").strip()
        if len(text) != 4 or not text.isdigit():
            return dtime(hour=9, minute=30)
        hour = int(text[:2]) % 24
        minute = int(text[2:]) % 60
        return dtime(hour=hour, minute=minute)

    def _load_timezone(self, name: str) -> ZoneInfo:
        try:
            return ZoneInfo(name)
        except Exception:  # pragma: no cover - fallback
            self.logger.warning("Unknown timezone '%s', defaulting to UTC", name)
            return ZoneInfo("UTC")

    def _extract_close_time(self, candle: Mapping[str, Any]) -> Optional[datetime]:
        for key in ("close_time", "end", "timestamp"):
            candidate = candle.get(key)
            parsed = self._parse_timestamp(candidate)
            if parsed is not None:
                return parsed
        start_ts = self._parse_timestamp(candle.get("start"))
        if start_ts is not None:
            return start_ts + self._interval_delta
        return None

    def _parse_timestamp(self, value: Any) -> Optional[datetime]:
        if value is None:
            return None
        if isinstance(value, datetime):
            ts = value
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                ts = datetime.fromisoformat(text)
            except ValueError:
                return None
        else:
            try:
                ts = datetime.fromtimestamp(float(value), tz=timezone.utc)
            except Exception:
                return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)

    def _coerce_price(self, value: Any) -> Optional[float]:
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price):
            return None
        return price

