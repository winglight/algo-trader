from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Mapping

from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from src.server.orders import OrderServiceClient
from .config import RiskServiceSettings


_KEY_SETTINGS = "risk:global:settings"
_KEY_INITIAL = "risk:global:today:initial_equity"
_KEY_DRAW_RATIO = "risk:global:today:drawdown_ratio"
_KEY_LOSS_STREAK_TRADES = "risk:global:loss_streak:trades"
_KEY_LOSS_STREAK_DAYS = "risk:global:loss_streak:days"
_KEY_HALT_DAILY = "risk:global:halt:daily_active"
_KEY_HALT_UNTIL = "risk:global:halt:until"
_KEY_DAY_DATE = "risk:global:day:date"


@dataclass(slots=True)
class GlobalRiskSettings:
    max_drawdown_ratio: float
    max_loss_streak_trades: int
    consecutive_loss_days_threshold: int
    halt_duration_days: int


class GlobalRiskCache:
    def __init__(self, manager: RedisClientManager) -> None:
        self._manager = manager

    async def _client(self):
        return await self._manager.get_client()

    async def load_settings(self) -> GlobalRiskSettings | None:
        client = await self._client()
        raw = await client.get(_KEY_SETTINGS)
        if not raw:
            return None
        try:
            import json
            data = json.loads(raw)
            return GlobalRiskSettings(
                max_drawdown_ratio=float(data.get("max_drawdown_ratio", 0.05)),
                max_loss_streak_trades=int(data.get("max_loss_streak_trades", 3)),
                consecutive_loss_days_threshold=int(data.get("consecutive_loss_days_threshold", 2)),
                halt_duration_days=int(data.get("halt_duration_days", 1)),
            )
        except Exception:
            return None

    async def save_settings(self, settings: GlobalRiskSettings) -> None:
        client = await self._client()
        payload = {
            "max_drawdown_ratio": settings.max_drawdown_ratio,
            "max_loss_streak_trades": settings.max_loss_streak_trades,
            "consecutive_loss_days_threshold": settings.consecutive_loss_days_threshold,
            "halt_duration_days": settings.halt_duration_days,
        }
        import json
        await client.set(_KEY_SETTINGS, json.dumps(payload))

    async def set_day_initial_equity(self, value: float) -> None:
        client = await self._client()
        await client.set(_KEY_INITIAL, str(float(value)))

    async def get_day_initial_equity(self) -> float | None:
        client = await self._client()
        raw = await client.get(_KEY_INITIAL)
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    async def set_drawdown_ratio(self, ratio: float) -> None:
        client = await self._client()
        await client.set(_KEY_DRAW_RATIO, str(float(ratio)))

    async def get_drawdown_ratio(self) -> float:
        client = await self._client()
        raw = await client.get(_KEY_DRAW_RATIO)
        try:
            return float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    async def set_loss_streak_trades(self, count: int) -> None:
        client = await self._client()
        await client.set(_KEY_LOSS_STREAK_TRADES, str(int(count)))

    async def get_loss_streak_trades(self) -> int:
        client = await self._client()
        raw = await client.get(_KEY_LOSS_STREAK_TRADES)
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    async def set_loss_streak_days(self, count: int) -> None:
        client = await self._client()
        await client.set(_KEY_LOSS_STREAK_DAYS, str(int(count)))

    async def get_loss_streak_days(self) -> int:
        client = await self._client()
        raw = await client.get(_KEY_LOSS_STREAK_DAYS)
        try:
            return int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    async def set_daily_halt(self, active: bool) -> None:
        client = await self._client()
        await client.set(_KEY_HALT_DAILY, "1" if active else "0")

    async def is_daily_halt(self) -> bool:
        client = await self._client()
        raw = await client.get(_KEY_HALT_DAILY)
        return str(raw).strip() == "1"

    async def set_halt_until(self, until_iso: str | None) -> None:
        client = await self._client()
        if until_iso:
            await client.set(_KEY_HALT_UNTIL, until_iso)
        else:
            await client.delete(_KEY_HALT_UNTIL)

    async def get_halt_until(self) -> str | None:
        client = await self._client()
        raw = await client.get(_KEY_HALT_UNTIL)
        return str(raw).strip() if raw else None

    async def set_day_date(self, date_key: str) -> None:
        client = await self._client()
        await client.set(_KEY_DAY_DATE, date_key)

    async def get_day_date(self) -> str | None:
        client = await self._client()
        raw = await client.get(_KEY_DAY_DATE)
        return str(raw).strip() if raw else None


class GlobalRiskRuntime:
    def __init__(
        self,
        settings: RiskServiceSettings,
        redis_manager: RedisClientManager,
        pubsub: PubSubChannel,
        orders_client: OrderServiceClient | None,
    ) -> None:
        self._settings = settings
        self._cache = GlobalRiskCache(redis_manager)
        self._pubsub = pubsub
        self._orders_client = orders_client
        self._tz = ZoneInfo(settings.market_timezone or "UTC")
        self._tasks: list[asyncio.Task[None]] = []
        self._shutdown = asyncio.Event()

    async def start(self) -> None:
        if self._tasks:
            return
        self._shutdown.clear()
        snap_channel = f"{self._settings.account_channel_prefix}{self._settings.account_snapshots_channel}"
        self._tasks.append(asyncio.create_task(self._consume_account_snapshots(snap_channel)))
        if self._orders_client is not None:
            self._tasks.append(asyncio.create_task(self._poll_orders_pnl()))
        self._tasks.append(asyncio.create_task(self._day_boundary_watcher()))

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._shutdown.set()

    async def wait_stopped(self) -> None:
        await self._shutdown.wait()

    async def _consume_account_snapshots(self, channel: str) -> None:
        try:
            async for payload in await self._pubsub.listen(channel):
                if not isinstance(payload, Mapping):
                    continue
                metrics = payload.get("metrics")
                if not isinstance(metrics, Mapping):
                    continue
                equity_raw = metrics.get("NetLiquidation") or metrics.get("EquityWithLoanValue")
                try:
                    equity = float(equity_raw) if equity_raw is not None else None
                except (TypeError, ValueError):
                    equity = None
                if equity is None:
                    continue
                await self._ensure_initial_equity()
                initial = await self._cache.get_day_initial_equity()
                if initial is None:
                    await self._cache.set_day_initial_equity(equity)
                    initial = equity
                if initial and initial > 0:
                    ratio = max(0.0, (initial - equity) / initial)
                    await self._cache.set_drawdown_ratio(ratio)
                    await self._evaluate_daily_halt()
        except asyncio.CancelledError:
            raise

    async def _poll_orders_pnl(self) -> None:
        interval = max(1.0, float(self._settings.orders_poll_interval_seconds or 10.0))
        try:
            while True:
                await self._evaluate_loss_streak_trades()
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise

    async def _day_boundary_watcher(self) -> None:
        try:
            while True:
                now = datetime.now(self._tz)
                day_key = now.strftime("%Y-%m-%d")
                prev = await self._cache.get_day_date()
                if prev != day_key:
                    await self._cache.set_day_date(day_key)
                    await self._reset_daily_halt()
                    await self._evaluate_loss_streak_days()
                await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            raise

    async def _reset_daily_halt(self) -> None:
        await self._cache.set_daily_halt(False)
        await self._cache.set_loss_streak_trades(0)
        await self._cache.set_drawdown_ratio(0.0)

    async def _evaluate_daily_halt(self) -> None:
        settings = await self._cache.load_settings()
        if settings is None:
            settings = GlobalRiskSettings(0.05, 3, 2, 1)
        ratio = await self._cache.get_drawdown_ratio()
        loss_trades = await self._cache.get_loss_streak_trades()
        should_halt = (ratio >= settings.max_drawdown_ratio) or (
            loss_trades >= settings.max_loss_streak_trades
        )
        await self._cache.set_daily_halt(should_halt)
        if should_halt:
            await self._publish_global_halt_notification("daily")

    async def _evaluate_loss_streak_trades(self) -> None:
        if self._orders_client is None:
            return
        try:
            response = await self._orders_client.list_orders(status=["FILLED", "PARTIALLY_FILLED"], page=1, page_size=50)
        except Exception:
            return
        items = response.get("items") if isinstance(response, Mapping) else None
        if not isinstance(items, list):
            return
        # Count consecutive negative realized PnL from most recent backwards until first non-negative
        count = 0
        for item in items:
            pnl = item.get("realized_pnl") if isinstance(item, Mapping) else None
            try:
                pnl_value = float(pnl) if pnl is not None else 0.0
            except (TypeError, ValueError):
                pnl_value = 0.0
            if pnl_value < 0:
                count += 1
            else:
                break
        await self._cache.set_loss_streak_trades(count)
        await self._evaluate_daily_halt()

    async def _evaluate_loss_streak_days(self) -> None:
        settings = await self._cache.load_settings()
        if settings is None:
            settings = GlobalRiskSettings(0.05, 3, 2, 1)
        # Approximate day PnL using last orders list delta; if needed, extend to repository
        if self._orders_client is None:
            return
        try:
            response = await self._orders_client.list_orders(status=["FILLED", "PARTIALLY_FILLED"], page=1, page_size=200)
        except Exception:
            return
        items = response.get("items") if isinstance(response, Mapping) else None
        day_pnl = 0.0
        if isinstance(items, list):
            now = datetime.now(self._tz)
            day_start = datetime(now.year, now.month, now.day, tzinfo=self._tz)
            for item in items:
                updated_at = item.get("updated_at") if isinstance(item, Mapping) else None
                try:
                    ts = datetime.fromisoformat(str(updated_at)) if updated_at else None
                except Exception:
                    ts = None
                if ts and ts >= day_start:
                    pnl = item.get("realized_pnl")
                    try:
                        pnl_value = float(pnl) if pnl is not None else 0.0
                    except (TypeError, ValueError):
                        pnl_value = 0.0
                    day_pnl += pnl_value
        days = await self._cache.get_loss_streak_days()
        if day_pnl < 0:
            days += 1
        else:
            days = 0
        await self._cache.set_loss_streak_days(days)
        if days >= settings.consecutive_loss_days_threshold:
            until = self._compute_halt_until(settings.halt_duration_days)
            await self._cache.set_halt_until(until)
            await self._publish_global_halt_notification("global", until)

    def _compute_halt_until(self, duration_days: int) -> str:
        now = datetime.now(self._tz)
        until = now + timedelta(days=max(1, int(duration_days)))
        # Weekend deferral to next Monday 00:00
        while until.weekday() >= 5:  # 5=Sat,6=Sun
            until += timedelta(days=1)
        until_midnight = datetime(until.year, until.month, until.day, tzinfo=self._tz)
        return until_midnight.astimezone(datetime.utcnow().tzinfo or ZoneInfo("UTC")).isoformat()

    async def _publish_global_halt_notification(self, scope: str, until_iso: str | None = None) -> None:
        # risk notifications can be published via Redis channel; reuse alerts channel if needed
        try:
            await self._pubsub.publish(
                "risk.alert",
                {
                    "event": "GLOBAL_TRADING_HALTED",
                    "scope": scope,
                    "until": until_iso,
                    "created_at": datetime.utcnow().isoformat(),
                },
            )
        except Exception:
            pass

