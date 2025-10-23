"""Candle aggregation helpers for market data driven strategies."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import threading
from threading import Event, RLock
from typing import Any, Awaitable, Callable, ClassVar, Deque, Mapping, MutableMapping, Sequence

from src.data_layer import (
    BusSubscriptionToken,
    DataSourceError,
    DataSourceManagerProtocol,
    DataSubscriptionRequest,
    DataSubscriptionToken,
    EventEnvelope,
    get_data_layer_mode,
    get_data_source_manager,
    is_unified_mode,
)
from src.strategy.base import BaseStrategy

try:  # pragma: no cover - optional typing dependency
    from src.redis_client.pubsub import PubSubChannel
except Exception:  # pragma: no cover - fallback when redis client unavailable
    PubSubChannel = Any  # type: ignore[misc, assignment]


_Dispatcher = Callable[[Mapping[str, Any]], Awaitable[None]]
_HistoryLoader = Callable[[str, str, int], Awaitable[Sequence[Mapping[str, Any]]]]


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        ts = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return datetime.now(timezone.utc)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            ts = datetime.fromisoformat(text)
        except ValueError:
            ts = datetime.now(timezone.utc)
    else:
        try:
            ts = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:  # pragma: no cover - defensive
            ts = datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return default


def _interval_to_delta(interval: str) -> timedelta:
    lookup = {
        "1s": timedelta(seconds=1),
        "5s": timedelta(seconds=5),
        "10s": timedelta(seconds=10),
        "15s": timedelta(seconds=15),
        "30s": timedelta(seconds=30),
        "1m": timedelta(minutes=1),
        "5m": timedelta(minutes=5),
        "15m": timedelta(minutes=15),
        "30m": timedelta(minutes=30),
        "1h": timedelta(hours=1),
        "4h": timedelta(hours=4),
        "1d": timedelta(days=1),
    }
    interval_key = interval.lower()
    delta = lookup.get(interval_key)
    if delta is None:
        raise ValueError(f"Unsupported candle interval '{interval}'")
    return delta


def _floor_to_interval(moment: datetime, delta: timedelta) -> datetime:
    epoch = int(moment.timestamp())
    seconds = int(delta.total_seconds())
    bucket = (epoch // seconds) * seconds
    return datetime.fromtimestamp(bucket, tz=timezone.utc)


@dataclass
class CandleSubscriptionStrategy(BaseStrategy):
    """Base strategy that aggregates ticker updates into candles."""

    strategy_type: ClassVar[str] = "CandleSubscriptionStrategy"
    symbol: str = ""
    interval: str = "1m"
    history_limit: int = 200
    ticker_channel: str = "market.ticker"
    redis_channel_prefix: str | None = None
    data_layer_channel: str = "market.candle"

    _pubsub: PubSubChannel | None = field(default=None, init=False, repr=False)
    _dispatch_event: _Dispatcher | None = field(default=None, init=False, repr=False)
    _history_loader: _HistoryLoader | None = field(default=None, init=False, repr=False)
    _listener_task: asyncio.Task[None] | None = field(
        default=None, init=False, repr=False
    )
    _candles: Deque[Mapping[str, Any]] = field(default_factory=deque, init=False, repr=False)
    _current_candle: MutableMapping[str, Any] | None = field(
        default=None, init=False, repr=False
    )
    _interval_delta: timedelta = field(default=timedelta(minutes=1), init=False, repr=False)
    _candles_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    _connection_manager: Any | None = field(default=None, init=False, repr=False)
    _data_layer_manager: DataSourceManagerProtocol | None = field(
        default=None, init=False, repr=False
    )
    _data_layer_subscription: DataSubscriptionToken | None = field(
        default=None, init=False, repr=False
    )
    _event_bus_token: BusSubscriptionToken | None = field(
        default=None, init=False, repr=False
    )
    _last_event_ts: int | None = field(default=None, init=False, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _subscription_retry_stop: Event = field(
        default_factory=Event, init=False, repr=False
    )
    _subscription_retry_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _use_unified_data: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:  # noqa: D401 - defer to parent docstring
        super().__post_init__()
        if self.symbol:
            self.symbol = self.symbol.upper()
        try:
            self._interval_delta = _interval_to_delta(self.interval)
        except ValueError:
            self._interval_delta = _interval_to_delta("1m")
            self.interval = "1m"
        self._candles = deque(maxlen=max(1, int(self.history_limit)))

    # ------------------------------------------------------------------
    def _normalise_parameter_value(self, name: str, value: Any) -> Any:
        if name == "symbol":
            if value is None:
                return ""
            if isinstance(value, str):
                return value.strip().upper()
            return str(value).upper()
        return super()._normalise_parameter_value(name, value)

    # ------------------------------------------------------------------
    def set_dependencies(
        self,
        *,
        pubsub: PubSubChannel | None = None,
        event_dispatcher: Callable[[str, Mapping[str, Any]], Awaitable[None]] | None = None,
        candle_history_loader: _HistoryLoader | None = None,
        data_layer_manager: DataSourceManagerProtocol | None = None,
        connection_manager: Any | None = None,
        **dependencies: Any,
    ) -> None:
        """Inject pubsub, dispatcher and optional history loader."""

        super().set_dependencies(**dependencies)
        if pubsub is not None:
            self._pubsub = pubsub
        if event_dispatcher is not None:
            async def _dispatch(payload: Mapping[str, Any]) -> None:
                result = event_dispatcher(self.name, payload)
                if asyncio.iscoroutine(result):
                    await result
            self._dispatch_event = _dispatch
        if candle_history_loader is not None:
            self._history_loader = candle_history_loader
        if data_layer_manager is not None:
            self._data_layer_manager = data_layer_manager
        if connection_manager is not None:
            self._connection_manager = connection_manager

    # ------------------------------------------------------------------
    def start(self) -> bool:
        if not self.symbol:
            self.logger.warning("Candle subscription requires a symbol")
            return False
        started = super().start()
        if not started:
            return False
        with self._candles_lock:
            self._candles.clear()
        self._current_candle = None
        self._last_event_ts = None
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        mode = get_data_layer_mode()
        self._use_unified_data = is_unified_mode(mode)
        if self._use_unified_data:
            try:
                self._ensure_unified_subscription()
                self._cancel_retry_thread()
            except DataSourceError as exc:
                if self._is_connection_unavailable_error(exc):
                    self.logger.warning(
                        "Failed to initialise candle subscription because IBKR is not connected; will retry automatically (symbol=%s interval=%s)",
                        self.symbol,
                        self.interval,
                    )
                    self._start_retry_thread()
                    return True
                self.logger.error("Failed to initialise candle subscription: %s", exc)
                super().stop()
                return False
            except Exception as exc:
                self.logger.exception("Failed to initialise candle subscription: %s", exc)
                super().stop()
                return False
            return True

        if self._dispatch_event is None or self._pubsub is None:
            self.logger.warning(
                "CandleSubscriptionStrategy missing pubsub/event dispatcher dependencies"
            )
            super().stop()
            return False
        loop = self._loop
        assert loop is not None
        self._listener_task = loop.create_task(
            self._run_listener(), name=f"{self.name}-candle-listener"
        )
        return True

    # ------------------------------------------------------------------
    def stop(self) -> bool:
        stopped = super().stop()
        if stopped:
            if self._use_unified_data:
                self._cancel_retry_thread()
                self._teardown_unified_subscription()
            else:
                self._cancel_listener()
        return stopped

    # ------------------------------------------------------------------
    def _cancel_listener(self) -> None:
        task = self._listener_task
        if task is None:
            return
        task.cancel()
        self._listener_task = None

    # ------------------------------------------------------------------
    async def _run_listener(self) -> None:
        assert self._pubsub is not None
        dispatcher = self._dispatch_event
        if dispatcher is None:
            return
        if self._history_loader is not None:
            try:
                history = await self._history_loader(
                    self.symbol, self.interval, self.history_limit
                )
                for candle in history[-self.history_limit :]:
                    normalised = self._normalise_candle(candle, is_closed=True)
                    if normalised is not None:
                        with self._candles_lock:
                            self._candles.append(normalised)
            except Exception:  # pragma: no cover - defensive load failure
                self.logger.exception("Failed to load candle history for %s", self.symbol)
        channel = self._resolve_channel(self.ticker_channel)
        try:
            stream = await self._pubsub.listen(channel)
            async for message in stream:
                if not self.active:
                    break
                if not isinstance(message, Mapping):
                    continue
                if not self._accept_tick(message):
                    continue
                event = await self._process_tick(message)
                if event is None:
                    continue
                try:
                    await dispatcher(event)
                except Exception:  # pragma: no cover - downstream failures
                    self.logger.exception("Candle event dispatch failed")
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - runtime listener failure
            self.logger.exception("Candle listener crashed")
        finally:
            self._listener_task = None

    # ------------------------------------------------------------------
    def _resolve_channel(self, name: str) -> str:
        prefix = (self.redis_channel_prefix or "").strip()
        if not prefix:
            return name
        return f"{prefix}{name}"

    # ------------------------------------------------------------------
    def _accept_tick(self, tick: Mapping[str, Any]) -> bool:
        symbol = str(tick.get("symbol", "")).strip().upper()
        if symbol and symbol != (self.symbol or "").upper():
            return False
        return True

    # ------------------------------------------------------------------
    async def _process_tick(self, tick: Mapping[str, Any]) -> Mapping[str, Any] | None:
        price = tick.get("last")
        if price is None:
            price = tick.get("close")
        if price is None:
            price = tick.get("mid_price")
        if price is None:
            return None
        try:
            price_value = float(price)
        except (TypeError, ValueError):
            return None
        size = _coerce_float(tick.get("last_size"), default=0.0)
        timestamp = _parse_timestamp(tick.get("timestamp"))
        bucket = _floor_to_interval(timestamp, self._interval_delta)
        if (
            self._current_candle is not None
            and bucket > self._current_candle["start"]
        ):
            closed = self._finalise_current()
            with self._candles_lock:
                self._candles.append(closed)
            await self._dispatch_closed(closed)
            self._current_candle = None
        candle = self._current_candle
        if candle is None:
            candle = self._create_new_candle(bucket, price_value)
            self._current_candle = candle
        else:
            candle["close"] = price_value
            candle["high"] = max(candle["high"], price_value)
            candle["low"] = min(candle["low"], price_value)
        candle["volume"] += size
        candle["last_timestamp"] = timestamp
        return self._build_event(candle, is_closed=False)

    # ------------------------------------------------------------------
    def _create_new_candle(self, start: datetime, price: float) -> MutableMapping[str, Any]:
        return {
            "start": start,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 0.0,
            "interval": self.interval,
            "symbol": self.symbol,
            "last_timestamp": start,
        }

    # ------------------------------------------------------------------
    def _finalise_current(self) -> Mapping[str, Any]:
        assert self._current_candle is not None
        candle = dict(self._current_candle)
        candle["is_closed"] = True
        candle["end"] = candle["start"] + self._interval_delta
        candle["open_time"] = candle["start"].isoformat()
        candle["close_time"] = candle["end"].isoformat()
        candle.pop("last_timestamp", None)
        return candle

    # ------------------------------------------------------------------
    async def _dispatch_closed(self, candle: Mapping[str, Any]) -> None:
        dispatcher = self._dispatch_event
        if dispatcher is None:
            return
        payload = dict(candle)
        payload.update(
            {
                "type": "candle",
                "symbol": self.symbol,
                "interval": self.interval,
            }
        )
        try:
            await dispatcher(payload)
        except Exception:  # pragma: no cover - downstream failures
            self.logger.exception("Failed to dispatch closed candle for %s", self.symbol)

    # ------------------------------------------------------------------
    def _build_event(
        self, candle: Mapping[str, Any], *, is_closed: bool
    ) -> Mapping[str, Any]:
        end_time = candle["start"] + self._interval_delta
        event = {
            "type": "candle",
            "symbol": self.symbol,
            "interval": self.interval,
            "start": candle["start"].isoformat(),
            "end": end_time.isoformat(),
            "open": candle["open"],
            "high": candle["high"],
            "low": candle["low"],
            "close": candle["close"],
            "volume": candle.get("volume", 0.0),
            "is_closed": is_closed,
            "last_timestamp": candle.get("last_timestamp").isoformat()
            if candle.get("last_timestamp")
            else None,
        }
        return event

    # ------------------------------------------------------------------
    def _normalise_candle(
        self, candle: Mapping[str, Any], *, is_closed: bool
    ) -> Mapping[str, Any] | None:
        try:
            start = _parse_timestamp(candle.get("start") or candle.get("open_time"))
            close = candle.get("close")
            open_ = candle.get("open")
            high = candle.get("high")
            low = candle.get("low")
        except Exception:  # pragma: no cover - defensive
            return None
        if close is None or open_ is None or high is None or low is None:
            return None
        data = {
            "type": "candle",
            "symbol": self.symbol,
            "interval": self.interval,
            "start": start.isoformat(),
            "end": (start + self._interval_delta).isoformat(),
            "open": _coerce_float(open_),
            "high": _coerce_float(high),
            "low": _coerce_float(low),
            "close": _coerce_float(close),
            "volume": _coerce_float(candle.get("volume"), default=0.0),
            "is_closed": is_closed,
        }
        return data

    # ------------------------------------------------------------------
    def get_candles(self) -> list[Mapping[str, Any]]:
        with self._candles_lock:
            return [dict(item) for item in self._candles]

    # ------------------------------------------------------------------
    def _ensure_unified_subscription(self) -> None:
        if self._data_layer_subscription is not None:
            return
        manager = self._data_layer_manager or get_data_source_manager()
        self._data_layer_manager = manager
        request = DataSubscriptionRequest(
            channel=self.data_layer_channel,
            symbol=self.symbol,
            interval=self.interval,
            options={"interval": self.interval},
        )
        history = self._run_coro(manager.history(request))
        if history:
            with self._candles_lock:
                self._candles.clear()
                for candle in history[-self.history_limit :]:
                    if not candle:
                        continue
                    symbol = str(candle.get("symbol") or "").upper()
                    if symbol and symbol != self.symbol:
                        continue
                    is_closed = bool(candle.get("is_closed", True))
                    if not is_closed:
                        continue
                    normalised = self._normalise_candle(candle, is_closed=True)
                    if normalised is not None:
                        self._candles.append(normalised)
        self._data_layer_subscription = self._run_coro(manager.subscribe(request))
        pattern = f"market.candle.{self.interval}"
        token = manager.event_bus.subscribe(pattern, self._handle_candle_event)
        self._event_bus_token = token
        self.logger.info(
            "Subscribed to unified candle stream symbol=%s interval=%s",
            self.symbol,
            self.interval,
        )

    # ------------------------------------------------------------------
    def _teardown_unified_subscription(self) -> None:
        manager = self._data_layer_manager
        if manager is None:
            self._data_layer_subscription = None
            self._event_bus_token = None
            return
        if self._event_bus_token is not None:
            try:
                manager.event_bus.unsubscribe(self._event_bus_token)
            except Exception:  # pragma: no cover - defensive logging
                self.logger.debug("Failed to unsubscribe candle event bus", exc_info=True)
        if self._data_layer_subscription is not None:
            try:
                self._run_coro(manager.unsubscribe(self._data_layer_subscription))
            except Exception:  # pragma: no cover - defensive logging
                self.logger.debug("Failed to cancel candle data subscription", exc_info=True)
        self._data_layer_subscription = None
        self._event_bus_token = None

    # ------------------------------------------------------------------
    def _handle_candle_event(self, envelope: EventEnvelope) -> None:
        payload = envelope.payload or {}
        symbol = (payload.get("symbol") or envelope.symbol or "").upper()
        if symbol != self.symbol:
            return
        if not payload.get("is_closed"):
            return
        normalised = self._normalise_candle(payload, is_closed=True)
        if normalised is None:
            return
        with self._candles_lock:
            self._candles.append(normalised)
        self._last_event_ts = envelope.ts_ns
        self._invoke_candle_handlers(normalised)

    # ------------------------------------------------------------------
    def _invoke_candle_handlers(self, candle: Mapping[str, Any]) -> None:
        try:
            self.on_candle(dict(candle))
        except Exception:  # pragma: no cover - defensive logging
            self.logger.exception("Candle handler failed for %s", self.symbol)
        dispatcher = self._dispatch_event
        if dispatcher is None:
            return
        coroutine = dispatcher(dict(candle))
        if asyncio.iscoroutine(coroutine):
            self._schedule_coroutine(coroutine)

    # ------------------------------------------------------------------
    def _schedule_coroutine(self, coro: Awaitable[Any]) -> None:
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and loop is not None and running is loop:
            asyncio.create_task(coro)
            return
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, loop)
            return
        asyncio.run(coro)

    # ------------------------------------------------------------------
    def _is_connection_unavailable_error(self, exc: Exception) -> bool:
        message = str(exc).strip().lower()
        return "ibkr connection is not active" in message or "ibkr connection not active" in message

    # ------------------------------------------------------------------
    def _start_retry_thread(self) -> None:
        if self._subscription_retry_thread and self._subscription_retry_thread.is_alive():
            return
        self._subscription_retry_stop.clear()
        thread = threading.Thread(
            target=self._retry_subscription_loop,
            name=f"{self.name}-candle-retry",
            daemon=True,
        )
        self._subscription_retry_thread = thread
        thread.start()

    # ------------------------------------------------------------------
    def _cancel_retry_thread(self) -> None:
        thread = self._subscription_retry_thread
        if not thread:
            self._subscription_retry_stop.clear()
            return
        self._subscription_retry_stop.set()
        try:
            thread.join(timeout=2.0)
        except Exception:  # pragma: no cover - defensive
            pass
        self._subscription_retry_thread = None
        self._subscription_retry_stop = Event()

    # ------------------------------------------------------------------
    def _retry_subscription_loop(self) -> None:
        delay = 2.0
        while not self._subscription_retry_stop.is_set():
            if not self.active or not self.enabled:
                break
            manager = self._connection_manager
            is_connected = False
            if manager is not None:
                try:
                    is_connected = bool(manager.is_connected())
                except Exception:  # pragma: no cover - defensive
                    is_connected = False
            if manager is None or is_connected:
                try:
                    self._ensure_unified_subscription()
                    self.logger.info(
                        "Candle subscription restored after IBKR connection became available symbol=%s interval=%s",
                        self.symbol,
                        self.interval,
                    )
                    return
                except DataSourceError as exc:
                    if not self._is_connection_unavailable_error(exc):
                        self.logger.error(
                            "Failed to restore candle subscription after reconnect: %s",
                            exc,
                        )
                        return
                except Exception as exc:
                    self.logger.exception(
                        "Unexpected error while restoring candle subscription: %s",
                        exc,
                    )
                    return
            if self._subscription_retry_stop.wait(delay):
                break
            delay = min(delay * 1.5, 30.0)
        self._subscription_retry_thread = None

    # ------------------------------------------------------------------
    def _run_coro(self, coro: Awaitable[Any]) -> Any:
        try:
            loop = asyncio.get_running_loop()
            self._loop = loop
        except RuntimeError:
            loop = self._loop

        if loop and loop.is_running():
            result: dict[str, Any] = {}
            error: dict[str, BaseException] = {}
            done = threading.Event()

            def _runner() -> None:
                try:
                    result["value"] = asyncio.run(coro)
                except BaseException as exc:  # pragma: no cover - propagate error
                    error["error"] = exc
                finally:
                    done.set()

            thread = threading.Thread(
                target=_runner, name=f"{self.name}-candle-coro", daemon=True
            )
            thread.start()
            done.wait()
            if "error" in error:
                raise error["error"]
            return result.get("value")

        return asyncio.run(coro)

