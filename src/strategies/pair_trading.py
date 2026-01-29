"""Pair trading strategy focused on MNQ execution against a secondary symbol."""
from __future__ import annotations

from collections import deque
from statistics import mean
from typing import Any, Deque, Mapping

from src.common.market_data.aggregation import normalize_interval_token
from src.orders.models import OrderSide
from src.strategies.templates import StrategySignal, StrategyTemplate


class PairTradingStrategy(StrategyTemplate):
    """Pair trading strategy using relative 1m bar return differences."""

    _PHASE_SUBSCRIPTION = "subscription"
    _PHASE_SIGNAL_GENERATION = "signal_generation"
    _PHASE_ORDER_EXECUTION = "order_execution"

    name: str = "Pair Trading Strategy"
    description: str = (
        "Compares 1m bar return spreads between MNQ and a secondary symbol, "
        "issuing MNQ-only mean reversion orders."
    )
    strategy_type = "pair_trading"
    data_feed_mode: str = "kline"
    is_kline_strategy: bool = True
    required_market_data_streams: tuple[str, ...] = ("bar",)

    symbol: str = "MNQ"
    symbol2: str = "NVDA"
    interval: str = "1m"
    interval2: str = "1m"
    intervals: list[str] = []
    intervals2: list[str] = []

    cooldown_seconds: float = 30.0
    signal_frequency_seconds: float = 60.0

    parameter_definitions = {
        "symbol": {
            "type": "str",
            "default": "MNQ",
            "description": "Primary symbol used for orders.",
        },
        "symbol2": {
            "type": "str",
            "default": "NVDA",
            "description": "Secondary symbol used for spread comparison.",
        },
        "interval": {
            "type": "str",
            "default": "1m",
            "description": "Primary bar interval for MNQ.",
        },
        "intervals": {
            "type": "list",
            "allow_null": True,
            "default": None,
            "description": "Optional list of intervals for the primary symbol.",
        },
        "interval2": {
            "type": "str",
            "default": "1m",
            "description": "Secondary bar interval for spread calculations.",
        },
        "intervals2": {
            "type": "list",
            "allow_null": True,
            "default": None,
            "description": "Optional list of intervals for the secondary symbol.",
        },
        "spread_threshold": {
            "type": "float",
            "default": 0.003,
            "min": 0.0,
            "description": "Deviation threshold for spread-based entries.",
        },
        "position_size": {
            "type": "int",
            "default": 1,
            "min": 1,
            "description": "Order quantity for MNQ entries.",
        },
        "lookback": {
            "type": "int",
            "default": 20,
            "min": 2,
            "description": "Rolling window for spread mean estimation.",
        },
    }
    default_parameters = {
        "symbol": "MNQ",
        "symbol2": "NVDA",
        "interval": "1m",
        "interval2": "1m",
        "spread_threshold": 0.003,
        "position_size": 1,
        "lookback": 20,
    }

    def __post_init__(self) -> None:
        super().__post_init__()
        self.symbol = (self.symbol or "MNQ").upper()
        self.symbol2 = (self.symbol2 or "NVDA").upper()
        if not getattr(self, "interval", None):
            self.interval = "1m"
        if not getattr(self, "interval2", None):
            self.interval2 = "1m"
        if not getattr(self, "intervals", None):
            self.intervals = [self.interval]
        if not hasattr(self, "intervals2") or self.intervals2 is None:
            self.intervals2 = []

        lookback = int(getattr(self, "lookback", 20) or 20)
        if lookback < 2:
            lookback = 2
        self.lookback = lookback

        self._latest_bars: dict[str, dict[str, Any]] = {}
        self._spread_history: Deque[float] = deque(maxlen=self.lookback)
        self._position: float = 0.0
        self._telemetry_set_phase_status(
            self._PHASE_SUBSCRIPTION,
            status="running",
            status_code="monitoring",
            status_reason="Awaiting market data subscription",
            status_details=self._telemetry_details(),
        )
        self._telemetry_set_phase_status(
            self._PHASE_SIGNAL_GENERATION,
            status="idle",
            status_code="ready",
            status_reason="Waiting for spread history",
            status_details=self._telemetry_details(),
        )
        self._telemetry_set_phase_status(
            self._PHASE_ORDER_EXECUTION,
            status="idle",
            status_code="ready",
            status_reason="No order signals yet",
            status_details=self._telemetry_details(),
        )

    def _telemetry(self) -> Any | None:
        return getattr(self, "runtime_telemetry", None)

    def _telemetry_strategy_id(self) -> Any:
        identifier = getattr(self, "identifier", None)
        return identifier if identifier is not None else self.name

    def _telemetry_details(self, *, interval: str | None = None) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "symbol2": self.symbol2,
            "interval": interval or self.interval,
            "interval2": self.interval2,
        }

    def _telemetry_log_event(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        level: str = "INFO",
        tone: str = "neutral",
    ) -> None:
        telemetry = self._telemetry()
        if telemetry is not None:
            try:
                telemetry.log_event(
                    self._telemetry_strategy_id(),
                    message,
                    level=level,
                    tone=tone,
                    details=details,
                )
            except KeyError:
                return
            except Exception:  # pragma: no cover - defensive
                self.logger.exception("Failed to record telemetry event")
            return
        telemetry_log = getattr(self, "_telemetry_log", None)
        if callable(telemetry_log):
            try:
                telemetry_log(
                    message,
                    level=level,
                    tone=tone,
                    details=details,
                    deduplicate=False,
                )
            except Exception:  # pragma: no cover - defensive
                self.logger.exception("Failed to record telemetry event via compat log")

    def _telemetry_log_processing_step(
        self,
        *,
        step: str,
        metric: float | str | None = None,
        threshold: float | str | None = None,
        comparison: str | None = None,
        passed: bool | None = None,
        stage: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        telemetry = self._telemetry()
        if telemetry is not None:
            try:
                telemetry.log_processing_step(
                    self._telemetry_strategy_id(),
                    step=step,
                    metric=metric,
                    threshold=threshold,
                    comparison=comparison,
                    passed=passed,
                    stage=stage,
                    details=details,
                )
            except KeyError:
                return
            except Exception:  # pragma: no cover - defensive
                self.logger.exception("Failed to record telemetry processing step")
            return

    def _telemetry_set_phase_status(
        self,
        phase: str,
        *,
        status: str | None,
        status_code: str | None = None,
        status_reason: str | None = None,
        status_cause: str | None = None,
        status_cause_code: str | None = None,
        status_details: Mapping[str, Any] | None = None,
    ) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        try:
            telemetry.set_phase_status(
                self._telemetry_strategy_id(),
                phase,
                status=status,
                status_code=status_code,
                status_reason=status_reason,
                status_cause=status_cause,
                status_cause_code=status_cause_code,
                status_details=status_details,
            )
        except KeyError:
            return
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to set telemetry phase status")

    def _telemetry_update_phase_metrics(
        self,
        phase: str,
        updates: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        telemetry = self._telemetry()
        if telemetry is None:
            return
        combined: dict[str, Any] = {}
        if updates:
            combined.update(dict(updates))
        if kwargs:
            combined.update(kwargs)
        if not combined:
            return
        try:
            telemetry.update_phase_metrics(
                self._telemetry_strategy_id(), phase, combined
            )
        except KeyError:
            return
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("Failed to update telemetry metrics")

    async def on_market_event(self, event: Mapping[str, Any]) -> None:
        bar, symbol, interval = self._extract_bar_payload(event)
        if bar is None or symbol is None:
            return

        symbol = symbol.upper()
        if symbol not in {self.symbol, self.symbol2}:
            return
        if not self._interval_allowed(symbol, interval):
            return

        open_price, close_price = self._extract_bar_prices(bar)
        if open_price is None or close_price is None:
            return

        phase_details = self._telemetry_details(interval=interval)
        phase_details.update({"event_symbol": symbol, "event_interval": interval})
        self._telemetry_set_phase_status(
            self._PHASE_SUBSCRIPTION,
            status="running",
            status_code="event_received",
            status_reason="Market bar received",
            status_details=phase_details,
        )
        self._telemetry_set_phase_status(
            self._PHASE_SIGNAL_GENERATION,
            status="processing",
            status_code="spread_update",
            status_reason="Updating spread signals",
            status_details=phase_details,
        )

        self._latest_bars[symbol] = {
            "open": open_price,
            "close": close_price,
            "timestamp": bar.get("end") or bar.get("close_time") or bar.get("timestamp"),
            "interval": interval or bar.get("interval"),
        }
        bar_details = self._telemetry_details(interval=interval)
        bar_details.update(
            {
                "event_symbol": symbol,
                "event_interval": interval,
                "open": open_price,
                "close": close_price,
            }
        )
        self._telemetry_log_event("Pair trading bar received", details=bar_details)

        if self.symbol not in self._latest_bars or self.symbol2 not in self._latest_bars:
            return

        primary = self._latest_bars[self.symbol]
        secondary = self._latest_bars[self.symbol2]
        primary_return = self._return_rate(primary)
        secondary_return = self._return_rate(secondary)
        spread = primary_return - secondary_return
        self._spread_history.append(spread)
        spread_details = self._telemetry_details(interval=interval)
        spread_details.update(
            {
                "primary_return": primary_return,
                "secondary_return": secondary_return,
                "spread": spread,
                "history_size": len(self._spread_history),
                "lookback": self.lookback,
            }
        )
        self._telemetry_update_phase_metrics(
            self._PHASE_SIGNAL_GENERATION,
            {
                "symbol": self.symbol,
                "interval": interval or self.interval,
                "spread": spread,
                "primary_return": primary_return,
                "secondary_return": secondary_return,
                "history_size": len(self._spread_history),
                "lookback": self.lookback,
            },
        )
        self._telemetry_log_event("Pair trading spread computed", details=spread_details)
        self._telemetry_log_processing_step(
            step="spread_history_ready",
            metric=len(self._spread_history),
            threshold=self.lookback,
            comparison=">= lookback",
            passed=len(self._spread_history) >= min(self.lookback, 2),
            stage="processing",
            details=spread_details,
        )

        if len(self._spread_history) < min(self.lookback, 2):
            return

        average_spread = mean(self._spread_history)
        deviation = spread - average_spread
        threshold = float(getattr(self, "spread_threshold", 0.0) or 0.0)
        deviation_details = self._telemetry_details(interval=interval)
        deviation_details.update(
            {
                "spread": spread,
                "average_spread": average_spread,
                "deviation": deviation,
                "threshold": threshold,
            }
        )
        self._telemetry_update_phase_metrics(
            self._PHASE_SIGNAL_GENERATION,
            {
                "symbol": self.symbol,
                "interval": interval or self.interval,
                "spread": spread,
                "average_spread": average_spread,
                "deviation": deviation,
                "threshold": threshold,
            },
        )
        self._telemetry_log_processing_step(
            step="spread_deviation_check",
            metric=abs(deviation),
            threshold=threshold,
            comparison=">= threshold",
            passed=abs(deviation) >= threshold if threshold > 0 else None,
            stage="signals",
            details=deviation_details,
        )
        self._telemetry_log_event(
            "Pair trading spread deviation evaluated", details=deviation_details
        )
        if threshold <= 0.0:
            return

        current_position = await self.current_position()
        self._position = float(current_position or 0.0)

        exit_threshold = threshold * 0.5
        reduce_threshold = threshold

        position_details = dict(deviation_details)
        position_details.update({"position": self._position})

        if abs(self._position) > 1e-6:
            self._telemetry_log_processing_step(
                step="exit_threshold_check",
                metric=abs(deviation),
                threshold=exit_threshold,
                comparison="<= exit_threshold",
                passed=abs(deviation) <= exit_threshold,
                stage="signals",
                details=position_details,
            )
            if abs(deviation) <= exit_threshold:
                self._enqueue_exit_signal(
                    deviation=deviation,
                    spread=spread,
                    average_spread=average_spread,
                )
                return
            self._telemetry_log_processing_step(
                step="reduce_threshold_check",
                metric=abs(deviation),
                threshold=reduce_threshold,
                comparison="<= reduce_threshold",
                passed=abs(deviation) <= reduce_threshold,
                stage="signals",
                details=position_details,
            )
            if abs(deviation) <= reduce_threshold:
                reduced = self._enqueue_reduce_signal(
                    deviation=deviation,
                    spread=spread,
                    average_spread=average_spread,
                )
                if reduced:
                    return

        if abs(self._position) <= 1e-6 and abs(deviation) >= threshold:
            self._enqueue_entry_signal(
                deviation=deviation,
                spread=spread,
                average_spread=average_spread,
            )

    def _interval_allowed(self, symbol: str, interval: str | None) -> bool:
        if symbol == self.symbol:
            return self._interval_in_list(interval, self.intervals, self.interval)
        if symbol == self.symbol2:
            return self._interval_in_list(interval, self.intervals2, self.interval2)
        return False

    @staticmethod
    def _interval_in_list(
        interval: str | None, intervals: list[str], fallback: str
    ) -> bool:
        token = normalize_interval_token(interval or fallback)
        allowed = [normalize_interval_token(item) for item in intervals or [fallback]]
        return token in allowed

    @staticmethod
    def _extract_bar_payload(
        event: Mapping[str, Any]
    ) -> tuple[Mapping[str, Any] | None, str | None, str | None]:
        bar = event.get("bar") if isinstance(event.get("bar"), Mapping) else event
        if not isinstance(bar, Mapping):
            return None, None, None
        symbol = bar.get("symbol") or event.get("symbol")
        interval = (
            bar.get("interval")
            or bar.get("timeframe")
            or bar.get("bar_timeframe")
            or event.get("interval")
            or event.get("timeframe")
        )
        if isinstance(symbol, str):
            symbol = symbol.strip().upper() or None
        else:
            symbol = None
        interval_token = normalize_interval_token(interval) if interval else None
        return bar, symbol, interval_token

    @staticmethod
    def _extract_bar_prices(bar: Mapping[str, Any]) -> tuple[float | None, float | None]:
        try:
            open_price = float(bar.get("open"))
            close_price = float(bar.get("close"))
        except (TypeError, ValueError):
            return None, None
        if open_price == 0.0:
            return None, None
        return open_price, close_price

    @staticmethod
    def _return_rate(bar: Mapping[str, Any]) -> float:
        try:
            open_price = float(bar.get("open"))
            close_price = float(bar.get("close"))
        except (TypeError, ValueError):
            return 0.0
        if open_price == 0.0:
            return 0.0
        return (close_price - open_price) / open_price

    def _enqueue_entry_signal(
        self,
        *,
        deviation: float,
        spread: float,
        average_spread: float,
    ) -> None:
        quantity = int(getattr(self, "position_size", 1) or 0)
        if quantity <= 0:
            return
        side = OrderSide.SELL.value if deviation > 0 else OrderSide.BUY.value
        self._telemetry_set_phase_status(
            self._PHASE_ORDER_EXECUTION,
            status="processing",
            status_code="entry_signal",
            status_reason="Preparing entry order",
            status_details=self._telemetry_details(interval=self.interval),
        )
        self._telemetry_update_phase_metrics(
            self._PHASE_ORDER_EXECUTION,
            {
                "symbol": self.symbol,
                "interval": self.interval,
                "spread": spread,
                "average_spread": average_spread,
                "deviation": deviation,
                "threshold": float(getattr(self, "spread_threshold", 0.0) or 0.0),
                "side": side,
                "quantity": quantity,
            },
        )
        signal = StrategySignal(
            side=side,
            quantity=quantity,
            reason="pair-spread-entry",
            metadata={
                "symbol": self.symbol,
                "symbol2": self.symbol2,
                "spread": spread,
                "average_spread": average_spread,
                "spread_deviation": deviation,
                "threshold": float(getattr(self, "spread_threshold", 0.0) or 0.0),
            },
        )
        if self.produce_signal(signal):
            self.logger.info(
                "Pair trading entry signal",
                extra={
                    "symbol": self.symbol,
                    "side": side,
                    "quantity": quantity,
                    "spread": spread,
                    "average_spread": average_spread,
                    "spread_deviation": deviation,
                },
            )
            details = self._telemetry_details(interval=self.interval)
            details.update(
                {
                    "side": side,
                    "quantity": quantity,
                    "spread": spread,
                    "average_spread": average_spread,
                    "deviation": deviation,
                    "threshold": float(getattr(self, "spread_threshold", 0.0) or 0.0),
                }
            )
            self._telemetry_log_event(
                "Pair trading entry signal queued", details=details
            )
            self._telemetry_set_phase_status(
                self._PHASE_ORDER_EXECUTION,
                status="queued",
                status_code="entry_signal",
                status_reason="Entry order signal queued",
                status_details=details,
            )

    def _enqueue_exit_signal(
        self,
        *,
        deviation: float,
        spread: float,
        average_spread: float,
    ) -> None:
        side = (
            OrderSide.SELL.value if self._position > 0 else OrderSide.BUY.value
        )
        self._telemetry_set_phase_status(
            self._PHASE_ORDER_EXECUTION,
            status="processing",
            status_code="exit_signal",
            status_reason="Preparing exit order",
            status_details=self._telemetry_details(interval=self.interval),
        )
        self._telemetry_update_phase_metrics(
            self._PHASE_ORDER_EXECUTION,
            {
                "symbol": self.symbol,
                "interval": self.interval,
                "spread": spread,
                "average_spread": average_spread,
                "deviation": deviation,
                "side": side,
                "quantity": max(1, int(abs(self._position))),
            },
        )
        signal = StrategySignal(
            side=side,
            quantity=max(1, int(abs(self._position))),
            reason="pair-spread-exit",
            metadata={
                "symbol": self.symbol,
                "symbol2": self.symbol2,
                "spread": spread,
                "average_spread": average_spread,
                "spread_deviation": deviation,
                "close_position": True,
            },
        )
        if self.produce_signal(signal, is_exit_like=True):
            self.logger.info(
                "Pair trading exit signal",
                extra={
                    "symbol": self.symbol,
                    "side": side,
                    "spread": spread,
                    "average_spread": average_spread,
                    "spread_deviation": deviation,
                },
            )
            details = self._telemetry_details(interval=self.interval)
            details.update(
                {
                    "side": side,
                    "quantity": max(1, int(abs(self._position))),
                    "spread": spread,
                    "average_spread": average_spread,
                    "deviation": deviation,
                }
            )
            self._telemetry_log_event(
                "Pair trading exit signal queued", details=details
            )
            self._telemetry_set_phase_status(
                self._PHASE_ORDER_EXECUTION,
                status="queued",
                status_code="exit_signal",
                status_reason="Exit order signal queued",
                status_details=details,
            )

    def _enqueue_reduce_signal(
        self,
        *,
        deviation: float,
        spread: float,
        average_spread: float,
    ) -> bool:
        reduce_quantity = max(1, int(abs(self._position) // 2))
        if reduce_quantity <= 0:
            return False
        side = OrderSide.SELL.value if self._position > 0 else OrderSide.BUY.value
        self._telemetry_set_phase_status(
            self._PHASE_ORDER_EXECUTION,
            status="processing",
            status_code="reduce_signal",
            status_reason="Preparing reduce order",
            status_details=self._telemetry_details(interval=self.interval),
        )
        self._telemetry_update_phase_metrics(
            self._PHASE_ORDER_EXECUTION,
            {
                "symbol": self.symbol,
                "interval": self.interval,
                "spread": spread,
                "average_spread": average_spread,
                "deviation": deviation,
                "side": side,
                "quantity": reduce_quantity,
            },
        )
        signal = StrategySignal(
            side=side,
            quantity=reduce_quantity,
            reason="pair-spread-reduce",
            metadata={
                "symbol": self.symbol,
                "symbol2": self.symbol2,
                "spread": spread,
                "average_spread": average_spread,
                "spread_deviation": deviation,
            },
        )
        if self.produce_signal(signal, is_exit_like=True):
            self.logger.info(
                "Pair trading reduce signal",
                extra={
                    "symbol": self.symbol,
                    "side": side,
                    "quantity": reduce_quantity,
                    "spread": spread,
                    "average_spread": average_spread,
                    "spread_deviation": deviation,
                },
            )
            details = self._telemetry_details(interval=self.interval)
            details.update(
                {
                    "side": side,
                    "quantity": reduce_quantity,
                    "spread": spread,
                    "average_spread": average_spread,
                    "deviation": deviation,
                }
            )
            self._telemetry_log_event(
                "Pair trading reduce signal queued", details=details
            )
            self._telemetry_set_phase_status(
                self._PHASE_ORDER_EXECUTION,
                status="queued",
                status_code="reduce_signal",
                status_reason="Reduce order signal queued",
                status_details=details,
            )
            return True
        return False
