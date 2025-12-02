"""Momentum-support buy-the-dip strategy using unified candle data."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional
from src.common.market_data.aggregation import floor_timestamp as _floor_timestamp
from src.data_layer import DataSubscriptionRequest, get_data_source_manager
from src.market_data.history_chunks import load_history_with_backoff

from .candle import CandleSubscriptionStrategy
from .templates import StrategyTemplate

DEFAULT_FUTURE_TICKS: Mapping[str, float] = {
    "ES": 0.25,
    "MES": 0.25,
    "NQ": 0.25,
    "MNQ": 0.25,
    "YM": 1.0,
    "MYM": 1.0,
    "RTY": 0.1,
    "M2K": 0.1,
    "VX": 0.05,
}


DEFAULT_INSTRUMENT_DETAILS: Mapping[str, Mapping[str, str]] = {
    "ES": {"exchange": "CME", "sec_type": "FUT"},
    "MES": {"exchange": "CME", "sec_type": "FUT"},
    "NQ": {"exchange": "CME", "sec_type": "FUT"},
    "MNQ": {"exchange": "CME", "sec_type": "FUT"},
    "YM": {"exchange": "CBOT", "sec_type": "FUT"},
    "MYM": {"exchange": "CBOT", "sec_type": "FUT"},
    "RTY": {"exchange": "CME", "sec_type": "FUT"},
    "M2K": {"exchange": "CME", "sec_type": "FUT"},
    "VX": {"exchange": "CFE", "sec_type": "FUT"},
}


@dataclass
class BuyTheDipStrategy(CandleSubscriptionStrategy, StrategyTemplate):
    """Buy when price pulls back to support but momentum/flow turn positive."""

    name: str = "Buy The Dip"
    strategy_type = "buy_the_dip"
    description: str = (
        "当价格回踩短期均线且动量指标恢复向上时自动买入，结合成交量差确认买盘"
    )
    symbol: str = "ES"
    interval: str = "1m"
    history_limit: int = 240
    default_quantity: int = 1
    cooldown_seconds: float = 120.0
    rsi_period: int = 14
    rsi_oversold: float = 35.0
    ma_fast_period: int = 20
    ma_slow_period: int = 50
    dip_threshold: float = 0.001
    cvd_window: int = 20
    cvd_z_entry: float = 0.0
    stop_loss_ticks: float = 10.0
    take_profit_ticks: float = 16.0
    trend_tolerance: float = 0.001
    _history_backfill_requested: bool = field(default=False, init=False, repr=False)
    _last_order_payload: Optional[Dict[str, Any]] = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        self.default_quantity = max(1, int(self.default_quantity))
        self.cooldown_seconds = max(0.0, float(self.cooldown_seconds))
        self.rsi_period = max(2, int(self.rsi_period))
        self.rsi_oversold = float(self.rsi_oversold)
        self.ma_fast_period = max(2, int(self.ma_fast_period))
        self.ma_slow_period = max(self.ma_fast_period + 1, int(self.ma_slow_period))
        self.dip_threshold = max(0.0, float(self.dip_threshold))
        self.cvd_window = max(5, int(self.cvd_window))
        self.cvd_z_entry = float(self.cvd_z_entry)
        self.stop_loss_ticks = max(0.0, float(self.stop_loss_ticks))
        self.take_profit_ticks = max(0.0, float(self.take_profit_ticks))
        self.trend_tolerance = max(0.0, float(self.trend_tolerance))
        self.summary_points = [
            "订阅统一K线数据并计算RSI、均线乖离与CVD z-score",
            "价格跌破快线、RSI超卖且CVD转正时触发买入",
            "通过冷却期与风控参数控制重复信号，队列统一执行",
        ]
        self.file_path = "src/strategies/buy_the_dip.py"
        self._register_parameters()

    # ------------------------------------------------------------------
    def _register_parameters(self) -> None:
        symbol_default = (self.symbol or "").upper()
        definitions = {
            "symbol": {
                "type": "str",
                "allow_null": True,
                "default": symbol_default,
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
            "signal_frequency_seconds": {
                "type": "float",
                "default": getattr(self, "signal_frequency_seconds", 0.0),
                "min": 0.0,
                "max": 3600.0,
                "label": "Execution Frequency (s)",
                "step": 5.0,
            },
            "max_loss_streak": {
                "type": "int",
                "default": getattr(self, "max_loss_streak", 3),
                "min": 1,
                "max": 10,
                "label": "Breaker Loss Streak",
            },
            "rsi_period": {
                "type": "int",
                "default": self.rsi_period,
                "min": 5,
                "max": 50,
                "label": "RSI Period",
            },
            "rsi_oversold": {
                "type": "float",
                "default": self.rsi_oversold,
                "min": 5.0,
                "max": 60.0,
                "label": "RSI Oversold Threshold",
            },
            "ma_fast_period": {
                "type": "int",
                "default": self.ma_fast_period,
                "min": 5,
                "max": 100,
                "label": "Fast MA Period",
            },
            "ma_slow_period": {
                "type": "int",
                "default": self.ma_slow_period,
                "min": 10,
                "max": 200,
                "label": "Slow MA Period",
            },
            "dip_threshold": {
                "type": "float",
                "default": self.dip_threshold,
                "min": 0.0005,
                "max": 0.05,
                "label": "MA Pullback Threshold",
                "description": "价格低于快线的最小回调比例 (0.001=0.1%)。",
                "step": 0.0005,
            },
            "cvd_window": {
                "type": "int",
                "default": self.cvd_window,
                "min": 10,
                "max": 200,
                "label": "CVD Window",
            },
            "cvd_z_entry": {
                "type": "float",
                "default": self.cvd_z_entry,
                "min": -5.0,
                "max": 5.0,
                "label": "CVD Z-score Threshold",
            },
            "stop_loss_ticks": {
                "type": "float",
                "default": self.stop_loss_ticks,
                "min": 0.0,
                "max": 100.0,
                "label": "Stop Loss (ticks)",
                "step": 0.25,
            },
            "take_profit_ticks": {
                "type": "float",
                "default": self.take_profit_ticks,
                "min": 0.0,
                "max": 200.0,
                "label": "Take Profit (ticks)",
                "step": 0.25,
            },
            "trend_tolerance": {
                "type": "float",
                "default": self.trend_tolerance,
                "min": 0.0,
                "max": 0.01,
                "label": "Trend Tolerance",
                "description": "允许快慢线之间的最大回撤百分比 (0.001=0.1%)。",
                "step": 0.0005,
            },
        }
        self.set_parameter_definitions(definitions)

    # ------------------------------------------------------------------
    def apply_parameter_updates(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        previous_symbol = self.symbol
        applied = super().apply_parameter_updates(updates)
        if "symbol" in applied:
            if "symbol" in updates:
                applied["symbol"] = updates["symbol"]
            new_symbol = self.symbol
            if new_symbol != previous_symbol and self.active and self._use_unified_data:
                try:
                    self._teardown_unified_subscription()
                    self._ensure_unified_subscription()
                except Exception as exc:  # pragma: no cover - defensive logging
                    self.logger.error(
                        "Failed to resubscribe after symbol change: %s", exc
                    )
        return applied

    # ------------------------------------------------------------------
    def on_candle(self, candle: Mapping[str, Any]) -> None:  # noqa: D401 - event hook
        candles = [
            item
            for item in self.get_candles()
            if bool(item.get("is_closed", True))
        ]
        minimum_history = max(self.ma_slow_period, self.cvd_window) + 5
        if len(candles) < minimum_history:
            self._attempt_history_backfill(minimum_history)
            candles = [
                item
                for item in self.get_candles()
                if bool(item.get("is_closed", True))
            ]
        if len(candles) < minimum_history:
            self._telemetry_log_signal_waiting(
                step="等待K线历史",
                reason="等待足够的历史K线以计算指标",
                metric=float(len(candles)),
                threshold=float(minimum_history),
                comparison="bars",
                details={
                    "have_bars": len(candles),
                    "need_bars": minimum_history,
                    "symbol": self.symbol,
                },
            )
            self.logger.debug(
                "Buy-the-dip shortfall: insufficient candle history",
                extra={
                    "event": "strategy.signal.history_short",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "have": len(candles),
                    "need": minimum_history,
                },
            )
            return
        processed: List[Dict[str, float]] = []
        for item in candles:
            try:
                close = float(item.get("close"))
                open_ = float(item.get("open", close))
                volume = float(item.get("volume", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            processed.append({"close": close, "open": open_, "volume": volume})
        if len(processed) < minimum_history:
            self._telemetry_log_signal_waiting(
                step="K线清洗",
                reason="有效K线数量不足，继续等待",
                metric=float(len(processed)),
                threshold=float(minimum_history),
                comparison="bars",
                details={
                    "valid_bars": len(processed),
                    "need_bars": minimum_history,
                    "symbol": self.symbol,
                },
            )
            self.logger.debug(
                "Buy-the-dip filtered: missing valid candles after coercion",
                extra={
                    "event": "strategy.signal.history_filtered",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "have": len(processed),
                    "need": minimum_history,
                },
            )
            return
        closes = [entry["close"] for entry in processed]
        opens = [entry["open"] for entry in processed]
        volumes = [entry["volume"] for entry in processed]
        ma_fast_series = self._moving_average(closes, self.ma_fast_period)
        ma_slow_series = self._moving_average(closes, self.ma_slow_period)
        fast = ma_fast_series[-1]
        slow = ma_slow_series[-1]
        if fast is None or slow is None or fast <= 0 or slow <= 0:
            self.logger.debug(
                "Buy-the-dip filtered: invalid moving averages",
                extra={
                    "event": "strategy.signal.metrics_unavailable",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "ma_fast": fast,
                    "ma_slow": slow,
                },
            )
            return
        rsi_series = self._compute_rsi(closes, self.rsi_period)
        rsi_value = rsi_series[-1]
        if rsi_value is None or math.isnan(rsi_value):
            self._telemetry_log_signal_waiting(
                step="RSI计算",
                reason="RSI尚未计算完成，等待更多数据",
                details={"symbol": self.symbol},
                comparison="status",
            )
            self.logger.debug(
                "Buy-the-dip filtered: RSI unavailable",
                extra={
                    "event": "strategy.signal.metrics_unavailable",
                    "strategy": self.name,
                    "symbol": self.symbol,
                },
            )
            return
        cvd_series = self._compute_cvd(opens, closes, volumes)
        z_cvd = self._rolling_zscore(cvd_series, self.cvd_window)
        ma_gap = (closes[-1] - fast) / fast
        dip_ok = ma_gap <= -self.dip_threshold
        rsi_ok = rsi_value <= self.rsi_oversold
        cvd_ok = z_cvd >= self.cvd_z_entry
        trend_ok = fast >= slow * (1 - self.trend_tolerance)
        gates = {
            "dip_ok": bool(dip_ok),
            "rsi_ok": bool(rsi_ok),
            "cvd_ok": bool(cvd_ok),
            "trend_ok": bool(trend_ok),
        }

        if not all(gates.values()):
            self._telemetry_set_phase_status(self._PHASE_SIGNALS, status="evaluated", status_code="conditions_checked")
            self._telemetry_log(
                "Buy-the-dip conditions evaluated",
                level="INFO",
                tone="neutral",
                phase=self._PHASE_SIGNALS,
                details={
                    "symbol": getattr(self, "symbol", "") or "",
                    "evaluations": [
                        {"condition": f"ma_gap<=-{self.dip_threshold}", "current": float(ma_gap), "threshold": -float(self.dip_threshold), "passed": bool(dip_ok)},
                        {"condition": f"rsi<={self.rsi_oversold}", "current": float(rsi_value), "threshold": float(self.rsi_oversold), "passed": bool(rsi_ok)},
                        {"condition": f"z_cvd>={self.cvd_z_entry}", "current": float(z_cvd), "threshold": float(self.cvd_z_entry), "passed": bool(cvd_ok)},
                        {"condition": f"ma_fast>={1 - self.trend_tolerance:.6f}*ma_slow", "current": {"ma_fast": float(fast), "ma_slow": float(slow)}, "passed": bool(trend_ok)},
                    ],
                },
                deduplicate=False,
            )
            return
        price = closes[-1]
        if price <= 0:
            return
        metrics = {
            "close": price,
            "ma_fast": fast,
            "ma_slow": slow,
            "rsi": rsi_value,
            "z_cvd": z_cvd,
            "ma_gap": ma_gap,
        }
        self._trigger_entry(price, metrics, candle)

    # ------------------------------------------------------------------
    def _trigger_entry(
        self, price: float, latest_row: Mapping[str, float], candle: Mapping[str, Any]
    ) -> None:
        risk = getattr(self, "risk_manager", None)
        if risk is not None:
            checker = getattr(risk, "check_circuit_breaker_before_new_order", None)
            if callable(checker):
                try:
                    ok, reason = checker()
                except Exception:  # pragma: no cover - defensive risk failure
                    self.logger.exception("Risk manager check failed")
                    return
                if not ok:
                    message = "Risk breaker blocked order"
                    if reason:
                        message = f"{message}: {reason}"
                    self.logger.warning(
                        message,
                        extra={
                            "event": "strategy.signal.risk_blocked",
                            "strategy": self.name,
                            "symbol": self.symbol,
                            "side": "BUY",
                        },
                    )
                    return
        quantity = self._determine_quantity(price)
        if quantity <= 0:
            return
        exchange, sec_type = self._resolve_instrument(self.symbol)
        tick_size = self._resolve_tick_size(self.symbol)
        stop_price = (
            price - self.stop_loss_ticks * tick_size if self.stop_loss_ticks > 0 else None
        )
        take_profit = (
            price + self.take_profit_ticks * tick_size
            if self.take_profit_ticks > 0
            else None
        )
        metadata: Dict[str, Any] = {
            "entry_price": float(price),
            "rsi": float(latest_row.get("rsi", 0.0) or 0.0),
            "z_cvd": float(latest_row.get("z_cvd", 0.0) or 0.0),
            "ma_fast": float(latest_row.get("ma_fast", 0.0) or 0.0),
            "ma_slow": float(latest_row.get("ma_slow", 0.0) or 0.0),
            "ma_gap": float(latest_row.get("ma_gap", 0.0) or 0.0),
            "interval_end_ns": candle.get("interval_end_ns"),
            "quantity": float(quantity),
        }
        if stop_price is not None:
            metadata["stop_loss"] = float(stop_price)
        if take_profit is not None:
            metadata["take_profit"] = float(take_profit)

        order_payload: Dict[str, Any] = {
            "side": "BUY",
            "quantity": float(quantity),
            "order_type": "MARKET",
            "symbol": self.symbol,
            "exchange": exchange,
            "sec_type": sec_type,
            "reason": "buy_the_dip_entry",
            "metadata": metadata,
        }

        if not self.queue_order(order_payload):
            self.logger.warning(
                "Failed to queue buy-the-dip order for runner",
                extra={
                    "event": "strategy.order.queue_failed",
                    "strategy": self.name,
                    "symbol": self.symbol,
                    "side": "BUY",
                    "quantity": quantity,
                },
            )
            return

        self._telemetry_record_signal("BUY")
        signal_details = {
            "side": "BUY",
            "quantity": float(quantity),
            "symbol": self.symbol,
            "entry_price": float(price),
        }
        if stop_price is not None:
            signal_details["stop_loss"] = float(stop_price)
        if take_profit is not None:
            signal_details["take_profit"] = float(take_profit)
        self._telemetry_set_phase_status(
            self._PHASE_SIGNALS,
            status="triggered",
            status_code="entry_queued",
            status_reason="Buy signal queued for execution",
            status_details=signal_details,
        )
        self._telemetry_log(
            "Buy-the-dip entry signal queued",
            level="INFO",
            tone="positive",
            phase=self._PHASE_SIGNALS,
            deduplicate=False,
            details=dict(signal_details),
        )
        self._last_order_payload = order_payload
        log_extra = {
            "event": "strategy.order.signal",
            "strategy": self.name,
            "symbol": self.symbol,
            "side": "BUY",
            "quantity": float(quantity),
            "entry_price": float(price),
        }
        if stop_price is not None:
            log_extra["stop_loss"] = float(stop_price)
        if take_profit is not None:
            log_extra["take_profit"] = float(take_profit)
        self.logger.info("Buy-the-dip order queued for execution", extra=log_extra)

    # ------------------------------------------------------------------
    def _attempt_history_backfill(self, minimum_history: int) -> bool:
        if not self._use_unified_data or self._history_backfill_requested:
            return False
        try:
            manager = self._data_layer_manager or get_data_source_manager()
        except Exception:
            manager = None
        if manager is None:
            return False

        self._history_backfill_requested = True
        try:
            existing = len(self.get_candles())
            missing = max(minimum_history - existing, 1)
            delta = self._interval_delta
            now = datetime.now(timezone.utc)
            start = _floor_timestamp(now - (delta * missing), delta)
            channel = self._resolve_bar_channel()
            request = DataSubscriptionRequest(
                channel=channel,
                symbol=self.symbol,
                interval=self.interval,
                options={
                    "interval": self.interval,
                    "start": start,
                    "end": now,
                },
            )
            config = self._history_replay_config()

            async def _collect_history() -> list[Mapping[str, Any]]:
                buffer: deque[Mapping[str, Any]] = deque(maxlen=self.history_limit)
                async for record in load_history_with_backoff(
                    manager,
                    request,
                    start=start,
                    end=now,
                    interval=delta,
                    config=config,
                    logger=self.logger,
                ):
                    if record:
                        buffer.append(record)
                return list(buffer)

            history_records = self._run_coro(_collect_history())
            aggregated: list[Mapping[str, Any]] = []
            dispatched: list[Mapping[str, Any]] = []
            self._history_replay_in_progress = True
            try:
                self._reset_unified_bucket()
                for item in list(history_records or [])[-self.history_limit :]:
                    if not item:
                        continue
                    closed = self._ingest_bar_payload(item)
                    if closed is not None:
                        aggregated.append(closed)
                leftovers = self._flush_unified_bucket(close_partial=True)
                if leftovers:
                    aggregated.extend(leftovers)
                existing_ends = {candle.get("end") for candle in self.get_candles()}
                with self._candles_lock:
                    for snapshot in aggregated[-self.history_limit :]:
                        normalised = self._normalise_candle(snapshot, is_closed=True)
                        if normalised is None:
                            continue
                        end = normalised.get("end")
                        if end in existing_ends:
                            continue
                        self._candles.append(normalised)
                        dispatched.append(normalised)
                        existing_ends.add(end)
                for snapshot in dispatched:
                    self._invoke_candle_handlers(snapshot)
            finally:
                self._history_replay_in_progress = False

            if dispatched:
                self.logger.info(
                    "Backfilled %d historical candle(s) for %s %s",
                    len(dispatched),
                    self.symbol,
                    self.interval,
                )
                return True

            self.logger.debug(
                "Buy-the-dip backfill completed with no new candles",
                extra={"symbol": self.symbol, "interval": self.interval},
            )
            return False
        except Exception:
            self.logger.exception(
                "Buy-the-dip historical backfill failed", extra={"symbol": self.symbol}
            )
            return False

    # ------------------------------------------------------------------
    def _determine_quantity(self, price: float) -> int:  # noqa: D401 - simple helper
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
    def _resolve_tick_size(self, symbol: str) -> float:
        base = symbol.upper()
        if base in DEFAULT_FUTURE_TICKS:
            return DEFAULT_FUTURE_TICKS[base]
        for key, value in DEFAULT_FUTURE_TICKS.items():
            if base.startswith(key):
                return value
        return 0.01

    # ------------------------------------------------------------------
    def _moving_average(self, values: List[float], period: int) -> List[Optional[float]]:
        if period <= 0:
            return [None for _ in values]
        window_sum = 0.0
        result: List[Optional[float]] = []
        for index, value in enumerate(values):
            window_sum += value
            if index >= period:
                window_sum -= values[index - period]
            if index + 1 >= period:
                result.append(window_sum / period)
            else:
                result.append(None)
        return result

    # ------------------------------------------------------------------
    def _compute_rsi(self, closes: List[float], period: int) -> List[Optional[float]]:
        length = len(closes)
        if length == 0:
            return []
        if period <= 0:
            return [50.0 for _ in closes]
        if length <= period:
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

        def compute(value_gain: float, value_loss: float) -> float:
            if value_loss == 0:
                return 100.0 if value_gain > 0 else 50.0
            rs = value_gain / value_loss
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
    def _rolling_zscore(self, series: List[float], window: int) -> float:
        if window <= 1 or not series:
            return 0.0
        lookback = series[-window:]
        mean = sum(lookback) / len(lookback)
        variance = sum((value - mean) ** 2 for value in lookback) / len(lookback)
        std_dev = math.sqrt(variance)
        if std_dev == 0:
            return 0.0
        return (series[-1] - mean) / std_dev
