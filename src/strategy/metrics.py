"""Strategy metrics collection and summarisation utilities."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

__all__ = [
    "FillEvent",
    "StrategyMetricsStore",
    "InMemoryMetricsStore",
    "StrategyPerformanceService",
    "StrategyMetricsScheduler",
]


def _normalise_strategy_key(strategy_id: int | str) -> str:
    """Return a canonical key for metrics storage."""

    if isinstance(strategy_id, int):
        return f"id:{strategy_id}"
    text = str(strategy_id).strip()
    if not text:
        raise ValueError("strategy identifier cannot be empty")
    if text.isdigit():
        return f"id:{int(text)}"
    return f"slug:{text}"


@dataclass(slots=True)
class FillEvent:
    """A trade fill emitted by a running strategy."""

    strategy_id: int | str
    timestamp: datetime
    quantity: float
    price: float
    side: str
    pnl: float
    order_id: str | None = None
    metadata: Mapping[str, Any] | None = None
    strategy_slug: str | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload = {
            "strategy_id": self.strategy_id,
            "timestamp": self.timestamp.isoformat(),
            "quantity": self.quantity,
            "price": self.price,
            "side": self.side,
            "pnl": self.pnl,
        }
        slug = self.strategy_slug
        if slug is None and isinstance(self.strategy_id, str):
            slug = self.strategy_id
        if slug:
            payload["name"] = slug
        if self.order_id is not None:
            payload["order_id"] = self.order_id
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


class StrategyMetricsStore:
    """Interface for metrics persistence backends."""

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def set_performance_summary(
        self, strategy_id: int | str, period: str, summary: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_performance_summary(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def append_fill(self, strategy_id: int | str, fill: FillEvent) -> None:
        raise NotImplementedError

    async def list_fills(
        self, strategy_id: int | str, *, start: datetime | None = None
    ) -> List[FillEvent]:
        raise NotImplementedError


class InMemoryMetricsStore(StrategyMetricsStore):
    """A metrics store backed by dictionaries, primarily for testing."""

    def __init__(self) -> None:
        self.realtime: Dict[str, Dict[str, Any]] = {}
        self.performance: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.fills: Dict[str, List[FillEvent]] = {}
        self.runtime: Dict[str, Dict[str, Any]] = {}

    def _key(self, strategy_id: int | str) -> str:
        return _normalise_strategy_key(strategy_id)

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        self.realtime[self._key(strategy_id)] = dict(metrics)

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return self.realtime.get(self._key(strategy_id))

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        self.runtime[self._key(strategy_id)] = dict(snapshot)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return self.runtime.get(self._key(strategy_id))

    async def set_performance_summary(
        self, strategy_id: int | str, period: str, summary: Mapping[str, Any]
    ) -> None:
        key = self._key(strategy_id)
        self.performance.setdefault(key, {})[period] = dict(summary)

    async def get_performance_summary(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        return self.performance.get(self._key(strategy_id), {}).get(period)

    async def append_fill(self, strategy_id: int | str, fill: FillEvent) -> None:
        self.fills.setdefault(self._key(strategy_id), []).append(fill)

    async def list_fills(
        self, strategy_id: int | str, *, start: datetime | None = None
    ) -> List[FillEvent]:
        events = self.fills.get(self._key(strategy_id), [])
        if start is None:
            return list(events)
        return [event for event in events if event.timestamp >= start]


class StrategyPerformanceService:
    """Aggregate fill events into performance metrics."""

    def __init__(
        self,
        store: StrategyMetricsStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def current_time(self) -> datetime:
        """Expose the clock used for metrics calculations."""

        return self._clock()

    async def update_on_fill(self, strategy_id: int | str, fill: FillEvent) -> None:
        await self._store.append_fill(strategy_id, fill)

    async def summarize(self, strategy_id: int | str, period: str) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        summary = self._compute_summary(fills)
        await self._store.set_performance_summary(strategy_id, period, summary)
        return summary

    async def list_orders(
        self, strategy_id: int | str, period: str, page: int = 1, page_size: int = 50
    ) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        fills.sort(key=lambda event: event.timestamp, reverse=True)
        offset = (page - 1) * page_size
        page_items = fills[offset : offset + page_size]
        return {
            "items": [event.as_dict() for event in page_items],
            "total": len(fills),
            "page": page,
            "page_size": page_size,
            "has_next": offset + page_size < len(fills),
        }

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return await self._store.get_realtime_metrics(strategy_id)

    async def publish_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        await self._store.set_realtime_metrics(strategy_id, metrics)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return await self._store.get_runtime_snapshot(strategy_id)

    async def publish_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        await self._store.set_runtime_snapshot(strategy_id, snapshot)

    async def refresh_runtime_snapshot(self, strategy_id: int | str) -> Mapping[str, Any]:
        summary = await self.summarize(strategy_id, "day")
        refreshed_at = self.current_time()
        if refreshed_at.tzinfo is None:
            refreshed_at = refreshed_at.replace(tzinfo=timezone.utc)
        else:
            refreshed_at = refreshed_at.astimezone(timezone.utc)
        snapshot = {
            "summary": dict(summary),
            "refreshed_at": refreshed_at.isoformat(),
        }
        await self.publish_runtime_snapshot(strategy_id, snapshot)
        return snapshot

    def _period_start(self, period: str) -> datetime | None:
        period = period.lower()
        if period in {"all", "lifetime"}:
            return None
        now = self._clock()
        if period == "day":
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "week":
            start_of_week = now - timedelta(days=now.weekday())
            return start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)
        if period == "month":
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if period in {"year", "ytd"}:
            return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        if period.endswith("d") and period[:-1].isdigit():
            days = int(period[:-1])
            return now - timedelta(days=days)
        if period.endswith("w") and period[:-1].isdigit():
            weeks = int(period[:-1])
            return now - timedelta(weeks=weeks)
        raise ValueError(f"Unsupported period: {period}")

    @staticmethod
    def _compute_summary(fills: Iterable[FillEvent]) -> Dict[str, Any]:
        fills = sorted(list(fills), key=lambda item: item.timestamp)
        trade_count = len(fills)
        if trade_count == 0:
            return {
                "trade_count": 0,
                "win_trades": 0,
                "loss_trades": 0,
                "total_pnl": 0.0,
                "avg_win": 0.0,
                "avg_loss": 0.0,
                "profit_factor": 0.0,
                "win_rate": 0.0,
                "max_drawdown": 0.0,
                "sharpe_ratio": 0.0,
                "avg_trade_duration_seconds": 0.0,
            }

        wins = [fill for fill in fills if fill.pnl > 0]
        losses = [fill for fill in fills if fill.pnl < 0]
        total_pnl = sum(fill.pnl for fill in fills)
        total_profit = sum(fill.pnl for fill in wins)
        total_loss = -sum(fill.pnl for fill in losses)
        win_trades = len(wins)
        loss_trades = len(losses)

        avg_win = total_profit / win_trades if win_trades else 0.0
        avg_loss = total_loss / loss_trades if loss_trades else 0.0
        profit_factor = (total_profit / total_loss) if total_loss else (float("inf") if total_profit else 0.0)
        win_rate = win_trades / trade_count if trade_count else 0.0

        cumulative = StrategyPerformanceService._build_cumulative_pnl(fills)
        max_drawdown = StrategyPerformanceService._calculate_max_drawdown(cumulative)
        sharpe_ratio = StrategyPerformanceService._calculate_sharpe_ratio([fill.pnl for fill in fills])
        avg_duration = StrategyPerformanceService._average_trade_duration_seconds(fills)

        return {
            "trade_count": trade_count,
            "win_trades": win_trades,
            "loss_trades": loss_trades,
            "total_pnl": total_pnl,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "win_rate": win_rate,
            "max_drawdown": max_drawdown,
            "sharpe_ratio": sharpe_ratio,
            "avg_trade_duration_seconds": avg_duration,
        }

    async def get_visual_metrics(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        fills = sorted(fills, key=lambda item: item.timestamp)
        cumulative = self._build_cumulative_pnl(fills)
        drawdown = self._build_drawdown_series(cumulative)
        distribution = self._build_distribution_series(fills)
        win_loss = [
            {"label": "win", "value": len([fill for fill in fills if fill.pnl > 0])},
            {"label": "loss", "value": len([fill for fill in fills if fill.pnl < 0])},
        ]
        return {
            "cumulative_pnl": cumulative,
            "drawdown": drawdown,
            "distribution": distribution,
            "win_loss": win_loss,
        }

    async def get_pnl_calendar(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any]:
        start = self._period_start(period)
        fills = await self._store.list_fills(strategy_id, start=start)
        fills = sorted(fills, key=lambda item: item.timestamp)
        if not fills:
            return {"months": [], "start": None, "end": None}

        daily_totals: Dict[str, float] = defaultdict(float)
        for fill in fills:
            date = fill.timestamp.date()
            daily_totals[date.isoformat()] += fill.pnl

        months: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for day in sorted(daily_totals):
            month = day[:7]
            months[month].append({"date": day, "pnl": daily_totals[day]})

        ordered_months = [
            {"month": month, "days": entries}
            for month, entries in sorted(months.items(), key=lambda item: item[0])
        ]

        return {
            "months": ordered_months,
            "start": min(daily_totals),
            "end": max(daily_totals),
        }

    async def get_candles(
        self,
        strategy_id: int | str,
        *,
        interval: str = "5m",
        include_dom: bool = False,
        include_trend: bool = False,
    ) -> Mapping[str, Any]:
        fills = await self._store.list_fills(strategy_id)
        fills = sorted(fills, key=lambda item: item.timestamp)
        candles = self._build_candles(fills, interval)
        signals = [
            {
                "timestamp": fill.timestamp.isoformat(),
                "side": fill.side,
                "price": fill.price,
                "pnl": fill.pnl,
            }
            for fill in fills
        ]
        payload: Dict[str, Any] = {
            "interval": interval,
            "candles": candles,
            "signals": signals,
        }
        if include_dom:
            payload["dom"] = []
        if include_trend:
            payload["trend"] = self._compute_trend_lines(candles)
        return payload

    @staticmethod
    def _build_cumulative_pnl(fills: Sequence[FillEvent]) -> List[Dict[str, Any]]:
        cumulative: List[Dict[str, Any]] = []
        running_total = 0.0
        for fill in fills:
            running_total += fill.pnl
            cumulative.append({
                "timestamp": fill.timestamp.isoformat(),
                "value": running_total,
            })
        return cumulative

    @staticmethod
    def _build_drawdown_series(cumulative: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        drawdown: List[Dict[str, Any]] = []
        peak = 0.0
        for point in cumulative:
            value = float(point.get("value", 0.0))
            peak = max(peak, value)
            drawdown.append({
                "timestamp": str(point.get("timestamp")),
                "value": value - peak,
            })
        return drawdown

    @staticmethod
    def _build_distribution_series(fills: Sequence[FillEvent]) -> List[Dict[str, Any]]:
        if not fills:
            return []
        pnl_values = [fill.pnl for fill in fills]
        min_pnl = min(pnl_values)
        max_pnl = max(pnl_values)
        if math.isclose(min_pnl, max_pnl):
            return [{"bucket": f"{min_pnl:.2f}", "value": len(pnl_values)}]

        bucket_count = 10
        step = (max_pnl - min_pnl) / bucket_count
        buckets = [0 for _ in range(bucket_count)]

        for value in pnl_values:
            index = int((value - min_pnl) / step)
            if index >= bucket_count:
                index = bucket_count - 1
            buckets[index] += 1

        return [
            {
                "bucket": f"{min_pnl + i * step:.2f}",
                "value": buckets[i],
            }
            for i in range(bucket_count)
        ]

    @staticmethod
    def _calculate_max_drawdown(cumulative: Sequence[Mapping[str, Any]]) -> float:
        if not cumulative:
            return 0.0
        peak = cumulative[0]["value"] if cumulative else 0.0
        max_drawdown = 0.0
        for point in cumulative:
            value = float(point.get("value", 0.0))
            peak = max(peak, value)
            drawdown = peak - value
            if drawdown > max_drawdown:
                max_drawdown = drawdown
        return max_drawdown

    @staticmethod
    def _calculate_sharpe_ratio(pnls: Iterable[float]) -> float:
        pnls = list(pnls)
        if len(pnls) < 2:
            return 0.0
        mean = sum(pnls) / len(pnls)
        variance = sum((value - mean) ** 2 for value in pnls) / (len(pnls) - 1)
        std_dev = math.sqrt(variance)
        if math.isclose(std_dev, 0.0):
            return 0.0
        return (mean / std_dev) * math.sqrt(len(pnls))

    @staticmethod
    def _average_trade_duration_seconds(fills: Sequence[FillEvent]) -> float:
        if len(fills) < 2:
            return 0.0
        durations = [
            (fills[idx].timestamp - fills[idx - 1].timestamp).total_seconds()
            for idx in range(1, len(fills))
        ]
        return sum(durations) / len(durations)

    @staticmethod
    def _parse_interval(interval: str) -> timedelta:
        interval = interval.lower().strip()
        if interval.endswith("ms") and interval[:-2].isdigit():
            return timedelta(milliseconds=int(interval[:-2]))
        if interval.endswith("s") and interval[:-1].isdigit():
            return timedelta(seconds=int(interval[:-1]))
        if interval.endswith("m") and interval[:-1].isdigit():
            return timedelta(minutes=int(interval[:-1]))
        if interval.endswith("h") and interval[:-1].isdigit():
            return timedelta(hours=int(interval[:-1]))
        if interval.endswith("d") and interval[:-1].isdigit():
            return timedelta(days=int(interval[:-1]))
        raise ValueError(f"Unsupported interval: {interval}")

    @classmethod
    def _build_candles(cls, fills: Sequence[FillEvent], interval: str) -> List[Dict[str, Any]]:
        if not fills:
            return []
        delta = cls._parse_interval(interval)
        tzinfo = fills[0].timestamp.tzinfo or timezone.utc
        buckets: Dict[int, List[FillEvent]] = defaultdict(list)
        epoch = datetime(1970, 1, 1, tzinfo=tzinfo)
        for fill in fills:
            timestamp = fill.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=tzinfo)
            else:
                timestamp = timestamp.astimezone(tzinfo)
            elapsed = timestamp - epoch
            bucket_index = int(elapsed / delta)
            buckets[bucket_index].append(fill)

        candles: List[Tuple[int, List[FillEvent]]] = sorted(buckets.items(), key=lambda item: item[0])
        result: List[Dict[str, Any]] = []
        for bucket_index, bucket_fills in candles:
            bucket_fills.sort(key=lambda item: item.timestamp)
            open_price = bucket_fills[0].price
            close_price = bucket_fills[-1].price
            high_price = max(fill.price for fill in bucket_fills)
            low_price = min(fill.price for fill in bucket_fills)
            volume = sum(abs(fill.quantity) for fill in bucket_fills)
            timestamp = epoch + delta * bucket_index
            result.append(
                {
                    "timestamp": timestamp.isoformat(),
                    "open": open_price,
                    "high": high_price,
                    "low": low_price,
                    "close": close_price,
                    "volume": volume,
                }
            )
        return result

    @staticmethod
    def _compute_trend_lines(candles: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        if not candles:
            return []
        trend: List[Dict[str, Any]] = []
        rolling: List[float] = []
        window = 5
        for candle in candles:
            close = float(candle.get("close", 0.0))
            rolling.append(close)
            if len(rolling) > window:
                rolling.pop(0)
            trend.append(
                {
                    "timestamp": candle.get("timestamp"),
                    "value": sum(rolling) / len(rolling),
                }
            )
        return trend


class StrategyMetricsScheduler:
    """Background scheduler that refreshes strategy metrics periodically."""

    def __init__(
        self,
        performance_service: StrategyPerformanceService,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        self._performance_service = performance_service
        self._interval = interval_seconds
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._stop_signals: Dict[str, asyncio.Event] = {}
        self._identities: Dict[str, tuple[int | str, str | None]] = {}
        self._slug_lookup: Dict[str, str] = {}
        self._id_lookup: Dict[int, str] = {}

    def _task_key(self, strategy_id: int | str, slug: str | None) -> str:
        if isinstance(strategy_id, int):
            return _normalise_strategy_key(strategy_id)
        if isinstance(strategy_id, str):
            text = strategy_id.strip()
            if text.isdigit():
                return _normalise_strategy_key(int(text))
            if text:
                return _normalise_strategy_key(text)
        if slug:
            return _normalise_strategy_key(slug)
        raise ValueError("strategy identifier required")

    def _resolve_key(self, strategy_id: int | str, slug: str | None) -> str | None:
        if slug and slug in self._slug_lookup:
            return self._slug_lookup[slug]
        if isinstance(strategy_id, int) and strategy_id in self._id_lookup:
            return self._id_lookup[strategy_id]
        key = _normalise_strategy_key(strategy_id)
        if key in self._tasks:
            return key
        return None

    async def start_realtime_metrics(
        self, strategy_id: int | str, *, slug: str | None = None
    ) -> None:
        key = self._task_key(strategy_id, slug)
        if key in self._tasks:
            return
        stop_event = asyncio.Event()
        self._stop_signals[key] = stop_event
        self._identities[key] = (strategy_id, slug)
        if slug:
            self._slug_lookup[slug] = key
        if isinstance(strategy_id, int):
            self._id_lookup[strategy_id] = key
        task = asyncio.create_task(
            self._refresh_loop(strategy_id, stop_event)
        )
        self._tasks[key] = task

    async def stop_realtime_metrics(
        self, strategy_id: int | str, *, slug: str | None = None
    ) -> None:
        key = self._resolve_key(strategy_id, slug)
        if key is None:
            return
        stop_event = self._stop_signals.pop(key, None)
        if stop_event is not None:
            stop_event.set()
        task = self._tasks.pop(key, None)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        identity = self._identities.pop(key, None)
        if identity is not None:
            stored_id, stored_slug = identity
            if isinstance(stored_id, int):
                self._id_lookup.pop(stored_id, None)
            if stored_slug:
                self._slug_lookup.pop(stored_slug, None)

    async def shutdown(self) -> None:
        for key, (strategy_id, slug) in list(self._identities.items()):
            await self.stop_realtime_metrics(strategy_id, slug=slug)

    async def _refresh_loop(
        self, strategy_id: int | str, stop_event: asyncio.Event
    ) -> None:
        target = strategy_id
        if isinstance(strategy_id, str) and strategy_id.isdigit():
            target = int(strategy_id)
        while not stop_event.is_set():
            summary = await self._performance_service.summarize(target, "day")
            await self._performance_service.publish_realtime_metrics(target, summary)
            await self._performance_service.refresh_runtime_snapshot(target)
            await asyncio.sleep(self._interval)
