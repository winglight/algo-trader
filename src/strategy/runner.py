"""Strategy runner and supporting orchestration components."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping

from ati_shared_sdk.common.market_data import normalize_interval_token

from .base import BaseStrategy, StrategyError, StrategyManager
from .guardrails import StrategyGuardrails
from .runtime_logger import get_strategy_runtime_logger
from .types import normalize_strategy_identifier

__all__ = ["StrategyRunner", "StrategyEvent"]


LOGGER = logging.getLogger(__name__)
RUNTIME_LOGGER = get_strategy_runtime_logger()


StrategyEvent = Mapping[str, Any]
OrderHandler = Callable[[BaseStrategy, list[Mapping[str, Any]]], Awaitable[None]]
StrategyStartValidator = Callable[[BaseStrategy], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _StreamSubscription:
    stream: str
    symbol: str | None
    interval: str | None


class StrategyRunner:
    """Coordinate strategy execution and market event dispatch."""

    def __init__(
        self,
        manager: StrategyManager,
        *,
        order_handler: OrderHandler | None = None,
        guardrails: StrategyGuardrails | None = None,
        start_validator: StrategyStartValidator | None = None,
    ) -> None:
        self._manager = manager
        self._guardrails = guardrails
        self._start_validator = start_validator
        self._order_handlers: List[OrderHandler] = []
        if order_handler is not None:
            self._order_handlers.append(order_handler)
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._event_queues: Dict[str, Dict[_StreamSubscription, asyncio.Queue[StrategyEvent]]]
        self._event_queues = {}
        self._subscriptions: Dict[str, tuple[_StreamSubscription, ...]] = {}
        self._configs: Dict[str, Mapping[str, Any]] = {}
        self._stop_signals: Dict[str, asyncio.Event] = {}
        self._on_started: List[Callable[[BaseStrategy], Awaitable[None] | None]] = []
        self._on_stopped: List[Callable[[BaseStrategy], Awaitable[None] | None]] = []
        self._starting: set[str] = set()
        self._drop_log_deadline: dict[str, float] = {}
        self._drop_log_interval: float = 5.0
        self._slow_handler_threshold = max(
            0.0,
            float(os.getenv("STRATEGY_SLOW_HANDLER_THRESHOLD_SECONDS", "0.5")),
        )

    # ------------------------------------------------------------------
    def add_order_handler(self, handler: OrderHandler) -> None:
        """Register an additional handler invoked for generated orders."""

        if handler not in self._order_handlers:
            self._order_handlers.append(handler)

    def set_start_validator(
        self, validator: StrategyStartValidator | None
    ) -> None:
        self._start_validator = validator

    # ------------------------------------------------------------------
    def remove_order_handler(self, handler: OrderHandler) -> None:
        """Remove a previously registered order handler."""

        try:
            self._order_handlers.remove(handler)
        except ValueError:  # pragma: no cover - defensive
            pass

    # ------------------------------------------------------------------
    def add_lifecycle_listener(
        self,
        *,
        on_started: Callable[[BaseStrategy], Awaitable[None] | None] | None = None,
        on_stopped: Callable[[BaseStrategy], Awaitable[None] | None] | None = None,
    ) -> None:
        if on_started is not None:
            self._on_started.append(on_started)
        if on_stopped is not None:
            self._on_stopped.append(on_stopped)

    # ------------------------------------------------------------------
    def register_config(self, strategy_id: str, config: Mapping[str, Any]) -> None:
        self._configs[strategy_id] = dict(config)

    # ------------------------------------------------------------------
    def unregister_config(self, strategy_id: str) -> None:
        self._configs.pop(strategy_id, None)

    # ------------------------------------------------------------------
    def handle_manual_intervention(self, payload: Mapping[str, Any]) -> None:
        if self._guardrails is None:
            return
        strategy_id = payload.get("strategy_id")
        normalized_strategy_id = normalize_strategy_identifier(strategy_id)
        strategy_name = payload.get("strategy_name")
        target_strategy: BaseStrategy | None = None
        for candidate in self._manager.iter_strategies():
            candidate_identifier = normalize_strategy_identifier(
                getattr(candidate, "identifier", None)
            )
            if (
                normalized_strategy_id is not None
                and candidate_identifier == normalized_strategy_id
            ):
                target_strategy = candidate
                break
            if isinstance(strategy_name, str) and strategy_name:
                if getattr(candidate, "name", None) == strategy_name:
                    target_strategy = candidate
                    break
        if target_strategy is not None:
            self._guardrails.on_manual_intervention_for_strategy(
                target_strategy, "manual_intervention"
            )
            return
        self._guardrails.handle_manual_intervention(payload)

    # ------------------------------------------------------------------
    def apply_intent(
        self,
        strategy: BaseStrategy,
        *,
        intent: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._guardrails is None:
            return {"applied": False, "reason": "guardrails_unavailable"}
        return self._guardrails.apply_intent(
            strategy, intent=intent, payload=payload
        )

    # ------------------------------------------------------------------
    async def start_strategy(self, strategy_id: str, *, ignore_schedule: bool = False) -> None:
        if strategy_id in self._tasks:
            return
        if strategy_id in self._starting:
            return
        strategy = self._manager.get(strategy_id)
        if bool(getattr(strategy, "is_screener", False)) or getattr(strategy, "strategy_type", None) == "screener":
            strategy.logger.info("Skipping runner start for screener strategy")
            return
        if self._start_validator is not None:
            await self._start_validator(strategy)
        subscriptions = self._build_subscriptions(strategy)
        queue_map: Dict[_StreamSubscription, asyncio.Queue[StrategyEvent]] = {
            subscription: asyncio.Queue() for subscription in subscriptions
        }
        if not queue_map and not getattr(strategy, "is_screener", False):
            queue_map[_StreamSubscription(stream="bar", symbol=None, interval=None)] = (
                asyncio.Queue()
            )
        self._subscriptions[strategy_id] = tuple(queue_map.keys())
        self._event_queues[strategy_id] = queue_map
        stop_event = asyncio.Event()
        self._stop_signals[strategy_id] = stop_event
        self._starting.add(strategy_id)
        try:
            was_active = bool(getattr(strategy, "active", False))
            started = self._manager.start(strategy_id, ignore_schedule=ignore_schedule)
            self._start_runtime_telemetry(strategy)
            if not started and not strategy.active:
                return
            if started or was_active:
                await self._dispatch_started(strategy)
            task = asyncio.create_task(
                self._strategy_loop(strategy, queue_map, stop_event)
            )
            self._tasks[strategy_id] = task
        finally:
            self._starting.discard(strategy_id)
            if strategy_id not in self._tasks:
                self._event_queues.pop(strategy_id, None)
                self._stop_signals.pop(strategy_id, None)
                self._subscriptions.pop(strategy_id, None)

    # ------------------------------------------------------------------
    async def stop_strategy(self, strategy_id: str) -> None:
        if strategy_id in self._stop_signals:
            self._stop_signals[strategy_id].set()
        strategy = self._manager.get(strategy_id)
        self._manager.stop(strategy_id)
        self._stop_runtime_telemetry(strategy)
        queue_map = self._event_queues.get(strategy_id)
        if queue_map:
            for queue in queue_map.values():
                queue.put_nowait({"__stop__": True})
        task = self._tasks.pop(strategy_id, None)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        self._event_queues.pop(strategy_id, None)
        self._stop_signals.pop(strategy_id, None)
        self._subscriptions.pop(strategy_id, None)

    # ------------------------------------------------------------------
    async def recover_strategy_streams(
        self,
        strategy_id: str,
        streams: set[str],
        *,
        reason: str | None = None,
    ) -> bool:
        """Invoke strategy-level recovery hook if available."""
        if not streams:
            return False
        strategy = self._manager.get(strategy_id)
        if not getattr(strategy, "active", False):
            return False
        handler = getattr(strategy, "recover_streams", None)
        if handler is None or not callable(handler):
            return False
        try:
            result = handler(streams, reason)
            if asyncio.iscoroutine(result):
                await result
            return True
        except Exception:
            LOGGER.exception(
                "Strategy stream recovery handler failed for %s (streams=%s)",
                strategy_id,
                sorted(streams),
            )
            return False

    # ------------------------------------------------------------------
    async def dispatch_market_event(self, strategy_id: str, event: StrategyEvent) -> None:
        strategy = self._manager.get(strategy_id)
        queue_map = self._event_queues.get(strategy_id)
        task = self._tasks.get(strategy_id)
        loop_running = task is not None and not task.done()
        is_starting = strategy_id in self._starting
        if queue_map is None or (not loop_running and not is_starting):
            event_type = None
            event_getter = getattr(event, "get", None)
            if callable(event_getter):
                event_type = event_getter("type")
            if not event_type:
                event_type = type(event).__name__
            try:
                now = asyncio.get_running_loop().time()
            except RuntimeError:
                now = time.monotonic()
            next_allowed = self._drop_log_deadline.get(strategy_id, 0.0)
            if now >= next_allowed:
                self._drop_log_deadline[strategy_id] = now + self._drop_log_interval
                LOGGER.warning(
                    "Dropping market event for strategy %s (event type: %s); no active consumer",
                    strategy_id,
                    event_type,
                )
            return
        if not strategy.active:
            return
        matched_subscriptions = self._match_subscriptions(strategy_id, event)
        if not matched_subscriptions:
            LOGGER.debug(
                "Dropping market event for strategy %s due to unmatched subscription criteria: %s",
                strategy_id,
                event,
            )
            return
        LOGGER.debug(
            "Queueing market event for strategy %s: %s", strategy_id, event
        )
        for subscription in matched_subscriptions:
            queue = queue_map.get(subscription)
            if queue is not None:
                await queue.put(event)

    # ------------------------------------------------------------------
    def _build_subscriptions(self, strategy: BaseStrategy) -> tuple[_StreamSubscription, ...]:
        if getattr(strategy, "is_screener", False):
            return tuple()

        streams = self._infer_streams(strategy)
        symbol = self._normalise_symbol(getattr(strategy, "symbol", None))
        interval = self._normalise_interval(
            getattr(strategy, "interval", None)
            or getattr(strategy, "timeframe", None)
            or getattr(strategy, "bar_timeframe", None)
        )
        interval = self._normalise_bar_subscription_interval(interval)
        config = self._configs.get(strategy.name)
        config_map: Mapping[str, Any] = {}
        parameters: Mapping[str, Any] = {}
        if isinstance(config, Mapping):
            config_map = config
            raw_parameters = config_map.get("parameters")
            if isinstance(raw_parameters, Mapping):
                parameters = raw_parameters
        symbol2 = self._normalise_symbol(
            getattr(strategy, "symbol2", None)
            or getattr(strategy, "secondary_symbol", None)
            or config_map.get("secondary_symbol")
            or parameters.get("secondary_symbol")
            or parameters.get("symbol2")
        )
        intervals = self._collect_intervals(
            getattr(strategy, "intervals", None) or parameters.get("intervals")
        )
        resolved_primary_intervals: list[str] = []
        resolve_primary = getattr(strategy, "_resolve_subscription_intervals", None)
        if callable(resolve_primary):
            try:
                resolved_primary_intervals = self._collect_intervals(resolve_primary())
            except Exception:
                resolved_primary_intervals = []
        primary_intervals = resolved_primary_intervals or intervals or ([interval] if interval else [])
        interval2 = self._normalise_bar_subscription_interval(
            self._normalise_interval(
                getattr(strategy, "interval2", None)
                or getattr(strategy, "timeframe2", None)
                or getattr(strategy, "bar_timeframe2", None)
                or parameters.get("interval2")
            )
        )
        intervals2 = self._collect_intervals(
            getattr(strategy, "intervals2", None) or parameters.get("intervals2")
        )
        secondary_intervals = intervals2 or ([interval2] if interval2 else [])
        subscriptions: list[_StreamSubscription] = []
        for stream in streams:
            if stream == "bar":
                if getattr(strategy, "is_kline_strategy", False) and not primary_intervals:
                    raise StrategyError(
                        f"Strategy '{strategy.name}' requires a valid bar interval/timeframe"
                    )
                for stream_interval in primary_intervals or [None]:
                    subscriptions.append(
                        _StreamSubscription(
                            stream=stream, symbol=symbol, interval=stream_interval
                        )
                    )
                if symbol2 and secondary_intervals:
                    for stream_interval in secondary_intervals or [None]:
                        subscriptions.append(
                            _StreamSubscription(
                                stream=stream, symbol=symbol2, interval=stream_interval
                            )
                        )
            else:
                subscriptions.append(
                    _StreamSubscription(stream=stream, symbol=symbol, interval=None)
                )
        return tuple(subscriptions)

    def _infer_streams(self, strategy: BaseStrategy) -> tuple[str, ...]:
        streams: list[str] = []
        explicit_streams = getattr(strategy, "required_market_data_streams", None)
        if explicit_streams:
            try:
                for stream in explicit_streams:
                    normalised = self._normalise_stream(stream)
                    if normalised:
                        streams.append(normalised)
            except TypeError:
                normalised = self._normalise_stream(explicit_streams)
                if normalised:
                    streams.append(normalised)
        if not streams:
            data_feed_mode = getattr(strategy, "data_feed_mode", None)
            if isinstance(data_feed_mode, str):
                normalised_mode = data_feed_mode.strip().lower()
                if normalised_mode in {"kline", "bar", "bars", "candle", "candles"}:
                    streams.append("bar")
                elif normalised_mode in {"dom", "depth", "order_book", "book"}:
                    streams.append("dom")
        if not streams:
            streams.append("bar")
        return tuple(dict.fromkeys(streams))

    def _match_subscriptions(
        self, strategy_id: str, event: StrategyEvent
    ) -> tuple[_StreamSubscription, ...]:
        subscriptions = self._subscriptions.get(strategy_id)
        if not subscriptions:
            return tuple()
        bar_payload = event.get("bar")
        if not isinstance(bar_payload, Mapping):
            bar_payload = None
        event_stream = self._infer_event_stream(event)
        event_symbol = self._normalise_symbol(
            event.get("symbol") or (bar_payload.get("symbol") if bar_payload else None)
        )
        event_interval = self._normalise_interval(
            event.get("interval")
            or event.get("timeframe")
            or event.get("bar_timeframe")
            or (bar_payload.get("interval") if bar_payload else None)
            or (bar_payload.get("timeframe") if bar_payload else None)
            or (bar_payload.get("bar_timeframe") if bar_payload else None)
        )
        matches: list[_StreamSubscription] = []
        for subscription in subscriptions:
            if event_stream and subscription.stream != event_stream:
                continue
            if subscription.symbol and event_symbol and subscription.symbol != event_symbol:
                continue
            if subscription.interval:
                if not event_interval:
                    continue
                if subscription.interval != event_interval:
                    continue
            matches.append(subscription)
        return tuple(matches)

    @staticmethod
    def _infer_event_stream(event: StrategyEvent) -> str | None:
        candidates = []
        for key in ("stream", "data_stream"):
            value = event.get(key)
            if isinstance(value, str):
                candidates.append(value)
        event_type = event.get("type")
        if isinstance(event_type, str):
            candidates.append(event_type)
        bar_payload = event.get("bar")
        if isinstance(bar_payload, Mapping):
            candidates.append("bar")
        if any(key in event for key in ("bid_volume", "ask_volume", "best_bid", "best_ask")):
            candidates.append("dom")
        if {"open", "high", "low", "close"}.issubset(set(event.keys())):
            candidates.append("bar")
        for candidate in candidates:
            normalised = StrategyRunner._normalise_stream(candidate)
            if normalised in {"bar", "dom", "ticker", "news_signal"}:
                return normalised
        return None

    @staticmethod
    def _normalise_stream(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip().lower()
        if not text:
            return None
        if text in {"dom_structure_signal", "dom_signal", "dom_structure"}:
            return "dom"
        if text in {"bar", "bars", "candle", "candles", "kline"}:
            return "bar"
        if text in {"dom", "depth", "order_book", "book"}:
            return "dom"
        if text in {"ticker", "tick", "ticks"}:
            return "ticker"
        if text in {"news", "news_signal", "news_trade_signal", "trade_signal"}:
            return "news_signal"
        return text

    @staticmethod
    def _normalise_symbol(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip().upper()
        return text or None

    @staticmethod
    def _normalise_interval(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            value = str(value)
        token = normalize_interval_token(value)
        return token

    @staticmethod
    def _normalise_bar_subscription_interval(value: str | None) -> str | None:
        if not value:
            return None
        return value

    def _collect_intervals(self, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            candidates = [value]
        else:
            try:
                candidates = list(value)
            except TypeError:
                candidates = [value]
        intervals: list[str] = []
        for candidate in candidates:
            token = self._normalise_interval(candidate)
            normalized = self._normalise_bar_subscription_interval(token)
            if normalized and normalized not in intervals:
                intervals.append(normalized)
        return intervals

    # ------------------------------------------------------------------
    def _resolve_runtime_telemetry_id(self, strategy: BaseStrategy) -> str:
        identifier = getattr(strategy, "identifier", None)
        if isinstance(identifier, str) and identifier.strip():
            return identifier
        return strategy.name

    def _start_runtime_telemetry(self, strategy: BaseStrategy) -> None:
        if callable(getattr(strategy, "_telemetry_start_session", None)):
            return
        telemetry = getattr(strategy, "runtime_telemetry", None)
        if telemetry is None:
            return
        strategy_id = self._resolve_runtime_telemetry_id(strategy)
        symbol = getattr(strategy, "symbol", None)
        if not isinstance(symbol, str) or not symbol.strip():
            symbol = None
        try:
            telemetry.start_session(
                strategy_id,
                subscription_id=getattr(strategy, "subscription_id", None),
                symbol=symbol,
            )
        except Exception:  # pragma: no cover - defensive telemetry guard
            LOGGER.debug("Failed to start telemetry session for %s", strategy.name, exc_info=True)

    def _stop_runtime_telemetry(self, strategy: BaseStrategy) -> None:
        if callable(getattr(strategy, "_telemetry_stop_session", None)):
            return
        telemetry = getattr(strategy, "runtime_telemetry", None)
        if telemetry is None:
            return
        strategy_id = self._resolve_runtime_telemetry_id(strategy)
        try:
            telemetry.stop_session(strategy_id)
        except Exception:  # pragma: no cover - defensive telemetry guard
            LOGGER.debug("Failed to stop telemetry session for %s", strategy.name, exc_info=True)

    def _record_runtime_telemetry(
        self,
        strategy: BaseStrategy,
        event: StrategyEvent,
        subscription: _StreamSubscription,
    ) -> None:
        if callable(getattr(strategy, "_telemetry_record_data_event", None)):
            return
        telemetry = getattr(strategy, "runtime_telemetry", None)
        if telemetry is None:
            return
        strategy_id = self._resolve_runtime_telemetry_id(strategy)
        symbol = None
        event_symbol = event.get("symbol")
        if isinstance(event_symbol, str) and event_symbol.strip():
            symbol = event_symbol.strip().upper()
        if not symbol:
            event_contract = event.get("contract")
            if isinstance(event_contract, Mapping):
                contract_symbol = event_contract.get("symbol")
                if isinstance(contract_symbol, str) and contract_symbol.strip():
                    symbol = contract_symbol.strip().upper()
        if not symbol and subscription.symbol:
            symbol = subscription.symbol
        subscription_id = event.get("subscription_id") or event.get("subscriptionId")
        if subscription_id is None:
            subscription_id = event.get("subscription")
        if subscription_id is not None:
            subscription_id = str(subscription_id).strip() or None
        try:
            telemetry.record_data_event(
                strategy_id,
                subscription_id=subscription_id,
                symbol=symbol,
                data_label=subscription.stream,
            )
        except Exception:  # pragma: no cover - defensive telemetry guard
            LOGGER.debug(
                "Failed to record telemetry event for %s", strategy.name, exc_info=True
            )

    # ------------------------------------------------------------------
    def _evaluate_exit_targets(
        self,
        strategy: BaseStrategy,
        event: StrategyEvent,
        *,
        stream: str | None = None,
    ) -> None:
        if stream is None:
            stream = self._infer_event_stream(event)
        evaluator = getattr(strategy, "evaluate_exit_signal", None)
        if not callable(evaluator):
            return

        def _to_float(value: Any, *, default: float | None = None) -> float | None:
            try:
                if value is None:
                    return default
                coerced = float(value)
            except (TypeError, ValueError):
                return default
            return coerced

        def _first_number(*candidates: Any) -> float | None:
            for candidate in candidates:
                coerced = _to_float(candidate)
                if coerced is not None:
                    return coerced
            return None

        bar_payload: Mapping[str, Any] | None = event if isinstance(event, Mapping) else None
        if isinstance(event, Mapping) and stream in {"dom", "ticker"}:
            bar_data: Dict[str, Any] = dict(event)
            mid_price = None
            best_bid = _to_float(event.get("best_bid"))
            best_ask = _to_float(event.get("best_ask"))
            if best_bid is not None and best_ask is not None:
                mid_price = (best_bid + best_ask) / 2
            close_price = _first_number(
                event.get("close"),
                event.get("last"),
                event.get("last_price"),
                event.get("price"),
                event.get("mid_price"),
                mid_price,
                best_bid,
                best_ask,
            )
            high_price = _first_number(event.get("high"), event.get("ask_high"), best_ask)
            low_price = _first_number(event.get("low"), event.get("bid_low"), best_bid)
            open_price = _first_number(event.get("open"), close_price)
            if close_price is not None:
                high_price = max(high_price, close_price) if high_price is not None else close_price
                low_price = min(low_price, close_price) if low_price is not None else close_price
                bar_data.setdefault("close", close_price)
                bar_data.setdefault("price", close_price)
            if high_price is not None:
                bar_data.setdefault("high", high_price)
            if low_price is not None:
                bar_data.setdefault("low", low_price)
            if open_price is not None:
                bar_data.setdefault("open", open_price)
            bar_payload = bar_data

        position = _to_float(getattr(strategy, "current_position", 0.0), default=0.0) or 0.0
        entry_price = _to_float(getattr(strategy, "entry_price", None))
        account_equity = _to_float(getattr(strategy, "account_equity", None))
        strategy_id = getattr(strategy, "identifier", None) or getattr(strategy, "name", None)
        risk_manager = getattr(strategy, "risk_manager", None)
        if risk_manager is not None and strategy_id is not None:
            try:
                state = risk_manager.current_state(strategy_id)
            except Exception:  # pragma: no cover - defensive
                state = None
            if isinstance(state, Mapping):
                position = _to_float(state.get("net_position"), default=position) or 0.0
                account_equity = _to_float(state.get("equity"), default=account_equity)
                entry_hint = _to_float(state.get("avg_entry_price"))
                if entry_hint is None:
                    entry_hint = _to_float(state.get("entry_price"))
                if entry_hint is not None:
                    entry_price = entry_hint

        if entry_price is None:
            entry_price = _to_float(getattr(strategy, "avg_entry_price", None))

        try:
            evaluator(
                position=position,
                entry_price=entry_price,
                account_equity=account_equity,
                bar=bar_payload,
                is_dom=stream == "dom",
            )
        except Exception:  # pragma: no cover - defensive telemetry guard
            LOGGER.debug("Exit evaluation failed for %s", strategy.name, exc_info=True)
        
    # ------------------------------------------------------------------
    async def shutdown(self) -> None:
        for strategy_id in list(self._tasks):
            await self.stop_strategy(strategy_id)

    # ------------------------------------------------------------------
    async def _strategy_loop(
        self,
        strategy: BaseStrategy,
        queues: Mapping[_StreamSubscription, asyncio.Queue[StrategyEvent]],
        stop_event: asyncio.Event,
    ) -> None:
        pending: Dict[asyncio.Task[StrategyEvent], _StreamSubscription] = {}
        try:
            await strategy.on_start()
            pending: Dict[asyncio.Task[StrategyEvent], _StreamSubscription] = {
                asyncio.create_task(queue.get()): subscription
                for subscription, queue in queues.items()
            }
            while strategy.active and not stop_event.is_set():
                if not pending:
                    await asyncio.sleep(0.01)
                    continue
                stop_task = asyncio.create_task(stop_event.wait())
                done, _ = await asyncio.wait(
                    set(pending.keys()) | {stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done:
                    stop_task.result()
                    break
                stop_task.cancel()
                for task in done:
                    subscription = pending.pop(task, None)
                    if subscription is None:
                        continue
                    try:
                        event = task.result()
                    finally:
                        pending[asyncio.create_task(queues[subscription].get())] = (
                            subscription
                        )
                    if event.get("__stop__"):
                        stop_event.set()
                        break
                    LOGGER.debug(
                        "Strategy %s dequeued market event (%s): %s",
                        strategy.name,
                        subscription,
                        event,
                    )
                    self._record_runtime_telemetry(strategy, event, subscription)
                    
                    event_type = None
                    event_getter = getattr(event, "get", None)
                    if callable(event_getter):
                        event_type = event_getter("type")
                    if not event_type:
                        event_type = type(event).__name__
                    event_symbol = None
                    if callable(event_getter):
                        event_symbol = event_getter("symbol")
                        if not event_symbol:
                            contract = event_getter("contract")
                            if isinstance(contract, Mapping):
                                event_symbol = contract.get("symbol")
                    if not event_symbol:
                        event_symbol = subscription.symbol

                    t0 = time.monotonic()
                    await strategy.on_market_event(event)
                    dt = time.monotonic() - t0
                    if dt > self._slow_handler_threshold:
                        RUNTIME_LOGGER.warning(
                            "Strategy '%s' blocked loop for %.3fs during on_market_event (stream: %s, event: %s, symbol: %s)",
                            strategy.name,
                            dt,
                            subscription.stream,
                            event_type,
                            event_symbol,
                        )

                    t0 = time.monotonic()
                    orders = await strategy.generate_orders()
                    dt = time.monotonic() - t0
                    if dt > self._slow_handler_threshold:
                        RUNTIME_LOGGER.warning(
                            "Strategy '%s' blocked loop for %.3fs during generate_orders (stream: %s, event: %s, symbol: %s)",
                            strategy.name,
                            dt,
                            subscription.stream,
                            event_type,
                            event_symbol,
                        )
                    if self._guardrails is not None:
                        t0 = time.monotonic()
                        orders = self._guardrails.filter_orders(
                            strategy, event, list(orders)
                        )
                        dt = time.monotonic() - t0
                        if dt > self._slow_handler_threshold:
                            RUNTIME_LOGGER.warning(
                                "Strategy '%s' blocked loop for %.3fs during guardrails filtering (stream: %s, event: %s, symbol: %s)",
                                strategy.name,
                                dt,
                                subscription.stream,
                                event_type,
                                event_symbol,
                            )

                    t0 = time.monotonic()
                    self._evaluate_exit_targets(
                        strategy, event, stream=subscription.stream
                    )
                    dt = time.monotonic() - t0
                    if dt > self._slow_handler_threshold:
                        RUNTIME_LOGGER.warning(
                            "Strategy '%s' blocked loop for %.3fs during evaluate_exit_targets (stream: %s, event: %s, symbol: %s)",
                            strategy.name,
                            dt,
                            subscription.stream,
                            event_type,
                            event_symbol,
                        )
                    if not orders:
                        LOGGER.debug(
                            "Strategy %s generated no orders for event: %s",
                            strategy.name,
                            event,
                        )
                        continue
                    payload = list(orders)
                    LOGGER.debug(
                        "Strategy %s generated %d order(s): %s",
                        strategy.name,
                        len(payload),
                        payload,
                    )
                    if self._order_handlers:
                        for handler in self._order_handlers:
                            LOGGER.debug(
                                "Dispatching %d order(s) from %s to handler %s",
                                len(payload),
                                strategy.name,
                                getattr(handler, "__qualname__", repr(handler)),
                            )
                            await handler(strategy, list(payload))
        except Exception as exc:  # pragma: no cover - defensive logging
            strategy.logger.exception("Strategy loop crashed: %s", exc)
            raise StrategyError(f"Strategy '{strategy.name}' loop failed") from exc
        finally:
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            await strategy.on_stop()
            strategy.stop()
            self._tasks.pop(strategy.name, None)
            self._event_queues.pop(strategy.name, None)
            self._stop_signals.pop(strategy.name, None)
            self._subscriptions.pop(strategy.name, None)
            await self._dispatch_stopped(strategy)

    async def _dispatch_started(self, strategy: BaseStrategy) -> None:
        for callback in list(self._on_started):
            result = callback(strategy)
            if asyncio.iscoroutine(result):
                await result

    async def _dispatch_stopped(self, strategy: BaseStrategy) -> None:
        for callback in list(self._on_stopped):
            result = callback(strategy)
            if asyncio.iscoroutine(result):
                await result
