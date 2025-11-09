"""Helpers coordinating historical market data replay for backtests."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable, Mapping, MutableMapping, Sequence

from .data import DataLoader
from .scheduler import EventScheduler, ScheduledEvent
from src.redis_client.pubsub import PubSubChannel

LOGGER = logging.getLogger(__name__)

BroadcastFunc = Callable[[Mapping[str, object]], Awaitable[None]]

__all__ = ["BacktestMarketManager", "resolve_run_window"]


def _ensure_datetime(value: object, *, field: str) -> datetime:
    if isinstance(value, datetime):
        candidate = value
    elif isinstance(value, str):
        token = value.strip()
        if token.endswith("Z"):
            token = token[:-1] + "+00:00"
        candidate = datetime.fromisoformat(token)
    else:
        raise ValueError(f"{field} is required")
    if candidate.tzinfo is None:
        candidate = candidate.replace(tzinfo=timezone.utc)
    return candidate.astimezone(timezone.utc)


def resolve_run_window(
    config: Mapping[str, object],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Return the [start, end] window for a run configuration."""

    start_value = start or config.get("start_at")
    end_value = end or config.get("end_at")
    if start_value is None or end_value is None:
        raise ValueError("start_at and end_at must be provided")
    start_dt = _ensure_datetime(start_value, field="start_at")
    end_dt = _ensure_datetime(end_value, field="end_at")
    if end_dt <= start_dt:
        raise ValueError("end_at must be later than start_at")
    return start_dt, end_dt


class BacktestMarketManager:
    """Load historical market data and replay it via :class:`EventScheduler`."""

    def __init__(
        self,
        loader: DataLoader,
        *,
        redis_channel: PubSubChannel | None = None,
        websocket_broadcast: BroadcastFunc | None = None,
        channel_base: str = "backtest",
        loop_tick_ms: int = 50,
        default_speed: float = 1.0,
    ) -> None:
        if loop_tick_ms <= 0:
            raise ValueError("loop_tick_ms must be positive")
        if default_speed <= 0:
            raise ValueError("default_speed must be positive")
        self._loader = loader
        self._redis_channel = redis_channel
        self._websocket_broadcast = websocket_broadcast
        self._channel_base = channel_base
        self._loop_tick_ms = loop_tick_ms
        self._default_speed = float(default_speed)
        self._default_timeframe = getattr(loader, "_default_timeframe", "bar_1s")
        self._lock = asyncio.Lock()
        self._schedulers: MutableMapping[str, EventScheduler] = {}
        self._scheduled_symbols: MutableMapping[str, set[str]] = {}
        self._timeframes: MutableMapping[str, str] = {}

    @property
    def loader(self) -> DataLoader:
        return self._loader

    def set_websocket_broadcast(self, callback: BroadcastFunc | None) -> None:
        self._websocket_broadcast = callback

    async def prepare_playback(
        self,
        run_id: str,
        config: Mapping[str, object],
        *,
        symbols: Sequence[str] | None = None,
        timeframe: str | None = None,
        speed: float | None = None,
        reset: bool = False,
    ) -> int:
        """Load market data for ``run_id`` and enqueue it for playback."""

        resolved_symbols = self._resolve_symbols(config, symbols)
        if not resolved_symbols:
            LOGGER.info("Run %s has no symbols configured for playback", run_id)
            return 0

        timeframe_value = self._resolve_timeframe(config, timeframe)
        speed_value = self._resolve_speed(config, speed)
        scheduler = await self._ensure_scheduler(run_id, speed=speed_value, reset=reset)

        start_dt, end_dt = resolve_run_window(config)

        total_events = 0
        for symbol in resolved_symbols:
            bars = await self._loader.load_klines(
                symbol,
                start=start_dt,
                end=end_dt,
                timeframe=timeframe_value,
            )
            events = [
                self._build_bar_event(run_id, symbol, timeframe_value, bar)
                for bar in bars
            ]
            if not events:
                continue
            await scheduler.schedule(events)
            total_events += len(events)

        if total_events:
            self._scheduled_symbols[run_id] = set(resolved_symbols)
            self._timeframes[run_id] = timeframe_value
        return total_events

    async def replay_run(self, run_id: str, config: Mapping[str, object]) -> None:
        """Convenience helper used by the run executor to replay historical data."""

        total = await self.prepare_playback(
            run_id,
            config,
            reset=True,
        )
        if total == 0:
            LOGGER.info("Run %s produced no market data for playback", run_id)
            return
        await self.start(run_id)
        await self.wait_until_complete(run_id)

    async def start(self, run_id: str) -> bool:
        scheduler = await self._get_scheduler(run_id)
        if scheduler is None:
            return False
        try:
            await scheduler.start()
        except RuntimeError:
            return False
        return True

    async def pause(self, run_id: str) -> bool:
        scheduler = await self._get_scheduler(run_id)
        if scheduler is None:
            return False
        return await scheduler.pause()

    async def resume(self, run_id: str) -> bool:
        scheduler = await self._get_scheduler(run_id)
        if scheduler is None:
            return False
        return await scheduler.resume()

    async def stop(self, run_id: str) -> bool:
        async with self._lock:
            scheduler = self._schedulers.pop(run_id, None)
        if scheduler is None:
            return False
        try:
            await scheduler.stop()
        finally:
            self._scheduled_symbols.pop(run_id, None)
            self._timeframes.pop(run_id, None)
        return True

    async def wait_until_complete(self, run_id: str) -> None:
        scheduler = await self._get_scheduler(run_id)
        if scheduler is None:
            return
        await scheduler.wait_until_complete()

    def get_symbols(self, run_id: str) -> Sequence[str]:
        return sorted(self._scheduled_symbols.get(run_id, ()))

    def get_timeframe(self, run_id: str) -> str | None:
        return self._timeframes.get(run_id)

    def _build_bar_event(
        self,
        run_id: str,
        symbol: str,
        timeframe: str,
        bar: Mapping[str, object],
    ) -> ScheduledEvent:
        timestamp_raw = bar.get("timestamp")
        timestamp = _ensure_datetime(timestamp_raw, field="timestamp")
        payload = {
            "run_id": run_id,
            "type": "market_bar",
            "symbol": symbol,
            "timeframe": timeframe,
            "data": dict(bar),
        }
        channel = self._channel_for(run_id, "bar", symbol)
        return ScheduledEvent(
            timestamp=timestamp,
            channel=channel,
            payload=payload,
            event_type="bar",
        )

    def _channel_for(self, run_id: str, stream: str, symbol: str) -> str:
        safe_symbol = symbol.replace(" ", "_")
        return f"{self._channel_base}.{run_id}.market.{stream}.{safe_symbol}"

    async def _get_scheduler(self, run_id: str) -> EventScheduler | None:
        async with self._lock:
            return self._schedulers.get(run_id)

    async def _ensure_scheduler(
        self,
        run_id: str,
        *,
        speed: float,
        reset: bool,
    ) -> EventScheduler:
        if reset:
            return await self._reset_scheduler(run_id, speed=speed)
        async with self._lock:
            scheduler = self._schedulers.get(run_id)
        if scheduler is None:
            scheduler = self._create_scheduler(speed=speed)
            async with self._lock:
                self._schedulers[run_id] = scheduler
        else:
            scheduler.update_speed(speed)
        return scheduler

    async def _reset_scheduler(self, run_id: str, *, speed: float) -> EventScheduler:
        async with self._lock:
            existing = self._schedulers.pop(run_id, None)
        if existing is not None:
            await existing.stop()
        scheduler = self._create_scheduler(speed=speed)
        async with self._lock:
            self._schedulers[run_id] = scheduler
        return scheduler

    def _create_scheduler(self, *, speed: float) -> EventScheduler:
        return EventScheduler(
            redis_channel=self._redis_channel,
            websocket_broadcast=self._websocket_broadcast,
            loop_tick_ms=self._loop_tick_ms,
            speed=speed,
        )

    def _resolve_symbols(
        self,
        config: Mapping[str, object],
        symbols: Sequence[str] | None,
    ) -> list[str]:
        if symbols:
            resolved = [str(symbol).strip() for symbol in symbols if str(symbol).strip()]
            if resolved:
                return resolved
        raw = config.get("symbols")
        if isinstance(raw, Sequence):
            resolved = [
                str(symbol).strip()
                for symbol in raw
                if not isinstance(symbol, (bytes, bytearray)) and str(symbol).strip()
            ]
            if resolved:
                return resolved
        return []

    def _resolve_timeframe(
        self,
        config: Mapping[str, object],
        timeframe: str | None,
    ) -> str:
        if isinstance(timeframe, str) and timeframe.strip():
            return timeframe.strip()
        candidate = config.get("timeframe") or config.get("data_timeframe")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        parameters = config.get("parameters")
        if isinstance(parameters, Mapping):
            param_candidate = parameters.get("timeframe") or parameters.get("bar_timeframe")
            if isinstance(param_candidate, str) and param_candidate.strip():
                return param_candidate.strip()
        return self._default_timeframe

    def _resolve_speed(
        self,
        config: Mapping[str, object],
        speed: float | None,
    ) -> float:
        if speed is not None:
            return self._normalise_speed(speed)
        candidate = config.get("playback_speed") or config.get("speed")
        parameters = config.get("parameters")
        if isinstance(parameters, Mapping):
            candidate = candidate or parameters.get("playback_speed") or parameters.get("speed")
        if candidate is None:
            return self._default_speed
        return self._normalise_speed(candidate)

    def _normalise_speed(self, value: object) -> float:
        try:
            speed = float(value)
        except (TypeError, ValueError):
            return self._default_speed
        if speed <= 0:
            return self._default_speed
        return speed
