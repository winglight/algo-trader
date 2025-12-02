"""Dynamic Opening Range Breakout strategy with stage telemetry caching."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from statistics import mean
from typing import Any, Dict, Iterable, Mapping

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
    ("enable_orb5_signals", "bool", "Enable ORB 5-Min", {}),
    ("enable_orb15_signals", "bool", "Enable ORB 15-Min", {}),
    ("enable_orb30_signals", "bool", "Enable ORB 30-Min", {}),
    ("enable_orb60_signals", "bool", "Enable ORB 60-Min", {}),
    (
        "session_mode",
        "string",
        "Session Preset",
        {
            "options": [
                "Auto-Detect",
                "New-York",
                "London",
                "Tokyo",
                "Sydney",
                "Frankfurt",
                "Custom",
            ]
        },
    ),
    ("custom_session", "session", "Custom Session Hours", {}),
    ("enable_extended_hours", "bool", "Include Extended Hours", {}),
    ("extended_pre_market", "session", "Pre-Market Session", {}),
    ("extended_after_hours", "session", "After-Hours Session", {}),
    ("enable_breakout", "bool", "Enable Breakout Detection", {}),
    ("enable_retest", "bool", "Enable Retest Tracking", {}),
    (
        "breakout_buffer",
        "float",
        "Breakout Buffer (%)",
        {"min": 0.0, "max": 5.0, "step": 0.1},
    ),
    (
        "retest_buffer",
        "float",
        "Retest Buffer (%)",
        {"min": 0.0, "max": 5.0, "step": 0.1},
    ),
    (
        "atr_length",
        "int",
        "ATR Lookback",
        {"min": 5, "max": 50},
    ),
    (
        "atr_multiplier",
        "float",
        "ATR Multiplier",
        {"min": 0.5, "max": 3.0, "step": 0.1},
    ),
    (
        "volume_ma_length",
        "int",
        "Volume MA Length",
        {"min": 1, "max": 200},
    ),
    (
        "volume_multiplier",
        "float",
        "Volume Multiplier",
        {"min": 0.5, "step": 0.1},
    ),
    (
        "strong_volume_multiplier",
        "float",
        "Strong Volume Multiplier",
        {"min": 1.0, "step": 0.1},
    ),
    (
        "fixed_risk",
        "float",
        "Fixed Risk ($)",
        {"min": 10.0, "max": 10000.0},
    ),
    (
        "risk_pct",
        "float",
        "Risk Percentage (%)",
        {"min": 0.1, "max": 5.0, "step": 0.1},
    ),
]


def _coerce_float(value: Any, default: float = float("nan")) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    if math.isfinite(numeric):
        return numeric
    return default


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_timestamp(value: Any) -> datetime | None:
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


def _parse_session_window(value: str) -> tuple[dtime, dtime]:
    try:
        start_text, end_text = value.split("-", 1)
        start_hour = max(0, min(23, int(start_text[:2])))
        start_minute = max(0, min(59, int(start_text[2:4])))
        end_hour = max(0, min(23, int(end_text[:2])))
        end_minute = max(0, min(59, int(end_text[2:4])))
        return dtime(start_hour, start_minute), dtime(end_hour, end_minute)
    except Exception:
        return dtime(9, 30), dtime(16, 0)


def _moving_average_volume(candles: Iterable[Mapping[str, Any]], length: int) -> float | None:
    volumes: list[float] = []
    for candle in candles:
        volume = _coerce_float(candle.get("volume"), float("nan"))
        if math.isfinite(volume):
            volumes.append(volume)
    if not volumes:
        return None
    window = volumes[-max(1, length) :]
    if not window:
        return None
    return mean(window)


def _calculate_atr(candles: Iterable[Mapping[str, Any]], length: int) -> float | None:
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    for candle in candles:
        high = _coerce_float(candle.get("high"), float("nan"))
        low = _coerce_float(candle.get("low"), float("nan"))
        close = _coerce_float(candle.get("close"), float("nan"))
        if not (math.isfinite(high) and math.isfinite(low) and math.isfinite(close)):
            continue
        highs.append(high)
        lows.append(low)
        closes.append(close)
    periods = min(len(highs), len(lows), len(closes))
    length = max(1, min(length, periods))
    if periods < 2 or length < 1:
        return None
    true_ranges: list[float] = []
    for index in range(1, periods):
        current_high = highs[index]
        current_low = lows[index]
        previous_close = closes[index - 1]
        tr = max(
            current_high - current_low,
            abs(current_high - previous_close),
            abs(current_low - previous_close),
        )
        true_ranges.append(tr)
    if not true_ranges:
        return None
    window = true_ranges[-length:]
    return sum(window) / len(window)


def _interval_to_minutes(interval: str) -> int:
    text = (interval or "1m").strip().lower()
    if text.endswith("ms"):
        return 1
    if text.endswith("s"):
        seconds = _coerce_int(text[:-1], 1)
        return max(1, seconds // 60) or 1
    if text.endswith("m"):
        return max(1, _coerce_int(text[:-1], 1))
    if text.endswith("h"):
        hours = _coerce_int(text[:-1], 1)
        return max(1, hours * 60)
    if text.endswith("d"):
        days = _coerce_int(text[:-1], 1)
        return max(1, days * 1440)
    return max(1, _coerce_int(text, 1))


def _format_telemetry_timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


@dataclass
class ORBStageState:
    """State container for a single ORB stage."""

    name: str
    minutes: int
    candles_required: int
    enabled: bool = True
    range_high: float | None = None
    range_low: float | None = None
    completed_at: datetime | None = None
    last_candle_time: datetime | None = None
    total_volume: float = 0.0
    candles_processed: int = 0
    breakout_up: int = 0
    breakout_down: int = 0
    retests: int = 0
    failures: int = 0
    active_breakout: str | None = None
    signal_at: datetime | None = None
    last_signal_code: str | None = None
    entry_dispatched_at: datetime | None = None
    range_pct: float | None = None
    atr_ratio: float | None = None
    volume_ratio: float | None = None
    last_error: str | None = None
    last_metrics: Dict[str, Any] = field(default_factory=dict)
    last_log_snapshot: Dict[str, Any] = field(default_factory=dict, repr=False)
    last_position_open: bool | None = field(default=None, repr=False)

    def reset(self, enabled: bool, candles_required: int) -> None:
        self.enabled = enabled
        self.candles_required = max(1, candles_required)
        self.range_high = None
        self.range_low = None
        self.completed_at = None
        self.last_candle_time = None
        self.total_volume = 0.0
        self.candles_processed = 0
        self.breakout_up = 0
        self.breakout_down = 0
        self.retests = 0
        self.failures = 0
        self.active_breakout = None
        self.signal_at = None
        self.last_signal_code = None
        self.entry_dispatched_at = None
        self.range_pct = None
        self.atr_ratio = None
        self.volume_ratio = None
        self.last_error = None
        self.last_metrics.clear()
        self.last_log_snapshot.clear()
        self.last_position_open = None

    @property
    def complete(self) -> bool:
        return self.completed_at is not None

    @property
    def range_value(self) -> float | None:
        if self.range_high is None or self.range_low is None:
            return None
        return self.range_high - self.range_low

    def consume(
        self,
        *,
        high: float,
        low: float,
        close: float,
        volume: float,
        close_time: datetime,
    ) -> bool:
        if not self.enabled or self.completed_at is not None:
            return False
        changed = False
        previous_high = self.range_high
        previous_low = self.range_low
        if math.isfinite(high):
            self.range_high = high if previous_high is None else max(previous_high, high)
        if math.isfinite(low):
            self.range_low = low if previous_low is None else min(previous_low, low)
        if self.range_high != previous_high or self.range_low != previous_low:
            changed = True
        self.total_volume += max(0.0, volume)
        self.candles_processed += 1
        self.last_candle_time = close_time
        if self.candles_processed >= self.candles_required:
            self.completed_at = close_time
            range_value = self.range_value
            if range_value is not None and self.range_low and self.range_low > 0:
                self.range_pct = (range_value / self.range_low) * 100.0
            else:
                self.range_pct = None
            self.last_error = None
            changed = True
        return changed

    def update_indicators(
        self, *, atr: float | None, avg_volume: float | None
    ) -> bool:
        updated = False
        range_value = self.range_value
        atr_ratio = None
        if range_value is not None and atr and atr > 0:
            atr_ratio = range_value / atr
        if atr_ratio != self.atr_ratio:
            self.atr_ratio = atr_ratio
            updated = True
        stage_avg_volume = (
            (self.total_volume / self.candles_processed)
            if self.candles_processed
            else None
        )
        volume_ratio = None
        if stage_avg_volume is not None and avg_volume and avg_volume > 0:
            volume_ratio = stage_avg_volume / avg_volume
        if volume_ratio != self.volume_ratio:
            self.volume_ratio = volume_ratio
            updated = True
        return updated

    def evaluate_breakout(
        self,
        close_price: float,
        breakout_buffer: float,
        retest_buffer: float,
        *,
        enable_retest: bool,
    ) -> bool:
        if not self.complete or self.range_high is None or self.range_low is None:
            return False
        changed = False
        upper_trigger = self.range_high * (1.0 + breakout_buffer / 100.0)
        lower_trigger = self.range_low * (1.0 - breakout_buffer / 100.0)
        if close_price >= upper_trigger:
            if self.active_breakout != "up":
                self.breakout_up += 1
                self.active_breakout = "up"
                self.last_error = None
                changed = True
        elif close_price <= lower_trigger:
            if self.active_breakout != "down":
                self.breakout_down += 1
                self.active_breakout = "down"
                self.last_error = None
                changed = True
        else:
            if not enable_retest:
                if self.active_breakout is not None and (
                    close_price <= self.range_low or close_price >= self.range_high
                ):
                    self.failures += 1
                    self.active_breakout = None
                    self.last_error = "breakout_failed"
                    changed = True
                return changed
            if self.active_breakout == "up":
                retest_threshold = self.range_high * (1.0 - retest_buffer / 100.0)
                if close_price <= retest_threshold:
                    self.retests += 1
                    self.active_breakout = "retest_up"
                    self.last_error = None
                    changed = True
                elif close_price <= self.range_low:
                    self.failures += 1
                    self.active_breakout = None
                    self.last_error = "breakout_failed"
                    changed = True
            elif self.active_breakout == "down":
                retest_threshold = self.range_low * (1.0 + retest_buffer / 100.0)
                if close_price >= retest_threshold:
                    self.retests += 1
                    self.active_breakout = "retest_down"
                    self.last_error = None
                    changed = True
                elif close_price >= self.range_high:
                    self.failures += 1
                    self.active_breakout = None
                    self.last_error = "breakout_failed"
                    changed = True
            elif self.active_breakout in {"retest_up", "retest_down"}:
                if close_price >= upper_trigger or close_price <= lower_trigger:
                    self.failures += 1
                    self.active_breakout = None
                    self.last_error = "breakout_failed"
                    changed = True
        return changed

    def pipeline_status(self) -> str:
        if not self.enabled:
            return "disabled"
        if not self.complete:
            return "awaiting_range"
        if self.active_breakout is None:
            return "awaiting_breakout"
        if self.active_breakout in {"up", "down"}:
            return f"breakout_{self.active_breakout}"
        if self.active_breakout in {"retest_up", "retest_down"}:
            return self.active_breakout
        return "awaiting_breakout"

    def metrics_snapshot(self) -> Dict[str, Any]:
        return {
            f"{self.name}.range": self.range_value,
            f"{self.name}.range_pct": self.range_pct,
            f"{self.name}.atr_ratio": self.atr_ratio,
            f"{self.name}.volume_ratio": self.volume_ratio,
            f"{self.name}.breakouts_up": self.breakout_up,
            f"{self.name}.breakouts_down": self.breakout_down,
            f"{self.name}.retests": self.retests,
            f"{self.name}.failures": self.failures,
        }

    def telemetry_payload(self) -> Dict[str, Any]:
        snapshot = self.metrics_snapshot()
        snapshot.update(
            {
                "stage": self.name,
                "complete": self.complete,
                "completed_at": _format_telemetry_timestamp(self.completed_at),
                "breakout_state": self.active_breakout,
                "signal_at": _format_telemetry_timestamp(self.signal_at),
                "last_signal_code": self.last_signal_code,
                "entry_dispatched_at": _format_telemetry_timestamp(
                    self.entry_dispatched_at
                ),
                "last_error": self.last_error,
                "pipeline_status": self.pipeline_status(),
            }
        )
        return snapshot

    def log_payload(self) -> Dict[str, Any]:
        payload = self.telemetry_payload()
        payload.update(
            {
                "minutes": self.minutes,
                "candles_required": self.candles_required,
                "enabled": self.enabled,
                "candles_processed": self.candles_processed,
                "range_high": self.range_high,
                "range_low": self.range_low,
                "range_pct": self.range_pct,
                "atr_ratio": self.atr_ratio,
                "volume_ratio": self.volume_ratio,
                "breakouts_up": self.breakout_up,
                "breakouts_down": self.breakout_down,
                "retests": self.retests,
                "failures": self.failures,
                "signal_at": _format_telemetry_timestamp(self.signal_at),
                "last_signal_code": self.last_signal_code,
                "entry_dispatched_at": _format_telemetry_timestamp(
                    self.entry_dispatched_at
                ),
            }
        )
        payload["completed_at"] = _format_telemetry_timestamp(self.completed_at)
        return payload


@dataclass
class DynamicORBStrategy(CandleSubscriptionStrategy, StrategyTemplate):
    """Opening Range Breakout strategy with configurable multi-stage levels."""

    name: str = "Dynamic ORB Breakout"
    strategy_type: str = "dynamic_orb_breakout"
    description: str = (
        "跟踪5/15/30/60分钟开盘区间，实时缓存阶段数据并输出突破/回测统计"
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
    breakout_buffer: float = 0.2
    retest_buffer: float = 0.0
    atr_length: int = 14
    atr_multiplier: float = 1.5
    volume_ma_length: int = 20
    volume_multiplier: float = 1.0
    strong_volume_multiplier: float = 1.5
    fixed_risk: float = 200.0
    risk_pct: float = 1.0

    _session_tz: ZoneInfo = field(init=False, repr=False)
    _session_open_clock: dtime = field(init=False, repr=False)
    _session_close_clock: dtime = field(init=False, repr=False)
    _current_session: date | None = field(default=None, init=False, repr=False)
    _stage_cache: Dict[str, ORBStageState] = field(
        default_factory=dict, init=False, repr=False
    )
    _base_interval_minutes: int = field(default=5, init=False, repr=False)
    _stage_sequence: list[str] = field(default_factory=list, init=False, repr=False)
    _stage_progress_index: int = field(default=0, init=False, repr=False)
    _progression_completed_at: datetime | None = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self._base_interval_minutes = _interval_to_minutes(self.interval)
        self._configure_session()
        self._initialise_stage_cache()
        self._register_parameters()

    # ------------------------------------------------------------------
    def _sync_required_market_streams(self) -> None:  # noqa: D401 - base override
        if getattr(self, "required_market_data_streams", None) != ("bar",):
            self.required_market_data_streams = ("bar",)

    # ------------------------------------------------------------------
    def _configure_session(self) -> None:
        preset = SESSION_PRESETS.get(self.session_mode, SESSION_PRESETS["Auto-Detect"])
        window_text, tz_name = preset
        if self.session_mode == "Custom":
            window_text = (self.custom_session or preset[0]).strip() or preset[0]
        start_clock, end_clock = _parse_session_window(window_text)
        try:
            self._session_tz = ZoneInfo(tz_name)
        except Exception:  # pragma: no cover - fallback to UTC
            self._session_tz = ZoneInfo("UTC")
        self._session_open_clock = start_clock
        self._session_close_clock = end_clock

    # ------------------------------------------------------------------
    def _initialise_stage_cache(self) -> None:
        self._stage_cache.clear()
        for name, minutes, flag in STAGE_CONFIG:
            enabled = bool(getattr(self, flag, True))
            candles_required = max(1, math.ceil(minutes / self._base_interval_minutes))
            self._stage_cache[name] = ORBStageState(
                name=name,
                minutes=minutes,
                candles_required=candles_required,
                enabled=enabled,
            )
        self._current_session = None
        self._refresh_stage_progression()

    # ------------------------------------------------------------------
    def _reset_stage_state(self, session_date: date) -> None:
        for name, minutes, flag in STAGE_CONFIG:
            enabled = bool(getattr(self, flag, True))
            candles_required = max(1, math.ceil(minutes / self._base_interval_minutes))
            stage = self._stage_cache.setdefault(
                name,
                ORBStageState(
                    name=name,
                    minutes=minutes,
                    candles_required=candles_required,
                    enabled=enabled,
                ),
            )
            stage.reset(enabled, candles_required)
        self._refresh_stage_progression()
        self._telemetry_log(
            "Reset ORB stage cache",
            phase=self._PHASE_AGGREGATION,
            deduplicate=False,
            details={
                "session_date": session_date.isoformat(),
                "stages": [stage.name for stage in self._stage_cache.values()],
            },
        )

    # ------------------------------------------------------------------
    def _register_parameters(self) -> None:
        definitions: Dict[str, Dict[str, Any]] = {}
        for name, type_name, label, extra in INPUT_PARAMETER_METADATA:
            metadata = {"type": type_name, "label": label}
            metadata.update(extra)
            current_value = getattr(self, name, None)
            if current_value is not None:
                metadata.setdefault("default", current_value)
            definitions[name] = metadata
        self.set_parameter_definitions(definitions)

    # ------------------------------------------------------------------
    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        applied = super().apply_parameter_updates(updates)
        if not applied:
            return applied
        stage_flags = {
            "enable_orb5_signals",
            "enable_orb15_signals",
            "enable_orb30_signals",
            "enable_orb60_signals",
        }
        if stage_flags.intersection(applied):
            for name, minutes, flag in STAGE_CONFIG:
                stage = self._stage_cache.get(name)
                if stage is None:
                    continue
                enabled = bool(getattr(self, flag, True))
                candles_required = max(
                    1, math.ceil(minutes / self._base_interval_minutes)
                )
                stage.reset(enabled, candles_required)
            self._refresh_stage_progression()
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
            self._configure_session()
            self._current_session = None
        self._register_parameters()
        return applied

    # ------------------------------------------------------------------
    def _refresh_stage_progression(self) -> None:
        self._stage_sequence = [
            name for name, _, _ in STAGE_CONFIG if self._stage_cache[name].enabled
        ]
        self._stage_progress_index = 0
        self._progression_completed_at = None

    # ------------------------------------------------------------------
    def _next_expected_stage(self) -> str | None:
        if 0 <= self._stage_progress_index < len(self._stage_sequence):
            return self._stage_sequence[self._stage_progress_index]
        return None

    # ------------------------------------------------------------------
    def _previous_stages_have_signals(self, stage_name: str) -> bool:
        if stage_name not in self._stage_sequence:
            return False
        target_index = self._stage_sequence.index(stage_name)
        for prior_stage_name in self._stage_sequence[:target_index]:
            prior_stage = self._stage_cache.get(prior_stage_name)
            if prior_stage is None or prior_stage.signal_at is None:
                return False
        return True

    # ------------------------------------------------------------------
    def _mark_stage_signal(
        self, stage: ORBStageState, timestamp: datetime, status_code: str | None
    ) -> bool:
        if status_code not in {"breakout_up", "breakout_down", "breakout_retest"}:
            return False
        stage.signal_at = timestamp
        stage.last_signal_code = status_code
        return True

    # ------------------------------------------------------------------
    def _advance_stage_progression(self, stage_name: str, timestamp: datetime) -> bool:
        expected = self._next_expected_stage()
        if expected != stage_name:
            return False
        if not self._previous_stages_have_signals(stage_name):
            return False
        self._stage_progress_index += 1
        if self._stage_progress_index >= len(self._stage_sequence):
            self._progression_completed_at = timestamp
            return True
        return False

    # ------------------------------------------------------------------
    def _ensure_session(self, close_time: datetime) -> None:
        local_dt = close_time.astimezone(self._session_tz)
        session_date = local_dt.date()
        if self._current_session == session_date:
            return
        self._current_session = session_date
        self._reset_stage_state(session_date)

    # ------------------------------------------------------------------
    def on_candle(self, candle: Mapping[str, Any]) -> None:  # noqa: D401 - event hook
        if not bool(candle.get("is_closed", True)):
            return
        close_time = _parse_timestamp(
            candle.get("close_time")
            or candle.get("timestamp")
            or candle.get("end")
            or candle.get("time")
        )
        if close_time is None:
            return
        high = _coerce_float(candle.get("high"), float("nan"))
        low = _coerce_float(candle.get("low"), float("nan"))
        close_price = _coerce_float(candle.get("close"), float("nan"))
        volume = _coerce_float(candle.get("volume"), 0.0)
        if not (
            math.isfinite(high)
            and math.isfinite(low)
            and math.isfinite(close_price)
        ):
            return
        self._ensure_session(close_time)
        candles = self.get_candles()
        atr_value = _calculate_atr(candles, int(self.atr_length))
        avg_volume = _moving_average_volume(candles, int(self.volume_ma_length))
        position_open = abs(self._current_position()) > 0.0
        for name, _, _ in STAGE_CONFIG:
            stage = self._stage_cache.get(name)
            if stage is None:
                continue
            stage_changed = stage.consume(
                high=high,
                low=low,
                close=close_price,
                volume=volume,
                close_time=close_time,
            )
            if stage.complete:
                stage_changed |= stage.update_indicators(
                    atr=atr_value, avg_volume=avg_volume
                )
                if self.enable_breakout:
                    stage_changed |= stage.evaluate_breakout(
                        close_price,
                        self.breakout_buffer,
                        self.retest_buffer,
                        enable_retest=self.enable_retest,
                    )
            if stage_changed:
                self._publish_stage_update(stage, close_time, position_open)

    # ------------------------------------------------------------------
    def _publish_stage_update(
        self, stage: ORBStageState, close_time: datetime, position_open: bool
    ) -> None:
        payload = stage.log_payload()
        snapshot_for_log = dict(payload)
        previous_snapshot = stage.last_log_snapshot
        changed_keys = {
            key
            for key, value in snapshot_for_log.items()
            if previous_snapshot.get(key) != value
        }
        changed_keys.update(key for key in previous_snapshot.keys() if key not in snapshot_for_log)
        indicator_only_keys = {
            "atr_ratio",
            "volume_ratio",
            f"{stage.name}.atr_ratio",
            f"{stage.name}.volume_ratio",
        }
        position_changed = (
            stage.last_position_open is not None
            and stage.last_position_open != position_open
        )
        should_log = not previous_snapshot
        if not should_log:
            if changed_keys - indicator_only_keys:
                should_log = True
            elif position_changed:
                should_log = True
        if should_log:
            details = dict(snapshot_for_log)
            details["timestamp"] = close_time.isoformat()
            status_code, cause_code = self._stage_event_codes(
                stage, previous_snapshot, snapshot_for_log
            )
            if status_code:
                details["status_code"] = status_code
            if cause_code:
                details["cause_code"] = cause_code
            details.setdefault("status", stage.pipeline_status())
            details["stage_event"] = True
            details["stage"] = stage.name
            expected_stage = self._next_expected_stage()
            signal_recorded = self._mark_stage_signal(
                stage, close_time, status_code
            )
            if signal_recorded:
                details["stage_signal_recorded"] = True
                details["expected_stage"] = expected_stage
            else:
                details["stage_signal_recorded"] = False
            self._telemetry_log(
                f"{stage.name} stage updated",
                phase=self._PHASE_SIGNALS,
                deduplicate=False,
                details=details,
            )
            stage.last_log_snapshot = snapshot_for_log
            stage.last_position_open = position_open
            progression_complete = False
            if signal_recorded:
                progression_complete = self._advance_stage_progression(
                    stage.name, close_time
                )
            ready_for_entry = (
                self._dispatch_event is not None
                and not position_open
                and progression_complete
                and status_code in {"breakout_up", "breakout_down"}
            )
            details["stage_progress_pointer"] = self._stage_progress_index
            details["progression_complete"] = progression_complete
            details["entry_trigger"] = ready_for_entry
            details["stage_signal_only"] = signal_recorded and not ready_for_entry
            if ready_for_entry:
                side = "BUY" if status_code == "breakout_up" else "SELL"
                quantity = max(1, int(self.default_quantity))
                stage.entry_dispatched_at = close_time
                order_payload: Dict[str, Any] = {
                    "side": side,
                    "quantity": float(quantity),
                    "order_type": "MARKET",
                    "symbol": self.symbol,
                    "reason": f"orb_breakout_{stage.name.lower()}",
                    "metadata": {
                        "stage": stage.name,
                        "range_high": float(stage.range_high or 0.0),
                        "range_low": float(stage.range_low or 0.0),
                        "atr_ratio": float(stage.atr_ratio or 0.0)
                        if stage.atr_ratio is not None
                        else None,
                        "volume_ratio": float(stage.volume_ratio or 0.0)
                        if stage.volume_ratio is not None
                        else None,
                        "breakout_state": stage.active_breakout,
                        "status_code": status_code,
                        "cause_code": cause_code,
                        "timestamp": close_time.isoformat(),
                        "quantity": float(quantity),
                        "stage_progress_index": self._stage_progress_index,
                        "progression_completed_at": _format_telemetry_timestamp(
                            self._progression_completed_at
                        ),
                    },
                }
                risk_manager = getattr(self, "risk_manager", None)
                if risk_manager is not None:
                    checker = getattr(
                        risk_manager, "check_circuit_breaker_before_new_order", None
                    )
                    if callable(checker):
                        try:
                            allowed, reason = checker()
                        except Exception:
                            allowed, reason = False, "risk_check_failed"
                        if not allowed:
                            self._telemetry_log(
                                "Risk manager blocked ORB breakout",
                                level="WARN",
                                tone="warning",
                                phase=self._PHASE_DISPATCH,
                                details={"stage": stage.name, "reason": reason},
                            )
                            return
                queued = self.queue_order(order_payload)
                if queued:
                    self._telemetry_log(
                        "Queued ORB breakout order",
                        level="INFO",
                        tone="positive",
                        phase=self._PHASE_DISPATCH,
                        details={
                            "stage": stage.name,
                            "side": side,
                            "quantity": float(quantity),
                            "entry_trigger": True,
                        },
                        deduplicate=False,
                    )
                else:
                    self._telemetry_log(
                        "Failed to queue ORB breakout order",
                        level="WARN",
                        tone="warning",
                        phase=self._PHASE_DISPATCH,
                        details={
                            "stage": stage.name,
                            "side": side,
                            "quantity": float(quantity),
                            "entry_trigger": True,
                        },
                        deduplicate=False,
                    )
        snapshot = stage.telemetry_payload()
        if snapshot != stage.last_metrics:
            stage_cache_snapshot: list[dict[str, Any]] = []
            for name, _, _ in STAGE_CONFIG:
                cached_stage = self._stage_cache.get(name)
                if cached_stage is None:
                    continue
                stage_cache_snapshot.append(cached_stage.log_payload())
            self._telemetry_update_phase_metrics(
                self._PHASE_AGGREGATION,
                snapshot,
                stage_cache=stage_cache_snapshot,
            )
            enriched = dict(snapshot)
            enriched["stage_cache"] = stage_cache_snapshot
            stage.last_metrics = enriched

    def _stage_event_codes(
        self,
        stage: ORBStageState,
        previous: Mapping[str, Any],
        current: Mapping[str, Any],
    ) -> tuple[str | None, str | None]:
        status_code: str | None = None
        cause_code: str | None = None
        stage_key = stage.name.lower()
        if current.get("complete") and not previous.get("complete"):
            status_code = "stage_completed"
            cause_code = f"orb/{stage_key}_complete"
        elif previous.get("breakouts_up") != current.get("breakouts_up"):
            status_code = "breakout_up"
            cause_code = f"orb/{stage_key}_breakout_up"
        elif previous.get("breakouts_down") != current.get("breakouts_down"):
            status_code = "breakout_down"
            cause_code = f"orb/{stage_key}_breakout_down"
        elif previous.get("retests") != current.get("retests"):
            status_code = "breakout_retest"
            cause_code = f"orb/{stage_key}_retest"
        elif previous.get("failures") != current.get("failures"):
            status_code = "breakout_failure"
            cause_code = f"orb/{stage_key}_failure"
        return status_code, cause_code
