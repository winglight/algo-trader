"""Screener execution and scheduling helpers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from zoneinfo import ZoneInfo

from .registry import StrategyScheduleModel
from .schedule import StrategySchedule
from .screener_repository import ScreenerResultRepository
from .repository import StrategyRepository
from ..ib import IBAsyncClient, IBGatewaySettings, IBMarketDataError
from ..server.market_data import MarketDataServiceClient
from ..redis_client.pubsub import PubSubChannel

LOGGER = logging.getLogger(__name__)

_DEFAULT_MARKET_TIMEZONE = "America/New_York"
_MARKET_OPEN_TIME = time(9, 30)
_MARKET_CLOSE_TIME = time(16, 0)


@dataclass(slots=True)
class ScreenerScheduleEntry:
    strategy_id: int
    schedule: StrategySchedule
    timezone: str


@dataclass(slots=True)
class ScreenerRunSummary:
    run_id: str
    strategy_id: int
    run_at: datetime
    trading_date: date
    result_count: int
    symbols: list[Mapping[str, Any]] = field(default_factory=list)


class ScreenerService:
    """Run IB screeners, persist results, and update prices."""

    def __init__(
        self,
        *,
        strategy_repository: StrategyRepository,
        screener_repository: ScreenerResultRepository,
        market_data_client: MarketDataServiceClient | None = None,
        pubsub_channel: PubSubChannel | None = None,
        metadata_cache_path: str | None = None,
        results_channel: str | None = None,
        market_timezone: str | None = None,
        default_profile: Mapping[str, Any] | None = None,
        ib_client_factory: Callable[[], IBAsyncClient] | None = None,
    ) -> None:
        self._strategy_repository = strategy_repository
        self._screener_repository = screener_repository
        self._market_data_client = market_data_client
        self._pubsub_channel = pubsub_channel
        self._metadata_cache_path = metadata_cache_path
        self._results_channel = results_channel or "strategy.screener"
        self._market_timezone = market_timezone or _DEFAULT_MARKET_TIMEZONE
        self._default_profile = dict(default_profile or {})
        self._ib_client_factory = ib_client_factory or self._default_ib_client_factory
        self._schedule_entries: dict[int, ScreenerScheduleEntry] = {}
        self._last_run_dates: dict[int, date] = {}
        self._scheduler_task: asyncio.Task | None = None
        self._price_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    def register_strategy(self, strategy_id: int, schedule_payload: Mapping[str, Any] | None) -> None:
        if not schedule_payload:
            self._schedule_entries.pop(strategy_id, None)
            return
        schedule = self._build_schedule(schedule_payload)
        timezone_name = getattr(schedule, "timezone", None) or self._market_timezone
        self._schedule_entries[strategy_id] = ScreenerScheduleEntry(
            strategy_id=strategy_id,
            schedule=schedule,
            timezone=timezone_name,
        )

    def unregister_strategy(self, strategy_id: int) -> None:
        self._schedule_entries.pop(strategy_id, None)
        self._last_run_dates.pop(strategy_id, None)

    async def start(self) -> None:
        if self._scheduler_task is not None:
            return
        self._stop_event.clear()
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(), name="screener-scheduler"
        )
        self._price_task = asyncio.create_task(
            self._price_update_loop(), name="screener-price-updater"
        )

    async def shutdown(self) -> None:
        self._stop_event.set()
        for task in (self._scheduler_task, self._price_task):
            if task is None:
                continue
            task.cancel()
        for task in (self._scheduler_task, self._price_task):
            if task is None:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._scheduler_task = None
        self._price_task = None
        if self._market_data_client is not None:
            try:
                await self._market_data_client.aclose()
            except Exception:
                LOGGER.debug("Failed to close screener market data client", exc_info=True)

    async def get_metadata(self) -> dict[str, Any]:
        if self._metadata_cache_path:
            try:
                with open(self._metadata_cache_path, "r", encoding="utf-8") as handle:
                    cached = handle.read()
                if cached:
                    return {"source": "cache", "metadata": cached}
            except FileNotFoundError:
                pass
            except Exception:
                LOGGER.debug("Failed to read screener metadata cache", exc_info=True)
        client = self._ib_client_factory()
        try:
            metadata = await client.request_scanner_parameters()
        finally:
            await client.disconnect()
        if self._metadata_cache_path and metadata:
            try:
                with open(self._metadata_cache_path, "w", encoding="utf-8") as handle:
                    handle.write(metadata)
            except Exception:
                LOGGER.debug("Failed to write screener metadata cache", exc_info=True)
        return {"source": "ib", "metadata": metadata}

    async def run_screener(
        self, strategy_id: int, *, manual: bool = False
    ) -> ScreenerRunSummary:
        record = await self._strategy_repository.get_record(strategy_id)
        if record is None:
            raise ValueError(f"Strategy {strategy_id} not found")
        config = record.to_config()
        profile = dict(self._default_profile)
        if config.screener_profile:
            profile.update(config.screener_profile)
        schedule_payload = config.screener_schedule or {}
        run_at = datetime.now(timezone.utc)
        trading_date = self._resolve_trading_date(run_at, schedule_payload)
        symbols = await self._execute_scan(profile)
        run_id = uuid4().hex

        result_record = await self._screener_repository.create_result(
            strategy_ref_id=record.id,
            run_id=run_id,
            run_at=run_at,
            trading_date=trading_date,
            screener_profile=profile,
            screener_schedule=schedule_payload,
            symbols=symbols,
        )
        summary = ScreenerRunSummary(
            run_id=run_id,
            strategy_id=record.id,
            run_at=result_record.run_at,
            trading_date=result_record.trading_date,
            result_count=len(symbols),
            symbols=symbols,
        )
        await self._publish_event(
            "screener_run_completed",
            {
                "strategy_id": record.id,
                "run_id": run_id,
                "run_at": result_record.run_at.isoformat(),
                "trading_date": result_record.trading_date.isoformat(),
                "result_count": len(symbols),
                "manual": manual,
            },
        )
        return summary

    async def update_prices(self, trading_date: date) -> int:
        pending = await self._screener_repository.list_pending_price_updates(trading_date)
        if not pending:
            return 0
        if self._market_data_client is None:
            LOGGER.debug("Market data client unavailable for screener price updates")
            return 0
        updated = 0
        for record in pending:
            prices = await self._fetch_daily_prices(record.symbol, trading_date)
            if prices is None:
                continue
            open_price, close_price = prices
            return_rate = None
            if open_price is not None and close_price is not None and open_price != 0:
                return_rate = (close_price - open_price) / open_price
            await self._screener_repository.update_symbol_prices(
                record.id,
                open_price=open_price,
                close_price=close_price,
                return_rate=return_rate,
            )
            updated += 1
        if updated:
            await self._publish_event(
                "screener_prices_updated",
                {"trading_date": trading_date.isoformat(), "updated": updated},
            )
        return updated

    async def _execute_scan(self, profile: Mapping[str, Any]) -> list[dict[str, Any]]:
        client = self._ib_client_factory()
        try:
            results = await client.request_scanner_data(profile)
        except IBMarketDataError as exc:
            LOGGER.exception("IB scanner request failed: %s", exc)
            raise
        finally:
            await client.disconnect()
        normalized: list[dict[str, Any]] = []
        for index, entry in enumerate(results):
            symbol = (
                entry.get("symbol")
                or entry.get("localSymbol")
                or entry.get("symbol_raw")
                or ""
            )
            symbol = str(symbol).strip()
            if not symbol:
                continue
            normalized.append(
                {
                    "symbol": symbol,
                    "rank": entry.get("rank", index + 1),
                    "metadata": entry,
                }
            )
        return normalized

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = datetime.now(timezone.utc)
                for entry in list(self._schedule_entries.values()):
                    local_now = now.astimezone(ZoneInfo(entry.timezone))
                    if not entry.schedule.is_active_at(local_now):
                        continue
                    trading_date = self._resolve_trading_date(now, {"timezone": entry.timezone})
                    last_run = self._last_run_dates.get(entry.strategy_id)
                    if last_run == trading_date:
                        continue
                    try:
                        await self.run_screener(entry.strategy_id)
                    except Exception:
                        LOGGER.exception(
                            "Scheduled screener run failed for strategy %s",
                            entry.strategy_id,
                        )
                        continue
                    self._last_run_dates[entry.strategy_id] = trading_date
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Screener scheduler loop failed")
            await asyncio.sleep(60)

    async def _price_update_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = datetime.now(timezone.utc)
                trading_date = self._resolve_trading_date(now, {})
                if self._market_closed(now, trading_date):
                    await self.update_prices(trading_date)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Screener price update loop failed")
            await asyncio.sleep(300)

    def _resolve_trading_date(
        self, moment: datetime, schedule_payload: Mapping[str, Any]
    ) -> date:
        timezone_name = schedule_payload.get("timezone") or self._market_timezone
        local = moment.astimezone(ZoneInfo(str(timezone_name)))
        if local.weekday() >= 5:
            return self._previous_business_day(local.date())
        if local.time() < _MARKET_OPEN_TIME:
            return self._previous_business_day(local.date())
        return local.date()

    def _market_closed(self, moment: datetime, trading_date: date) -> bool:
        local = moment.astimezone(ZoneInfo(self._market_timezone))
        if local.date() < trading_date:
            return False
        if local.date() > trading_date:
            return True
        return local.time() >= _MARKET_CLOSE_TIME

    def _previous_business_day(self, current: date) -> date:
        prior = current - timedelta(days=1)
        while prior.weekday() >= 5:
            prior -= timedelta(days=1)
        return prior

    async def _fetch_daily_prices(
        self, symbol: str, trading_date: date
    ) -> tuple[float | None, float | None] | None:
        if self._market_data_client is None:
            return None
        tzinfo = ZoneInfo(self._market_timezone)
        start_local = datetime.combine(trading_date, time.min).replace(tzinfo=tzinfo)
        end_local = start_local + timedelta(days=1)
        try:
            response = await self._market_data_client.fetch_historical(
                symbol=symbol,
                timeframe="1d",
                start=start_local,
                end=end_local,
            )
        except Exception:
            LOGGER.debug(
                "Failed to fetch historical prices for screener symbol %s",
                symbol,
                exc_info=True,
            )
            return None
        if not response.items:
            return None
        bar = response.items[-1]
        return bar.open, bar.close

    def _build_schedule(self, payload: Mapping[str, Any]) -> StrategySchedule:
        try:
            model = StrategyScheduleModel.model_validate(payload)
        except Exception:
            model = StrategyScheduleModel()
        return StrategySchedule(
            windows=[window.as_tuple() for window in model.windows],
            skip_weekends=model.skip_weekends,
            timezone=model.timezone,
        )

    async def _publish_event(self, event: str, payload: Mapping[str, Any]) -> None:
        if self._pubsub_channel is None or not self._results_channel:
            return
        message = {
            "event": event,
            "created_at": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        try:
            await self._pubsub_channel.publish(self._results_channel, message)
        except Exception:
            LOGGER.debug("Failed to publish screener event", exc_info=True)

    @staticmethod
    def _default_ib_client_factory() -> IBAsyncClient:
        settings = IBGatewaySettings.from_env()
        return IBAsyncClient(settings)
