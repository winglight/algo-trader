"""K-line driven buy-the-dip strategy tuned for MNQ mean-reversion setups."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from statistics import mean
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence

from zoneinfo import ZoneInfo

from src.strategy.types import StrategyIdentifier

from .buy_the_dip import DEFAULT_INSTRUMENT_DETAILS
from .candle import CandleSubscriptionStrategy

_ET = ZoneInfo("America/New_York")


def _to_datetime(value: Any) -> datetime | None:
    """Convert various candle timestamp formats to aware UTC datetimes."""

    if value is None:
        return None
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, (int, float)):
        if abs(value) > 10_000_000_000:  # assume nanoseconds
            ts = datetime.fromtimestamp(float(value) / 1_000_000_000, tz=timezone.utc)
        else:
            ts = datetime.fromtimestamp(float(value), tz=timezone.utc)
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
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    else:
        return None
    return ts.astimezone(timezone.utc)


@dataclass
class BuyTheDipKStrategy(CandleSubscriptionStrategy):
    """Buy the dip strategy using VWAP/ATR/RSI filters on K-line data."""

    name: str = "Buy The Dip K"
    identifier: StrategyIdentifier = "buy_the_dip_k"
    description: str = (
        "订阅统一K线数据，结合VWAP、ATR、RSI与成交量差分确认短期超跌反弹信号。"
    )
    symbol: str = "MNQ"
    interval: str = "1m"
    history_limit: int = 360
    default_quantity: int = 1
    cooldown_seconds: float = 120.0
    atr_period: int = 14
    atr_multiplier: float = 1.5
    rsi_period: int = 14
    rsi_threshold: float = 25.0
    volume_ma_period: int = 20
    volume_multiplier: float = 1.5
    cvd_window: int = 50
    require_cvd_divergence: bool = True
    entry_offset_points: float = 2.0
    stop_loss_points: float = 12.0
    take_profit_points: float = 15.0
    max_trades_per_session: int = 3
    session_windows: Sequence[tuple[int, int]] = ((570, 630), (900, 960))  # minutes in ET

    _last_signal_time: float = field(default=0.0, init=False, repr=False)
    _last_order_payload: Optional[Dict[str, Any]] = field(
        default=None, init=False, repr=False
    )
    _signals_today: int = field(default=0, init=False, repr=False)
    _current_session_day: Optional[date] = field(default=None, init=False, repr=False)

    summary_points: List[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:  # noqa: D401 - defer docstring to base
        super().__post_init__()
        self._normalise_parameters()
        self.summary_points = [
            "基于统一K线序列计算VWAP、ATR、RSI与均量，识别超跌环境",  # noqa: E501
            "价格跌破VWAP下轨且RSI、成交量与CVD背离满足条件时触发买入",  # noqa: E501
            "内置冷却/日内次数与风控检查，统一通过队列下单执行",  # noqa: E501
        ]
        self.file_path = "src/strategies/buy_the_dip_k.py"
        self._register_parameters()

    # ------------------------------------------------------------------
    def _normalise_parameters(self) -> None:
        self.symbol = (self.symbol or "").upper()
        self.default_quantity = max(1, int(self.default_quantity))
        self.cooldown_seconds = max(0.0, float(self.cooldown_seconds))
        self.atr_period = max(2, int(self.atr_period))
        self.atr_multiplier = max(0.1, float(self.atr_multiplier))
        self.rsi_period = max(2, int(self.rsi_period))
        self.rsi_threshold = max(0.0, min(100.0, float(self.rsi_threshold)))
        self.volume_ma_period = max(5, int(self.volume_ma_period))
        self.volume_multiplier = max(0.5, float(self.volume_multiplier))
        self.cvd_window = max(10, int(self.cvd_window))
        self.entry_offset_points = max(0.0, float(self.entry_offset_points))
        self.stop_loss_points = max(0.0, float(self.stop_loss_points))
        self.take_profit_points = max(0.0, float(self.take_profit_points))
        self.max_trades_per_session = max(1, int(self.max_trades_per_session))
        normalized_windows: List[tuple[int, int]] = []
        for window in self.session_windows:
            if not isinstance(window, Sequence) or len(window) != 2:
                continue
            start, end = window
            try:
                start_min = int(start)
                end_min = int(end)
            except (TypeError, ValueError):
                continue
            if end_min <= start_min:
                continue
            normalized_windows.append((start_min, end_min))
        self.session_windows = tuple(sorted(set(normalized_windows)))

    # ------------------------------------------------------------------
    def _register_parameters(self) -> None:
        definitions: MutableMapping[str, Mapping[str, Any]] = {
            "symbol": {
                "type": "str",
                "allow_null": True,
                "default": self.symbol,
                "label": "Symbol",
                "description": "订阅与交易的标的代码。",
            },
            "default_quantity": {
                "type": "int",
                "default": self.default_quantity,
                "min": 1,
                "max": 200,
                "label": "Order Quantity",
            },
            "cooldown_seconds": {
                "type": "float",
                "default": self.cooldown_seconds,
                "min": 0.0,
                "max": 1800.0,
                "label": "Signal Cooldown (s)",
                "step": 5.0,
            },
            "atr_period": {
                "type": "int",
                "default": self.atr_period,
                "min": 5,
                "max": 100,
                "label": "ATR Period",
            },
            "atr_multiplier": {
                "type": "float",
                "default": self.atr_multiplier,
                "min": 0.5,
                "max": 5.0,
                "step": 0.1,
                "label": "ATR Multiplier",
            },
            "rsi_period": {
                "type": "int",
                "default": self.rsi_period,
                "min": 5,
                "max": 50,
                "label": "RSI Period",
            },
            "rsi_threshold": {
                "type": "float",
                "default": self.rsi_threshold,
                "min": 5.0,
                "max": 60.0,
                "label": "RSI Oversold Threshold",
            },
            "volume_ma_period": {
                "type": "int",
                "default": self.volume_ma_period,
                "min": 5,
                "max": 100,
                "label": "Volume SMA Period",
            },
            "volume_multiplier": {
                "type": "float",
                "default": self.volume_multiplier,
                "min": 0.5,
                "max": 5.0,
                "step": 0.1,
                "label": "Volume Surge Multiplier",
            },
            "cvd_window": {
                "type": "int",
                "default": self.cvd_window,
                "min": 10,
                "max": 200,
                "label": "CVD Window",
            },
            "require_cvd_divergence": {
                "type": "bool",
                "default": self.require_cvd_divergence,
                "label": "Require CVD Divergence",
            },
            "entry_offset_points": {
                "type": "float",
                "default": self.entry_offset_points,
                "min": 0.0,
                "max": 10.0,
                "label": "Entry Offset",
            },
            "stop_loss_points": {
                "type": "float",
                "default": self.stop_loss_points,
                "min": 0.0,
                "max": 100.0,
                "label": "Stop Loss Offset",
            },
            "take_profit_points": {
                "type": "float",
                "default": self.take_profit_points,
                "min": 0.0,
                "max": 200.0,
                "label": "Take Profit Offset",
            },
            "max_trades_per_session": {
                "type": "int",
                "default": self.max_trades_per_session,
                "min": 1,
                "max": 10,
                "label": "Daily Trade Limit",
            },
        }
        self.set_parameter_definitions(definitions)

    # ------------------------------------------------------------------
    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        previous_symbol = self.symbol
        applied = super().apply_parameter_updates(updates)
        if "session_windows" in updates:
            raw_windows = updates["session_windows"]
            if isinstance(raw_windows, Sequence):
                self.session_windows = tuple(
                    (int(start), int(end)) for start, end in raw_windows  # type: ignore[misc]
                )
        self._normalise_parameters()
        if "symbol" in applied:
            if "symbol" in updates:
                applied["symbol"] = updates["symbol"]
            if self.symbol != previous_symbol and self.active and self._use_unified_data:
                try:
                    self._teardown_unified_subscription()
                    self._ensure_unified_subscription()
                except Exception:  # pragma: no cover - defensive logging
                    self.logger.exception("Failed to resubscribe after symbol change")
        return applied

    # ------------------------------------------------------------------
    def on_candle(self, candle: Mapping[str, Any]) -> None:  # noqa: D401 - event hook
        context = self._build_signal_context()
        if context is None:
            return
        timestamp = context["timestamp"]
        if timestamp is not None and not self._within_session(timestamp):
            return
        now = self._now()
        if self.cooldown_seconds > 0 and (now - self._last_signal_time) < self.cooldown_seconds:
            return
        if not self._check_session_limits(timestamp):
            return
        if not self._validate_conditions(context):
            return
        self._trigger_entry(context, candle)

    # ------------------------------------------------------------------
    def _build_signal_context(self) -> Optional[Dict[str, Any]]:
        candles = [
            item
            for item in self.get_candles()
            if bool(item.get("is_closed", True))
        ]
        required = max(self.atr_period + 1, self.volume_ma_period + 1, self.cvd_window + 2)
        if len(candles) < required:
            return None
        processed: List[MutableMapping[str, Any]] = []
        for raw in candles:
            try:
                close = float(raw.get("close"))
                open_ = float(raw.get("open", close))
                high = float(raw.get("high", close))
                low = float(raw.get("low", close))
                volume = float(raw.get("volume", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if any(math.isnan(value) for value in (close, open_, high, low, volume)):
                continue
            timestamp = (
                _to_datetime(raw.get("interval_end"))
                or _to_datetime(raw.get("interval_end_ns"))
                or _to_datetime(raw.get("ts"))
                or _to_datetime(raw.get("timestamp"))
            )
            processed.append(
                {
                    "open": open_,
                    "close": close,
                    "high": high,
                    "low": low,
                    "volume": volume,
                    "timestamp": timestamp,
                }
            )
        if len(processed) < required:
            return None
        closes = [item["close"] for item in processed]
        highs = [item["high"] for item in processed]
        lows = [item["low"] for item in processed]
        volumes = [item["volume"] for item in processed]
        times = [item["timestamp"] for item in processed]
        atr_series = self._compute_atr(highs, lows, closes, self.atr_period)
        atr = atr_series[-1]
        if atr is None or atr <= 0:
            return None
        rsi_series = self._compute_rsi(closes, self.rsi_period)
        rsi_value = rsi_series[-1]
        if rsi_value is None:
            return None
        vwap = self._compute_vwap(closes, volumes)
        volume_avg = self._compute_volume_average(volumes)
        cvd_series = self._compute_cvd(
            [item["open"] for item in processed], closes, volumes
        )
        cvd_divergence = self._compute_cvd_divergence(closes, cvd_series)
        context = {
            "price": closes[-1],
            "atr": atr,
            "rsi": rsi_value,
            "vwap": vwap,
            "volume": volumes[-1],
            "volume_avg": volume_avg,
            "timestamp": times[-1],
            "cvd_series": cvd_series,
            "cvd_divergence": cvd_divergence,
            "low": lows[-1],
        }
        return context

    # ------------------------------------------------------------------
    def _within_session(self, timestamp: datetime) -> bool:
        if not self.session_windows:
            return True
        local = timestamp.astimezone(_ET)
        minutes = local.hour * 60 + local.minute
        return any(start <= minutes < end for start, end in self.session_windows)

    # ------------------------------------------------------------------
    def _check_session_limits(self, timestamp: datetime | None) -> bool:
        if timestamp is None:
            return True
        session_day = timestamp.astimezone(_ET).date()
        if self._current_session_day != session_day:
            self._current_session_day = session_day
            self._signals_today = 0
        return self._signals_today < self.max_trades_per_session

    # ------------------------------------------------------------------
    def _validate_conditions(self, context: Mapping[str, Any]) -> bool:
        price = float(context.get("price", 0.0))
        atr = float(context.get("atr", 0.0))
        rsi_value = float(context.get("rsi", 50.0))
        vwap = float(context.get("vwap", 0.0))
        volume = float(context.get("volume", 0.0))
        volume_avg = float(context.get("volume_avg", 0.0))
        cvd_divergence = bool(context.get("cvd_divergence", False))
        if price <= 0 or atr <= 0 or vwap <= 0:
            return False
        band = vwap - self.atr_multiplier * atr
        conditions = [
            price <= band,
            rsi_value <= self.rsi_threshold,
            volume_avg > 0 and volume >= volume_avg * self.volume_multiplier,
        ]
        if self.require_cvd_divergence:
            conditions.append(cvd_divergence)
        return all(conditions)

    # ------------------------------------------------------------------
    def _trigger_entry(self, context: Mapping[str, Any], candle: Mapping[str, Any]) -> None:
        queue = getattr(self, "queue_manager", None)
        if queue is None:
            self.logger.warning("Queue manager dependency missing; skip entry")
            return
        risk = getattr(self, "risk_manager", None)
        if risk is not None:
            checker = getattr(risk, "check_circuit_breaker_before_new_order", None)
            if callable(checker):
                try:
                    permitted, reason = checker()
                except Exception:  # pragma: no cover - defensive risk failure
                    self.logger.exception("Risk manager check failed")
                    return
                if not permitted:
                    message = "Risk breaker blocked order"
                    if reason:
                        message = f"{message}: {reason}"
                    self.logger.warning(message)
                    return
        last_price = float(context["price"])
        signal_low = float(context.get("low", last_price))
        entry_price = signal_low + self.entry_offset_points
        entry_price = max(entry_price, last_price)
        quantity = self._determine_quantity(entry_price)
        if quantity <= 0:
            return
        exchange, sec_type = self._resolve_instrument(self.symbol)
        stop_price = (
            entry_price - self.stop_loss_points if self.stop_loss_points > 0 else None
        )
        take_profit = (
            entry_price + self.take_profit_points if self.take_profit_points > 0 else None
        )
        payload = {
            "strategy": self.name,
            "symbol": self.symbol,
            "action": "BUY",
            "qty": quantity,
            "type": "LIMIT",
            "price": float(entry_price),
            "exchange": exchange,
            "sec_type": sec_type,
            "meta": {
                "stop_loss": stop_price,
                "take_profit": take_profit,
                "atr": float(context.get("atr", 0.0)),
                "rsi": float(context.get("rsi", 0.0)),
                "vwap": float(context.get("vwap", 0.0)),
                "volume": float(context.get("volume", 0.0)),
                "volume_avg": float(context.get("volume_avg", 0.0)),
                "cvd_divergence": bool(context.get("cvd_divergence", False)),
                "reference_close": last_price,
                "reference_low": signal_low,
                "interval_end_ns": candle.get("interval_end_ns"),
            },
        }
        try:
            task_id = queue.add_task("strategy_order", payload)
        except Exception as exc:  # pragma: no cover - queue failure
            self.logger.error("Failed to enqueue order: %s", exc)
            return
        self._last_signal_time = self._now()
        self._signals_today += 1
        self._last_order_payload = payload
        self.logger.info(
            "Buy-the-dip-K order queued",
            task_id=task_id,
            price=entry_price,
            qty=quantity,
            atr=context.get("atr"),
            rsi=context.get("rsi"),
            vwap=context.get("vwap"),
        )

    # ------------------------------------------------------------------
    def _determine_quantity(self, price: float) -> int:
        return max(1, int(self.default_quantity))

    # ------------------------------------------------------------------
    def _resolve_instrument(self, symbol: str) -> tuple[str, str]:
        base = symbol.upper()
        if base in DEFAULT_INSTRUMENT_DETAILS:
            details = DEFAULT_INSTRUMENT_DETAILS[base]
            return details.get("exchange", "CME"), details.get("sec_type", "FUT")
        for key, details in DEFAULT_INSTRUMENT_DETAILS.items():
            if base.startswith(key):
                return details.get("exchange", "CME"), details.get("sec_type", "FUT")
        return "SMART", "STK"

    # ------------------------------------------------------------------
    def _compute_atr(
        self, highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int
    ) -> List[Optional[float]]:
        length = len(closes)
        results: List[Optional[float]] = []
        if length == 0 or period <= 0:
            return [None] * length
        prev_close = closes[0]
        trs: List[float] = []
        for high, low, close in zip(highs, lows, closes):
            true_range = max(high - low, abs(high - prev_close), abs(low - prev_close))
            trs.append(true_range)
            prev_close = close
        window: List[float] = []
        for index, tr in enumerate(trs):
            window.append(tr)
            if len(window) > period:
                window.pop(0)
            if index + 1 >= period:
                results.append(sum(window) / len(window))
            else:
                results.append(None)
        return results

    # ------------------------------------------------------------------
    def _compute_vwap(self, closes: Sequence[float], volumes: Sequence[float]) -> float:
        if not closes or not volumes:
            return 0.0
        total_volume = sum(volumes)
        if total_volume <= 0:
            return closes[-1]
        weighted = sum(price * volume for price, volume in zip(closes, volumes))
        return weighted / total_volume

    # ------------------------------------------------------------------
    def _compute_volume_average(self, volumes: Sequence[float]) -> float:
        if not volumes:
            return 0.0
        window = list(volumes[-self.volume_ma_period :])
        if len(window) < 2:
            return 0.0
        return mean(window[:-1]) if len(window) > 1 else window[0]

    # ------------------------------------------------------------------
    def _compute_rsi(self, closes: Sequence[float], period: int) -> List[Optional[float]]:
        length = len(closes)
        if length == 0:
            return []
        if period <= 0 or length <= period:
            return [50.0 for _ in closes]
        gains = [0.0] * (length - 1)
        losses = [0.0] * (length - 1)
        for index in range(1, length):
            delta = closes[index] - closes[index - 1]
            gains[index - 1] = max(delta, 0.0)
            losses[index - 1] = max(-delta, 0.0)
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period
        rsis: List[Optional[float]] = [None] * length

        def compute(gain: float, loss: float) -> float:
            if loss == 0:
                return 100.0 if gain > 0 else 50.0
            rs = gain / loss
            return 100 - (100 / (1 + rs))

        first_rsi = compute(avg_gain, avg_loss)
        rsis[period] = first_rsi
        for index in range(period + 1, length):
            gain = gains[index - 1]
            loss = losses[index - 1]
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period
            rsis[index] = compute(avg_gain, avg_loss)
        for index in range(period):
            rsis[index] = first_rsi
        return [
            max(0.0, min(100.0, value if value is not None else 50.0))
            for value in rsis
        ]

    # ------------------------------------------------------------------
    def _compute_cvd(
        self, opens: Iterable[float], closes: Iterable[float], volumes: Iterable[float]
    ) -> List[float]:
        cumulative = 0.0
        series: List[float] = []
        for open_, close, volume in zip(opens, closes, volumes):
            direction = 0.0
            if close > open_:
                direction = 1.0
            elif close < open_:
                direction = -1.0
            cumulative += direction * volume
            series.append(cumulative)
        return series

    # ------------------------------------------------------------------
    def _compute_cvd_divergence(self, closes: Sequence[float], cvd_series: Sequence[float]) -> bool:
        if not closes or not cvd_series:
            return False
        window = min(self.cvd_window, len(closes) - 1)
        if window <= 1:
            return False
        price_window = closes[-window:]
        cvd_window_values = cvd_series[-window:]
        if len(price_window) < 2 or len(cvd_window_values) < 2:
            return False
        price_lower_low = price_window[-1] <= min(price_window[:-1])
        cvd_lower_low = cvd_window_values[-1] <= min(cvd_window_values[:-1])
        return price_lower_low and not cvd_lower_low

    def _now(self) -> float:
        return time.time()

