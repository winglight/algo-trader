from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Mapping, Optional

from src.common.market_data import MinuteBarAggregator
from src.market_data.history_chunks import load_history_with_backoff
from src.data_layer import DataSubscriptionRequest, get_data_source_manager
from src.common.market_data.aggregation import floor_timestamp as _floor_timestamp
from src.strategy.exit import ExitEvaluationResult, ExitMode

from .buy_the_dip import DEFAULT_INSTRUMENT_DETAILS
from .candle import CandleSubscriptionStrategy
from .indicator_utils import EmaTracker, RsiTracker, coerce_float, parse_timestamp
from .templates import StrategyTemplate


@dataclass
class FiveMinuteMomentumStrategy(CandleSubscriptionStrategy, StrategyTemplate):
    """Trend-following strategy combining H1 bias with 5m triggers."""

    name: str = "5m Momentum Trend Following"
    strategy_type: str = "five_minute_momentum"
    description: str = (
        "基于1分钟数据聚合多周期，利用EMA顺序与RSI确认趋势后，在5分钟图上寻找动能K线顺势入场"
    )
    symbol: str = "BTCUSDT"
    interval: str = "1m"
    history_limit: int = 6000
    default_quantity: int = 1
    cooldown_seconds: float = 300.0
    rsi_period: int = 14
    rsi_long_threshold: float = 55.0
    rsi_short_threshold: float = 45.0
    ema_touch_lookback: int = 3
    ema_touch_tolerance: float = 0.0015
    momentum_body_ratio: float = 0.6
    momentum_push_threshold: float = 0.001
    stop_buffer_pct: float = 0.0008
    risk_reward_ratio: float = 2.0
    bias_tolerance: float = 0.0005
    min_hourly_bars: int = 10
    min_five_bars: int = 40

    _aggregators: Dict[str, MinuteBarAggregator] = field(default_factory=dict, init=False, repr=False)
    _history: Dict[str, Deque[Dict[str, Any]]] = field(default_factory=dict, init=False, repr=False)
    _ema_5m: Dict[int, EmaTracker] = field(default_factory=dict, init=False, repr=False)
    _ema_1h: Dict[int, EmaTracker] = field(default_factory=dict, init=False, repr=False)
    _hourly_bias_value: Optional[str] = field(default=None, init=False, repr=False)
    _hourly_ema_values: Dict[int, Optional[float]] = field(default_factory=dict, init=False, repr=False)
    _five_ema_values: Dict[int, Optional[float]] = field(default_factory=dict, init=False, repr=False)
    _rsi_5m: RsiTracker = field(init=False, repr=False)
    _candles_since_touch_long: Optional[int] = field(default=None, init=False, repr=False)
    _candles_since_touch_short: Optional[int] = field(default=None, init=False, repr=False)
    _last_signal_monotonic: float = field(default=0.0, init=False, repr=False)
    _last_signal_bar: Optional[datetime] = field(default=None, init=False, repr=False)
    _history_replay_in_progress: bool = field(default=False, init=False, repr=False)
    _hourly_backfill_requested: bool = field(default=False, init=False, repr=False)
    _hourly_backfill_failed: bool = field(default=False, init=False, repr=False)
    _five_backfill_requested: bool = field(default=False, init=False, repr=False)
    _five_backfill_failed: bool = field(default=False, init=False, repr=False)
    _hourly_backfill_next_attempt: float = field(default=0.0, init=False, repr=False)
    _five_backfill_next_attempt: float = field(default=0.0, init=False, repr=False)
    _hourly_backfill_attempts: int = field(default=0, init=False, repr=False)
    _five_backfill_attempts: int = field(default=0, init=False, repr=False)
    _active_stop_loss: Optional[float] = field(default=None, init=False, repr=False)
    _active_take_profit: Optional[float] = field(default=None, init=False, repr=False)
    _exit_dispatched: bool = field(default=False, init=False, repr=False)
    summary_points: List[str] = field(default_factory=list, init=False)
    file_path: str = field(default="src/strategies/five_minute_momentum.py", init=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        self.default_quantity = max(1, int(self.default_quantity))
        self.cooldown_seconds = max(0.0, float(self.cooldown_seconds))
        self.rsi_period = max(2, int(self.rsi_period))
        self.rsi_long_threshold = float(self.rsi_long_threshold)
        self.rsi_short_threshold = float(self.rsi_short_threshold)
        self.ema_touch_lookback = max(1, int(self.ema_touch_lookback))
        self.ema_touch_tolerance = max(0.0, float(self.ema_touch_tolerance))
        self.momentum_body_ratio = max(0.0, min(1.0, float(self.momentum_body_ratio)))
        self.momentum_push_threshold = max(0.0, float(self.momentum_push_threshold))
        self.stop_buffer_pct = max(0.0, float(self.stop_buffer_pct))
        self.risk_reward_ratio = max(0.0, float(self.risk_reward_ratio))
        self.bias_tolerance = max(0.0, float(self.bias_tolerance))
        self.min_hourly_bars = max(1, int(self.min_hourly_bars))
        self.min_five_bars = max(1, int(self.min_five_bars))
        self.summary_points = [
            "自适应将1分钟原始数据聚合为5分钟和1小时K线",
            "以1小时EMA偏向筛选多空方向，并在5分钟EMA顺序与RSI共振时寻找动能K线",
            "自动计算EMA/结构止损与1:2盈亏比目标并结合冷却时间控制频率",
        ]
        self.file_path = "src/strategies/five_minute_momentum.py"
        self._setup_state()
        self._register_parameters()

    def _setup_state(self) -> None:
        symbol = (self.symbol or "").upper()
        self._aggregators = {
            "5m": MinuteBarAggregator("5m", symbol=symbol, interval_label="5m"),
            "1h": MinuteBarAggregator("1h", symbol=symbol, interval_label="1h"),
        }
        self._history = {"5m": deque(maxlen=600), "1h": deque(maxlen=600)}
        self._ema_5m = {period: EmaTracker(period) for period in (21, 50, 200)}
        self._ema_1h = {period: EmaTracker(period) for period in (21, 50, 200)}
        self._hourly_ema_values = {period: None for period in (21, 50, 200)}
        self._five_ema_values = {period: None for period in (21, 50, 200)}
        self._rsi_5m = RsiTracker(self.rsi_period)
        self._hourly_bias_value = None
        self._candles_since_touch_long = None
        self._candles_since_touch_short = None
        self._last_signal_monotonic = 0.0
        self._last_signal_bar = None
        self._active_stop_loss = None
        self._active_take_profit = None
        self._exit_dispatched = False

    def _register_parameters(self) -> None:
        symbol_default = (self.symbol or "").upper()
        definitions: Dict[str, Dict[str, Any]] = {
            "symbol": {
                "type": "str",
                "default": symbol_default,
                "label": "Symbol",
                "allow_null": True,
            },
            "default_quantity": {
                "type": "int",
                "default": self.default_quantity,
                "min": 1,
                "max": 100,
                "label": "Order Quantity",
            },
            "cooldown_seconds": {
                "type": "float",
                "default": self.cooldown_seconds,
                "min": 0.0,
                "max": 3600.0,
                "label": "Signal Cooldown (s)",
                "step": 5.0,
            },
            "rsi_period": {
                "type": "int",
                "default": self.rsi_period,
                "min": 5,
                "max": 50,
                "label": "RSI Period",
            },
            "rsi_long_threshold": {
                "type": "float",
                "default": self.rsi_long_threshold,
                "min": 45.0,
                "max": 70.0,
                "step": 0.5,
                "label": "RSI Long Threshold",
            },
            "rsi_short_threshold": {
                "type": "float",
                "default": self.rsi_short_threshold,
                "min": 30.0,
                "max": 55.0,
                "step": 0.5,
                "label": "RSI Short Threshold",
            },
            "ema_touch_lookback": {
                "type": "int",
                "default": self.ema_touch_lookback,
                "min": 1,
                "max": 6,
                "label": "EMA Touch Lookback (bars)",
            },
            "ema_touch_tolerance": {
                "type": "float",
                "default": self.ema_touch_tolerance,
                "min": 0.0,
                "max": 0.01,
                "step": 0.0005,
                "label": "EMA Touch Tolerance",
            },
            "momentum_body_ratio": {
                "type": "float",
                "default": self.momentum_body_ratio,
                "min": 0.2,
                "max": 0.9,
                "step": 0.05,
                "label": "Momentum Body Ratio",
            },
            "momentum_push_threshold": {
                "type": "float",
                "default": self.momentum_push_threshold,
                "min": 0.0005,
                "max": 0.01,
                "step": 0.0005,
                "label": "Close vs EMA Push Threshold",
            },
            "stop_buffer_pct": {
                "type": "float",
                "default": self.stop_buffer_pct,
                "min": 0.0,
                "max": 0.01,
                "step": 0.0005,
                "label": "Stop Buffer (%)",
            },
            "risk_reward_ratio": {
                "type": "float",
                "default": self.risk_reward_ratio,
                "min": 0.5,
                "max": 5.0,
                "step": 0.1,
                "label": "Risk Reward Ratio",
            },
            "bias_tolerance": {
                "type": "float",
                "default": self.bias_tolerance,
                "min": 0.0,
                "max": 0.01,
                "step": 0.0005,
                "label": "Hourly Bias Tolerance",
            },
        }
        self.set_parameter_definitions(definitions)

    def on_candle(self, candle: Mapping[str, Any]) -> None:
        normalized = self._coerce_source_candle(candle)
        if normalized is None:
            return
        closed = self._update_aggregations(normalized)
        for hourly in closed.get("1h", []):
            self._process_hourly(hourly)
        for five in closed.get("5m", []):
            self._process_five_minute(five)

    def _coerce_source_candle(self, candle: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            start = parse_timestamp(candle.get("start"))
            end = parse_timestamp(candle.get("end"))
        except Exception:
            self.logger.debug("Failed to parse candle timestamps", extra={"symbol": self.symbol})
            return None
        open_price = coerce_float(candle.get("open"), default=float("nan"))
        high_price = coerce_float(candle.get("high"), default=float("nan"))
        low_price = coerce_float(candle.get("low"), default=float("nan"))
        close_price = coerce_float(candle.get("close"), default=float("nan"))
        volume = coerce_float(candle.get("volume"), default=0.0)
        if not all(math.isfinite(value) for value in (open_price, high_price, low_price, close_price)):
            return None
        return {
            "start": start,
            "end": end,
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
            "volume": volume,
        }

    def _update_aggregations(self, candle: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
        record = {
            "timestamp": candle["end"],
            "open": candle["open"],
            "high": candle["high"],
            "low": candle["low"],
            "close": candle["close"],
            "volume": candle["volume"],
        }
        closed: Dict[str, List[Dict[str, Any]]] = {}
        for token, aggregator in self._aggregators.items():
            buckets = aggregator.push(record, close_hint=True)
            if not buckets:
                continue
            formatted: List[Dict[str, Any]] = []
            for bucket in buckets:
                formatted_bucket = self._format_bucket(bucket, token)
                self._history[token].append(formatted_bucket)
                formatted.append(formatted_bucket)
            closed[token] = formatted
        return closed

    def _backfill_history_from_data_layer(
        self, *, timeframe: str, min_bars: int, minutes_per_bar: int
    ) -> bool:
        try:
            manager = self._data_layer_manager or get_data_source_manager()
        except Exception:
            manager = None
        if manager is None:
            return False
        try:
            have = len(self._history.get(timeframe, []))
            missing = max(min_bars - have, 1)
            token = (timeframe or "").strip().lower()
            if token.endswith("m") and token[:-1].isdigit():
                delta = timedelta(minutes=int(token[:-1]))
            elif token.endswith("h") and token[:-1].isdigit():
                delta = timedelta(hours=int(token[:-1]))
            else:
                delta = timedelta(minutes=max(1, minutes_per_bar))
            now = datetime.now(timezone.utc)
            start = _floor_timestamp(now - (delta * missing), delta)
            request = DataSubscriptionRequest(
                channel=self._resolve_bar_channel(),
                symbol=self.symbol,
                interval=timeframe,
                options={"interval": timeframe, "start": start, "end": now},
            )
            config = self._history_replay_config()
            records = self._run_coro(
                load_history_with_backoff(
                    manager,
                    request,
                    start=start,
                    end=now,
                    interval=delta,
                    config=config,
                    logger=self.logger,
                )
            )
            if not records:
                return False
            ingested_before = len(self._history.get(timeframe, []))
            previous_replay_state = self._history_replay_in_progress
            self._history_replay_in_progress = True
            try:
                for item in list(records or [])[-self.history_limit :]:
                    if timeframe == self.interval:
                        normalized = self._coerce_source_candle(item)
                        if normalized is None:
                            continue
                        closed = self._update_aggregations(normalized)
                        for hourly in closed.get("1h", []):
                            self._process_hourly(hourly)
                        for five in closed.get("5m", []):
                            self._process_five_minute(five)
                        continue
                    try:
                        start_ts = parse_timestamp(item.get("timestamp") or item.get("start"))
                    except Exception:
                        start_ts = None
                    if not isinstance(start_ts, datetime):
                        continue
                    bucket = {
                        "start": start_ts,
                        "end": start_ts + delta,
                        "open": coerce_float(item.get("open")),
                        "high": coerce_float(item.get("high")),
                        "low": coerce_float(item.get("low")),
                        "close": coerce_float(item.get("close")),
                        "volume": coerce_float(item.get("volume"), default=0.0),
                        "interval": timeframe,
                    }
                    self._history[timeframe].append(bucket)
                    if timeframe == "1h":
                        self._process_hourly(bucket)
                    elif timeframe == "5m":
                        self._process_five_minute(bucket)
            finally:
                self._history_replay_in_progress = previous_replay_state
            return len(self._history.get(timeframe, [])) > ingested_before
        except Exception:
            self.logger.debug(
                "Backfill attempt failed", extra={"timeframe": timeframe, "symbol": self.symbol}, exc_info=True
            )
            return False

    def _format_bucket(self, bucket: Mapping[str, Any], interval: str) -> Dict[str, Any]:
        start = bucket.get("start")
        if not isinstance(start, datetime):
            start = parse_timestamp(start)
        end = bucket.get("end")
        if not isinstance(end, datetime):
            end = parse_timestamp(end)
        return {
            "start": start,
            "end": end,
            "open": coerce_float(bucket.get("open")),
            "high": coerce_float(bucket.get("high")),
            "low": coerce_float(bucket.get("low")),
            "close": coerce_float(bucket.get("close")),
            "volume": coerce_float(bucket.get("volume")),
            "interval": interval,
        }

    def _process_hourly(self, candle: Mapping[str, Any]) -> None:
        close_price = candle["close"]
        for period, tracker in self._ema_1h.items():
            self._hourly_ema_values[period] = tracker.update(close_price)
        ts = None
        try:
            ts = candle.get("end")
        except Exception:
            ts = None
        if len(self._history.get("1h", [])) < self.min_hourly_bars:
            if self._history_replay_in_progress:
                self._hourly_bias_value = None
                return
            now_monotonic = self._monotonic_now()
            if now_monotonic < self._hourly_backfill_next_attempt:
                self._hourly_bias_value = None
                return
            if not self._hourly_backfill_requested:
                self._hourly_backfill_requested = True
                try:
                    backfilled = self._backfill_history_from_data_layer(
                        timeframe="1h", min_bars=self.min_hourly_bars, minutes_per_bar=60
                    )
                finally:
                    self._hourly_backfill_requested = False
                if backfilled:
                    self._hourly_backfill_failed = False
                    self._hourly_backfill_attempts = 0
                    self._hourly_backfill_next_attempt = 0.0
                else:
                    self._hourly_backfill_failed = True
                    self._hourly_backfill_attempts += 1
                    base_delay = max(1.0, float(getattr(self, "history_retry_delay", 2.0)))
                    backoff = max(1.0, float(getattr(self, "history_retry_backoff", 2.0)))
                    delay = max(30.0, base_delay * (backoff ** max(0, self._hourly_backfill_attempts - 1)))
                    self._hourly_backfill_next_attempt = now_monotonic + delay
            if self._hourly_backfill_failed:
                self._telemetry_log_signal_waiting(
                    step="小时级别EMA",
                    reason="等待足够的1小时K线以确定趋势偏向",
                    metric=float(len(self._history.get("1h", []))),
                    threshold=float(self.min_hourly_bars),
                    comparison="bars",
                    details={
                        "timeframe": "1h",
                        "have_bars": len(self._history.get("1h", [])),
                        "need_bars": self.min_hourly_bars,
                        "symbol": self.symbol,
                    },
                    timestamp=ts,
                )
            self._hourly_bias_value = None
            return
        self._hourly_bias_value = self._derive_hourly_bias(close_price)

    def evaluate_exit_signal(
        self,
        position: float,
        entry_price: float | None,
        account_equity: float | None = None,
        bar: Mapping[str, Any] | None = None,
        is_dom: bool | None = None,
    ) -> ExitEvaluationResult | None:
        if self._active_stop_loss is None and self._active_take_profit is None:
            return super().evaluate_exit_signal(
                position=position,
                entry_price=entry_price,
                account_equity=account_equity,
                bar=bar,
                is_dom=is_dom,
            )
        return ExitEvaluationResult(
            stop_loss=self._active_stop_loss,
            take_profit=self._active_take_profit,
            changed=False,
            mode=ExitMode.FIXED_RR,
            details={"reason": "stored_levels"},
        )

    def _derive_hourly_bias(self, close_price: float) -> Optional[str]:
        ema21 = self._hourly_ema_values.get(21)
        ema50 = self._hourly_ema_values.get(50)
        ema200 = self._hourly_ema_values.get(200)
        if ema21 is None or ema50 is None:
            return None
        tolerance = abs(ema50) * self.bias_tolerance
        if ema21 - ema50 > tolerance and close_price > ema50:
            if ema200 is not None and ema50 < ema200:
                return None
            return "long"
        if ema50 - ema21 > tolerance and close_price < ema50:
            if ema200 is not None and ema50 > ema200:
                return None
            return "short"
        return None

    def _process_five_minute(self, candle: Mapping[str, Any]) -> None:
        close_price = candle["close"]
        for period, tracker in self._ema_5m.items():
            self._five_ema_values[period] = tracker.update(close_price)
        rsi_value = self._rsi_5m.update(close_price)
        ema21 = self._five_ema_values.get(21)
        ema50 = self._five_ema_values.get(50)
        ema200 = self._five_ema_values.get(200)
        ts = None
        try:
            ts = candle.get("end")
        except Exception:
            ts = None
        self._maybe_exit(candle)
        if ema21 is None or ema50 is None or ema200 is None:
            return
        self._update_touch_counters(candle, ema21, ema50, ema200)
        if len(self._history.get("5m", [])) < self.min_five_bars:
            if self._history_replay_in_progress:
                return
            now_monotonic = self._monotonic_now()
            if now_monotonic < self._five_backfill_next_attempt:
                return
            if not self._five_backfill_requested:
                self._five_backfill_requested = True
                try:
                    backfilled = self._backfill_history_from_data_layer(
                        timeframe="5m", min_bars=self.min_five_bars, minutes_per_bar=5
                    )
                finally:
                    self._five_backfill_requested = False
                if backfilled:
                    self._five_backfill_failed = False
                    self._five_backfill_attempts = 0
                    self._five_backfill_next_attempt = 0.0
                else:
                    self._five_backfill_failed = True
                    self._five_backfill_attempts += 1
                    base_delay = max(1.0, float(getattr(self, "history_retry_delay", 2.0)))
                    backoff = max(1.0, float(getattr(self, "history_retry_backoff", 2.0)))
                    delay = max(30.0, base_delay * (backoff ** max(0, self._five_backfill_attempts - 1)))
                    self._five_backfill_next_attempt = now_monotonic + delay
            if self._five_backfill_failed:
                self._telemetry_log_signal_waiting(
                    step="五分钟历史",
                    reason="等待足够的5分钟K线以计算RSI/EMA",
                    metric=float(len(self._history.get("5m", []))),
                    threshold=float(self.min_five_bars),
                    comparison="bars",
                    details={
                        "timeframe": "5m",
                        "have_bars": len(self._history.get("5m", [])),
                        "need_bars": self.min_five_bars,
                        "symbol": self.symbol,
                    },
                    timestamp=ts,
                )
            return
        if self._hourly_bias_value is None:
            ema21 = self._hourly_ema_values.get(21)
            ema50 = self._hourly_ema_values.get(50)
            ema200 = self._hourly_ema_values.get(200)
            tolerance = abs(ema50) * self.bias_tolerance if ema50 is not None else None
            bar_end_value = ts.isoformat() if isinstance(ts, datetime) else None
            ema21_minus_ema50 = (ema21 - ema50) if ema21 is not None and ema50 is not None else None
            ema50_minus_ema21 = (ema50 - ema21) if ema21 is not None and ema50 is not None else None
            close_minus_ema50 = (close_price - ema50) if ema50 is not None else None
            ema50_minus_ema200 = (ema50 - ema200) if ema50 is not None and ema200 is not None else None
            long_spread_gap = None
            short_spread_gap = None
            long_price_gap = None
            short_price_gap = None
            if tolerance is not None:
                if ema21_minus_ema50 is not None:
                    long_spread_gap = max(tolerance - ema21_minus_ema50, 0.0)
                if ema50_minus_ema21 is not None:
                    short_spread_gap = max(tolerance - ema50_minus_ema21, 0.0)
            if ema50 is not None:
                long_price_gap = max(ema50 - close_price, 0.0)
                short_price_gap = max(close_price - ema50, 0.0)
            long_ok = (
                ema21 is not None
                and ema50 is not None
                and close_price > ema50
                and (ema21 - ema50) > (tolerance or 0.0)
                and (ema200 is None or ema50 >= ema200)
            )
            short_ok = (
                ema21 is not None
                and ema50 is not None
                and close_price < ema50
                and (ema50 - ema21) > (tolerance or 0.0)
                and (ema200 is None or ema50 <= ema200)
            )
            detail_payload = {
                "symbol": self.symbol,
                "close": close_price,
                "ema21": ema21,
                "ema50": ema50,
                "ema200": ema200,
                "tolerance": tolerance,
                "bias_tolerance": self.bias_tolerance,
                "ema21_minus_ema50": ema21_minus_ema50,
                "ema50_minus_ema21": ema50_minus_ema21,
                "close_minus_ema50": close_minus_ema50,
                "ema50_minus_ema200": ema50_minus_ema200,
                "long_spread_gap": long_spread_gap,
                "short_spread_gap": short_spread_gap,
                "long_price_gap": long_price_gap,
                "short_price_gap": short_price_gap,
                "long_ok": long_ok,
                "short_ok": short_ok,
                "bar_end": bar_end_value,
            }
            self._telemetry_set_phase_status(
                self._PHASE_SIGNALS,
                status="running",
                status_code="conditions_not_met",
                status_reason="1小时趋势尚未确认",
                status_details=detail_payload,
                timestamp=ts,
            )
            self._telemetry_log_processing_step(
                step="趋势确认",
                metric=(
                    ema21_minus_ema50
                ),
                threshold=tolerance,
                comparison="ema21-ema50>=tolerance & close>ema50 & ema50>=ema200",
                passed=False,
                stage=self._PHASE_SIGNALS,
                details=detail_payload,
                timestamp=datetime.now(timezone.utc),
            )
            self._telemetry_log_phase_detail(
                phase=self._PHASE_SIGNALS,
                message="1小时趋势尚未确认",
                level="INFO",
                tone="neutral",
                details=detail_payload,
                timestamp=datetime.now(timezone.utc),
            )
            return
        if self._hourly_bias_value == "long":
            self._evaluate_long(candle, ema21, ema50, ema200, rsi_value)
        elif self._hourly_bias_value == "short":
            self._evaluate_short(candle, ema21, ema50, ema200, rsi_value)

    def _maybe_exit(self, candle: Mapping[str, Any]) -> None:
        price = self._coerce_float(candle.get("close"))
        if price is None:
            return
        risk = getattr(self, "risk_manager", None)
        position = 0.0
        entry_price: float | None = None
        if risk is not None:
            identifier = getattr(self, "identifier", None) or self.name
            try:
                state = risk.current_state(identifier)
            except Exception:
                state = None
            if isinstance(state, Mapping):
                try:
                    position = float(state.get("net_position", 0.0) or 0.0)
                except Exception:
                    position = 0.0
                try:
                    entry_value = state.get("avg_entry_price") or state.get("entry_price")
                    entry_price = float(entry_value) if entry_value is not None else None
                except Exception:
                    entry_price = None
        if abs(position) <= 1e-9:
            self._exit_dispatched = False
            self._active_stop_loss = None
            self._active_take_profit = None
            return
        exit_targets = self.evaluate_exit_signal(
            position=float(position),
            entry_price=entry_price,
            account_equity=getattr(self, "account_equity", None),
            bar=candle,
            is_dom=False,
        )
        if exit_targets is None:
            return
        stop_price = exit_targets.stop_loss
        take_profit = exit_targets.take_profit
        if stop_price is None and take_profit is None:
            return
        direction = 1.0 if position > 0 else -1.0
        triggered_sl = False
        triggered_tp = False
        if direction > 0:
            if stop_price is not None and price <= stop_price:
                triggered_sl = True
            if take_profit is not None and price >= take_profit:
                triggered_tp = True
        else:
            if stop_price is not None and price >= stop_price:
                triggered_sl = True
            if take_profit is not None and price <= take_profit:
                triggered_tp = True
        if not (triggered_sl or triggered_tp):
            return
        if getattr(self, "use_risk_service_exit", False):
            return
        if self._exit_dispatched:
            return
        qty = abs(position)
        exchange, sec_type = self._resolve_instrument(self.symbol)
        side = "SELL" if position > 0 else "BUY"
        reason = "five_minute_momentum_exit_tp" if triggered_tp else "five_minute_momentum_exit_sl"
        metadata: Dict[str, Any] = {
            "symbol": self.symbol,
            "entry_price": entry_price if entry_price is not None else None,
            "exit_mode": exit_targets.mode.value,
        }
        if stop_price is not None:
            metadata["evaluated_stop_loss"] = float(stop_price)
        if take_profit is not None:
            metadata["evaluated_take_profit"] = float(take_profit)
        order_payload: Dict[str, Any] = {
            "side": side,
            "quantity": float(qty),
            "order_type": "MARKET",
            "symbol": self.symbol,
            "exchange": exchange,
            "sec_type": sec_type,
            "reason": reason,
            "metadata": metadata,
        }
        if self.queue_order(order_payload):
            self._exit_dispatched = True
            try:
                trigger_label = "止盈" if triggered_tp else "止损"
                self._telemetry_log(
                    f"5m momentum {trigger_label}",
                    level="INFO",
                    tone="neutral",
                    phase=self._PHASE_SIGNALS,
                    details={"side": side, "quantity": float(qty)},
                    deduplicate=False,
                )
            except Exception:
                pass

    def _update_touch_counters(
        self,
        candle: Mapping[str, Any],
        ema21: float,
        ema50: float,
        ema200: float,
    ) -> None:
        tolerance = self.ema_touch_tolerance
        low = candle["low"]
        high = candle["high"]
        touched_long = False
        touched_short = False
        for value in (ema21, ema50, ema200):
            if value is None:
                continue
            if low <= value * (1 + tolerance):
                touched_long = True
            if high >= value * (1 - tolerance):
                touched_short = True
        if touched_long:
            self._candles_since_touch_long = 0
        elif self._candles_since_touch_long is not None:
            self._candles_since_touch_long += 1
            if self._candles_since_touch_long > self.ema_touch_lookback:
                self._candles_since_touch_long = None
        if touched_short:
            self._candles_since_touch_short = 0
        elif self._candles_since_touch_short is not None:
            self._candles_since_touch_short += 1
            if self._candles_since_touch_short > self.ema_touch_lookback:
                self._candles_since_touch_short = None

    def _evaluate_long(
        self,
        candle: Mapping[str, Any],
        ema21: float,
        ema50: float,
        ema200: float,
        rsi_value: Optional[float],
    ) -> None:
        body = candle["close"] - candle["open"]
        range_size = candle["high"] - candle["low"]
        body_ratio = (body / range_size) if range_size > 0 else 0.0
        push = (candle["close"] - (ema21 or 0.0)) / (ema21 or 1.0)
        entry_price = candle["close"]
        cond_touch = self._candles_since_touch_long is not None
        cond_rsi = rsi_value is not None and rsi_value >= self.rsi_long_threshold
        cond_ema = bool(ema21 > ema50 > ema200)
        cond_body_pos = body > 0
        cond_range = range_size > 0
        cond_body_ratio = body_ratio >= self.momentum_body_ratio
        cond_push = push >= self.momentum_push_threshold
        cond_cooldown = self._check_cooldown()
        stop_price = self._compute_long_stop(candle, ema21, ema50, ema200)
        cond_stop_ok = stop_price is not None and (entry_price - (stop_price or 0.0)) > 0
        all_pass = (
            cond_touch
            and cond_rsi
            and cond_ema
            and cond_body_pos
            and cond_range
            and cond_body_ratio
            and cond_push
            and cond_cooldown
            and cond_stop_ok
        )
        if not all_pass:
            evaluations = [
                {"condition": "touch_recent_ema", "current": self._candles_since_touch_long, "passed": cond_touch},
                {"condition": f"rsi>={self.rsi_long_threshold}", "current": rsi_value, "passed": cond_rsi},
                {"condition": "ema21>ema50>ema200", "current": {"ema21": ema21, "ema50": ema50, "ema200": ema200}, "passed": cond_ema},
                {"condition": "body>0", "current": body, "passed": cond_body_pos},
                {"condition": "range>0", "current": range_size, "passed": cond_range},
                {"condition": f"body_ratio>={self.momentum_body_ratio}", "current": body_ratio, "passed": cond_body_ratio},
                {"condition": f"push>={self.momentum_push_threshold}", "current": push, "passed": cond_push},
                {"condition": "cooldown_pass", "current": None, "passed": cond_cooldown},
                {"condition": "risk>0", "current": (entry_price - (stop_price or 0.0)) if stop_price is not None else None, "passed": cond_stop_ok},
            ]
            self._telemetry_set_phase_status(self._PHASE_SIGNALS, status="evaluated", status_code="conditions_checked")
            self._telemetry_log(
                "5m momentum long conditions evaluated",
                level="INFO",
                tone="neutral",
                phase=self._PHASE_SIGNALS,
                details={
                    "symbol": getattr(self, "symbol", "") or "",
                    "rsi": rsi_value,
                    "ema21": ema21,
                    "ema50": ema50,
                    "ema200": ema200,
                    "body": body,
                    "range": range_size,
                    "body_ratio": body_ratio,
                    "push": push,
                    "evaluations": evaluations,
                },
                deduplicate=False,
            )
            return
        risk = entry_price - (stop_price or 0.0)
        take_profit = (
            entry_price + risk * self.risk_reward_ratio if self.risk_reward_ratio > 0 else None
        )
        metrics = {
            "ema21": ema21,
            "ema50": ema50,
            "ema200": ema200,
            "rsi": rsi_value,
            "body_ratio": body_ratio,
            "push": push,
        }
        self._submit_order(
            side="BUY",
            entry=entry_price,
            stop=stop_price,
            target=take_profit,
            candle=candle,
            reason="five_minute_momentum_long",
            metrics=metrics,
            extra_tags={"hourly_bias": self._hourly_bias_value or "neutral"},
        )

    def _evaluate_short(
        self,
        candle: Mapping[str, Any],
        ema21: float,
        ema50: float,
        ema200: float,
        rsi_value: Optional[float],
    ) -> None:
        body = candle["close"] - candle["open"]
        range_size = candle["high"] - candle["low"]
        body_ratio = (abs(body) / range_size) if range_size > 0 else 0.0
        push = ((ema21 or 0.0) - candle["close"]) / (abs(ema21) or 1.0)
        entry_price = candle["close"]
        cond_touch = self._candles_since_touch_short is not None
        cond_rsi = rsi_value is not None and rsi_value <= self.rsi_short_threshold
        cond_ema = bool(ema21 < ema50 < ema200)
        cond_body_neg = body < 0
        cond_range = range_size > 0
        cond_body_ratio = body_ratio >= self.momentum_body_ratio
        cond_push = push >= self.momentum_push_threshold
        cond_cooldown = self._check_cooldown()
        stop_price = self._compute_short_stop(candle, ema21, ema50, ema200)
        cond_stop_ok = stop_price is not None and ((stop_price or 0.0) - entry_price) > 0
        all_pass = (
            cond_touch
            and cond_rsi
            and cond_ema
            and cond_body_neg
            and cond_range
            and cond_body_ratio
            and cond_push
            and cond_cooldown
            and cond_stop_ok
        )
        if not all_pass:
            evaluations = [
                {"condition": "touch_recent_ema", "current": self._candles_since_touch_short, "passed": cond_touch},
                {"condition": f"rsi<={self.rsi_short_threshold}", "current": rsi_value, "passed": cond_rsi},
                {"condition": "ema21<ema50<ema200", "current": {"ema21": ema21, "ema50": ema50, "ema200": ema200}, "passed": cond_ema},
                {"condition": "body<0", "current": body, "passed": cond_body_neg},
                {"condition": "range>0", "current": range_size, "passed": cond_range},
                {"condition": f"body_ratio>={self.momentum_body_ratio}", "current": body_ratio, "passed": cond_body_ratio},
                {"condition": f"push>={self.momentum_push_threshold}", "current": push, "passed": cond_push},
                {"condition": "cooldown_pass", "current": None, "passed": cond_cooldown},
                {"condition": "risk>0", "current": ((stop_price or 0.0) - entry_price) if stop_price is not None else None, "passed": cond_stop_ok},
            ]
            self._telemetry_set_phase_status(self._PHASE_SIGNALS, status="evaluated", status_code="conditions_checked")
            self._telemetry_log(
                "5m momentum short conditions evaluated",
                level="INFO",
                tone="neutral",
                phase=self._PHASE_SIGNALS,
                details={
                    "symbol": getattr(self, "symbol", "") or "",
                    "rsi": rsi_value,
                    "ema21": ema21,
                    "ema50": ema50,
                    "ema200": ema200,
                    "body": body,
                    "range": range_size,
                    "body_ratio": body_ratio,
                    "push": push,
                    "evaluations": evaluations,
                },
                deduplicate=False,
            )
            return
        risk = (stop_price or 0.0) - entry_price
        take_profit = (
            entry_price - risk * self.risk_reward_ratio if self.risk_reward_ratio > 0 else None
        )
        metrics = {
            "ema21": ema21,
            "ema50": ema50,
            "ema200": ema200,
            "rsi": rsi_value,
            "body_ratio": body_ratio,
            "push": push,
        }
        self._submit_order(
            side="SELL",
            entry=entry_price,
            stop=stop_price,
            target=take_profit,
            candle=candle,
            reason="five_minute_momentum_short",
            metrics=metrics,
            extra_tags={"hourly_bias": self._hourly_bias_value or "neutral"},
        )

    def _check_cooldown(self) -> bool:
        if self.cooldown_seconds <= 0:
            return True
        now = time.monotonic()
        if now - self._last_signal_monotonic < self.cooldown_seconds:
            return False
        return True

    def _compute_long_stop(
        self, candle: Mapping[str, Any], ema21: float, ema50: float, ema200: float
    ) -> Optional[float]:
        buffer = candle["close"] * self.stop_buffer_pct
        anchors = [candle["low"]]
        for value in (ema21, ema50, ema200):
            if value is not None:
                anchors.append(value)
        stop = min(anchors) - buffer
        return stop if stop > 0 else None

    def _compute_short_stop(
        self, candle: Mapping[str, Any], ema21: float, ema50: float, ema200: float
    ) -> Optional[float]:
        buffer = candle["close"] * self.stop_buffer_pct
        anchors = [candle["high"]]
        for value in (ema21, ema50, ema200):
            if value is not None:
                anchors.append(value)
        stop = max(anchors) + buffer
        return stop if stop > 0 else None

    def _submit_order(
        self,
        *,
        side: str,
        entry: float,
        stop: Optional[float],
        target: Optional[float],
        candle: Mapping[str, Any],
        reason: str,
        metrics: Mapping[str, Optional[float]],
        extra_tags: Optional[Mapping[str, Any]] = None,
    ) -> None:
        risk_manager = getattr(self, "risk_manager", None)
        if risk_manager is not None:
            checker = getattr(risk_manager, "check_circuit_breaker_before_new_order", None)
            if callable(checker):
                try:
                    ok, reason_text = checker()
                except Exception:
                    self.logger.exception("Risk manager check failed")
                    return
                if not ok:
                    message = "Risk breaker blocked order"
                    if reason_text:
                        message = f"{message}: {reason_text}"
                    self.logger.warning(
                        message,
                        extra={
                            "event": "strategy.signal.risk_blocked",
                            "strategy": self.name,
                            "symbol": self.symbol,
                            "side": side,
                        },
                    )
                    return
        quantity = self._determine_quantity(entry)
        if quantity <= 0:
            return
        exchange, sec_type = self._resolve_instrument(self.symbol)
        metadata: Dict[str, Any] = {
            "entry_price": float(entry),
            "interval_end": candle["end"].isoformat(),
        }
        if stop is not None and stop > 0:
            metadata["stop_loss"] = float(stop)
        if target is not None and target > 0:
            metadata["take_profit"] = float(target)
        self._record_stop_levels_telemetry(stop, target)
        for key, value in metrics.items():
            if value is None:
                continue
            metadata[key] = float(value)
        if extra_tags:
            for key, value in extra_tags.items():
                metadata[key] = value
        order_payload = {
            "side": side,
            "quantity": float(quantity),
            "order_type": "MARKET",
            "symbol": self.symbol,
            "exchange": exchange,
            "sec_type": sec_type,
            "reason": reason,
            "metadata": metadata,
        }
        if not self.queue_order(order_payload):
            self.logger.warning(
                "Failed to queue five-minute momentum order",
                extra={
                    "event": "strategy.order.queue_failed",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "side": side,
                    "quantity": quantity,
                },
            )
            return
        self._active_stop_loss = float(stop) if stop is not None and stop > 0 else None
        self._active_take_profit = float(target) if target is not None and target > 0 else None
        self._exit_dispatched = False
        self._last_signal_monotonic = time.monotonic()
        self._last_signal_bar = candle["end"]
        log_extra = {
            "event": "strategy.order.signal",
            "strategy": self.name,
            "symbol": self.symbol,
            "side": side,
            "quantity": float(quantity),
            "entry_price": float(entry),
        }
        if stop is not None and stop > 0:
            log_extra["stop_loss"] = float(stop)
        if target is not None and target > 0:
            log_extra["take_profit"] = float(target)
        self.logger.info("Five-minute momentum order queued", extra=log_extra)

    def _record_stop_levels_telemetry(
        self, stop: Optional[float], target: Optional[float]
    ) -> None:
        telemetry = getattr(self, "runtime_telemetry", None)
        if telemetry is None:
            return
        try:
            telemetry.record_stop_levels(
                self._telemetry_strategy_id(),
                stop_loss_enabled=stop is not None,
                stop_loss_price=stop,
                take_profit_enabled=target is not None,
                take_profit_price=target,
            )
        except Exception:
            self.logger.exception("Failed to record stop levels telemetry")

    def _determine_quantity(self, price: float) -> int:
        return max(1, int(self.default_quantity))

    def _resolve_instrument(self, symbol: str) -> tuple[str, str]:
        base = (symbol or "").upper()
        if base in DEFAULT_INSTRUMENT_DETAILS:
            details = DEFAULT_INSTRUMENT_DETAILS[base]
            return details.get("exchange", "CME"), details.get("sec_type", "FUT")
        for key, details in DEFAULT_INSTRUMENT_DETAILS.items():
            if base.startswith(key):
                return details.get("exchange", "CME"), details.get("sec_type", "FUT")
        return "SMART", "STK"
