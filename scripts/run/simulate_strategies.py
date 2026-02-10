import argparse
import asyncio
import bisect
import json
import logging
import math
import os
import sys
import inspect
from uuid import uuid4
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, date, time
from zoneinfo import ZoneInfo
from typing import Any, Dict, Iterable, List, Mapping, Sequence
from pathlib import Path

# Add project root to path
sys.path.insert(0, os.getcwd())

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover - optional dependency
    load_dotenv = None  # type: ignore[assignment]

from src.common.pricing_defaults import resolve_index_future_point_value
from src.database import DatabaseSettings, create_async_engine, create_session_factory

# Setup logging
logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("Simulation")


def json_serial(obj):
    """JSON serializer for objects not serializable by default json code"""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")

from scripts.data.run_backfill import (
    _parse_timeframe_interval,
    parse_timestamp,
    run_backfill,
)
from src.common.market_data.history_chunks import (
    DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    iter_chunk_ranges,
    iter_future_chunk_ranges,
)

MAX_BARS_PER_REQUEST = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST
ONE_MONTH = timedelta(days=30)
ONE_YEAR = timedelta(days=365)

_INDEX_FUTURE_ROOTS: tuple[str, ...] = (
    "ES",
    "MES",
    "NQ",
    "MNQ",
    "YM",
    "MYM",
    "RTY",
    "M2K",
)

def _is_index_future_symbol(symbol: str) -> bool:
    token = (symbol or "").strip().upper()
    if not token:
        return False
    if token.startswith("FUT:"):
        token = token[4:]
    # Naive check: does it start with any known root?
    # Better: regex remove digits and check.
    import re
    root = re.sub(r"\d+.*", "", token)
    return root in _INDEX_FUTURE_ROOTS
from src.common.market_data.aggregation import (
    aggregate_records,
    ensure_utc_datetime,
    floor_timestamp,
    normalize_interval_token,
    resolve_interval_spec,
)
from src.orders.models import OrderSide
from src.common.market_data.api import MarketDataServiceClient
from src.strategy.exit import ExitMode
from src.strategies.mean_reversion_strategy import MeanReversionStrategy
from src.strategies.orb_fvg import OpeningRangeBreakoutStrategy
from src.strategies.orb_dynamic import DynamicORBStrategy
from src.strategies.brr_strategy import BRRStrategy
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy
from src.strategies.buy_the_dip import BuyTheDipStrategy
from src.market_data.storage import HistoricalDataProvider, DataUnavailableError
from src.strategy.repository import StrategyRepository

_DEFAULT_TIMEOUT = 20.0
_DEFAULT_CONNECT_TIMEOUT = 10.0
_DEFAULT_READ_TIMEOUT = 120.0
_DEFAULT_WRITE_TIMEOUT = 30.0
_DEFAULT_POOL_TIMEOUT = 5.0
_DEFAULT_CHUNK_DELAY = 3.0
_DEFAULT_RETRY_ATTEMPTS = 3
_DEFAULT_RETRY_DELAY = 2.0
_BASE_INTERVALS = {"1m", "1h", "1d", "1w", "1mo", "1y"}
SIMULATION_TIMEZONE = ZoneInfo("America/New_York")
CME_SESSION_CLOSE_TIME = time(17, 0)
CME_SESSION_OPEN_TIME = time(18, 0)
PRECLOSE_WINDOW = timedelta(minutes=30)
_HOLIDAY_CACHE: dict[int, set[date]] = {}


def _to_market_time(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(SIMULATION_TIMEZONE)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _easter_date(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l_var = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_var) // 451
    month = (h + l_var - 7 * m + 114) // 31
    day = ((h + l_var - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_date(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _us_market_holidays(year: int) -> set[date]:
    cached = _HOLIDAY_CACHE.get(year)
    if cached is not None:
        return cached
    holidays = {
        _observed_date(date(year, 1, 1)),
        _nth_weekday_of_month(year, 1, 0, 3),
        _nth_weekday_of_month(year, 2, 0, 3),
        _last_weekday_of_month(year, 5, 0),
        _observed_date(date(year, 6, 19)),
        _observed_date(date(year, 7, 4)),
        _nth_weekday_of_month(year, 9, 0, 1),
        _nth_weekday_of_month(year, 11, 3, 4),
        _observed_date(date(year, 12, 25)),
        _easter_date(year) - timedelta(days=2),
    }
    _HOLIDAY_CACHE[year] = holidays
    return holidays


def _is_holiday(day: date) -> bool:
    return day in _us_market_holidays(day.year) or day in _us_market_holidays(day.year + 1)


def _is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and not _is_holiday(day)


def _is_exchange_session_open(moment: datetime) -> bool:
    local = _to_market_time(moment)
    local_day = local.date()
    if _is_holiday(local_day):
        return False
    weekday = local.weekday()
    current_time = local.time()
    if weekday == 5:
        return False
    if weekday == 6:
        return current_time >= CME_SESSION_OPEN_TIME
    if weekday == 4:
        return current_time < CME_SESSION_CLOSE_TIME
    return current_time < CME_SESSION_CLOSE_TIME or current_time >= CME_SESSION_OPEN_TIME


def _is_trading_blocked_at(moment: datetime) -> bool:
    if not _is_exchange_session_open(moment):
        return True
    local = _to_market_time(moment)
    local_date = local.date()
    next_day = local_date + timedelta(days=1)
    if _is_trading_day(next_day):
        return False
    close_dt = datetime.combine(local_date, CME_SESSION_CLOSE_TIME, tzinfo=SIMULATION_TIMEZONE)
    preclose_dt = close_dt - PRECLOSE_WINDOW
    return local >= preclose_dt


def _should_force_close_at(moment: datetime) -> bool:
    local = _to_market_time(moment)
    local_date = local.date()
    if not _is_trading_day(local_date):
        return True
    next_day = local_date + timedelta(days=1)
    if _is_trading_day(next_day):
        return False
    close_dt = datetime.combine(local_date, CME_SESSION_CLOSE_TIME, tzinfo=SIMULATION_TIMEZONE)
    preclose_dt = close_dt - PRECLOSE_WINDOW
    return local >= preclose_dt


def _has_non_trading_gap(start_day: date, next_day: date) -> bool:
    if next_day <= start_day:
        return False
    cursor = start_day + timedelta(days=1)
    while cursor <= next_day:
        if not _is_trading_day(cursor):
            return True
        cursor += timedelta(days=1)
    return False


def _should_force_close_with_next(moment: datetime, next_moment: datetime | None) -> bool:
    if _should_force_close_at(moment):
        return True
    if next_moment is None:
        return False
    local_day = _to_market_time(moment).date()
    next_day = _to_market_time(next_moment).date()
    return _has_non_trading_gap(local_day, next_day)


def _calculate_atr(candles: Sequence[Mapping[str, Any]], period: int = 14) -> Mapping[datetime, float]:
    """
    Calculate ATR for a sequence of candles.
    Returns a map of {candle_start_time: atr_value}.
    """
    if not candles:
        return {}
    
    # Sort just in case
    sorted_candles = sorted(candles, key=lambda c: c["start"])
    
    atrs = {}
    tr_values = []
    prev_close = None
    
    # First pass: Calculate TR
    for c in sorted_candles:
        high = float(c.get("high", 0.0))
        low = float(c.get("low", 0.0))
        close = float(c.get("close", 0.0))
        
        if prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            
        tr_values.append(tr)
        prev_close = close

    # Second pass: Calculate ATR (Wilder's Smoothing)
    # First ATR is simple average of first 'period' TRs
    if len(tr_values) < period:
        return {}
        
    current_atr = sum(tr_values[:period]) / period
    # The ATR corresponds to the candle at index 'period - 1'
    start_time = ensure_utc_datetime(sorted_candles[period-1].get("start"))
    if start_time:
        atrs[start_time] = current_atr
    
    for i in range(period, len(tr_values)):
        current_tr = tr_values[i]
        current_atr = (current_atr * (period - 1) + current_tr) / period
        start_time = ensure_utc_datetime(sorted_candles[i].get("start"))
        if start_time:
            atrs[start_time] = current_atr
        
    return atrs



def _parse_intervals(raw: str) -> List[str]:
    tokens = [token.strip() for token in (raw or "").split(",") if token.strip()]
    if not tokens:
        raise ValueError("At least one interval must be provided.")

    normalized: list[str] = []
    for token in tokens:
        normalized_token = normalize_interval_token(token)
        if not normalized_token:
            raise ValueError(f"Unsupported interval: {token!r}")
        normalized.append(normalized_token)
    return normalized


def _timeframe_for_interval(interval: str) -> str:
    normalized = normalize_interval_token(interval)
    if not normalized:
        raise ValueError(f"Unsupported interval: {interval!r}")
    return f"bar_{normalized}"


def _build_backfill_args(args: argparse.Namespace, timeframe: str) -> argparse.Namespace:
    max_span_days = ONE_MONTH.days
    if _is_index_future_symbol(args.symbol):
        interval = _parse_timeframe_interval(timeframe)
        if interval > timedelta(minutes=1):
            max_span_days = ONE_YEAR.days  # Larger spans ok for higher intervals

    return argparse.Namespace(
        service_url=args.market_data_url,
        symbol=args.symbol,
        timeframe=timeframe,
        output_dir=args.data_root,
        timeout=_DEFAULT_TIMEOUT,
        connect_timeout=_DEFAULT_CONNECT_TIMEOUT,
        read_timeout=_DEFAULT_READ_TIMEOUT,
        write_timeout=_DEFAULT_WRITE_TIMEOUT,
        pool_timeout=_DEFAULT_POOL_TIMEOUT,
        chunk_delay=_DEFAULT_CHUNK_DELAY,
        max_bars_per_request=MAX_BARS_PER_REQUEST,
        max_span_days=max_span_days,
        retry_attempts=_DEFAULT_RETRY_ATTEMPTS,
        retry_delay=_DEFAULT_RETRY_DELAY,
        skip_catalog_refresh=False,
        direct_ib=False,
        ib_verbose=False,
        skip_if_cached=False,
    )


def _describe_backfill_command(
    args: argparse.Namespace,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> str:
    return (
        "python scripts/data/run_backfill.py"
        f" --service-url {args.market_data_url}"
        f" --symbol {args.symbol}"
        f" --timeframe {timeframe}"
        f" --start {start.isoformat()}"
        f" --end {end.isoformat()}"
        f" --output-dir {args.data_root}"
    )


def _compute_missing_ranges(
    start: datetime,
    end: datetime,
    coverage_start: datetime | None,
    coverage_end: datetime | None,
) -> List[tuple[datetime, datetime]]:
    if coverage_start is None or coverage_end is None:
        return [(start, end)]
    if coverage_start >= end or coverage_end <= start:
        return [(start, end)]

    missing: list[tuple[datetime, datetime]] = []
    if coverage_start > start:
        missing.append((start, coverage_start))
    if coverage_end < end:
        missing.append((coverage_end, end))
    return missing


def _log_missing_ranges(
    symbol: str,
    timeframe: str,
    missing_ranges: Sequence[tuple[datetime, datetime]],
) -> None:
    interval = _parse_timeframe_interval(timeframe)
    logger.warning("Missing %s data for %s.", timeframe, symbol)
    
    is_index_fut = _is_index_future_symbol(symbol)
    
    for missing_start, missing_end in missing_ranges:
        logger.warning(
            "Missing range: %s -> %s", missing_start.isoformat(), missing_end.isoformat()
        )
        if is_index_fut:
             chunk_ranges = list(
                iter_future_chunk_ranges(
                    missing_start,
                    missing_end,
                    interval,
                    max_bars=MAX_BARS_PER_REQUEST,
                    max_span=ONE_YEAR,
                )
            )
        else:
            chunk_ranges = list(
                iter_chunk_ranges(
                    missing_start,
                    missing_end,
                    interval,
                    max_bars=MAX_BARS_PER_REQUEST,
                    max_span=ONE_MONTH,
                )
            )
        if chunk_ranges:
            logger.info("Backfill chunks for %s (%d):", timeframe, len(chunk_ranges))
            for chunk_start, chunk_end in chunk_ranges:
                logger.debug("  %s -> %s", chunk_start.isoformat(), chunk_end.isoformat())


async def _ensure_market_data(
    args: argparse.Namespace,
    intervals: Sequence[str],
    start: datetime,
    end: datetime,
) -> None:
    # Resolve source intervals (map 5m -> 1m etc.)
    source_intervals = set()
    for token in intervals:
        normalized = normalize_interval_token(token) or token
        if normalized in _BASE_INTERVALS:
            source_intervals.add(normalized)
        else:
            source_intervals.add("1m")

    # First, check local storage to avoid unnecessary service calls/backfills
    # if the user has already downloaded the data.
    try:
        provider = HistoricalDataProvider(base_path=args.data_root)
        all_present = True
        for interval_token in source_intervals:
            timeframe = _timeframe_for_interval(interval_token)
            try:
                # Attempt to fetch data from local storage
                # We fetch the full range to ensure coverage. 
                # For very large datasets, this might be slow, but it guarantees correctness.
                bars = await provider.fetch_bars(
                    symbol=args.symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
                if not bars:
                    logger.info(f"Local storage has no bars for {timeframe} in requested range.")
                    all_present = False
                    break
                
                # Check coverage
                # Allow 24h buffer at start/end to account for weekends/holidays
                buffer = timedelta(hours=24)
                first_bar_time = bars[0]['timestamp']
                last_bar_time = bars[-1]['timestamp']
                
                # Ensure timezone awareness for comparison
                if first_bar_time.tzinfo is None:
                    first_bar_time = first_bar_time.replace(tzinfo=timezone.utc)
                if last_bar_time.tzinfo is None:
                    last_bar_time = last_bar_time.replace(tzinfo=timezone.utc)
                
                if first_bar_time > start + buffer:
                    logger.info(f"Local data for {timeframe} starts too late: {first_bar_time} > {start}")
                    all_present = False
                    break
                
                if last_bar_time < end - buffer:
                    logger.info(f"Local data for {timeframe} ends too early: {last_bar_time} < {end}")
                    all_present = False
                    break

                logger.info(f"Found {len(bars)} bars in local storage for {timeframe} (covering {first_bar_time} to {last_bar_time}).")
            except (DataUnavailableError, Exception) as e:
                logger.info(f"Local data missing or incomplete for {timeframe}: {e}")
                all_present = False
                break
        
        if all_present:
            logger.info("All required market data found in local storage. Skipping service checks.")
            return

    except Exception as e:
        logger.warning(f"Failed to check local storage: {e}. Falling back to service.")

    client = MarketDataServiceClient(args.market_data_url)
    try:
        for interval_token in source_intervals:
            timeframe = _timeframe_for_interval(interval_token)
            availability = await client.fetch_availability(
                symbol=args.symbol,
                timeframe=timeframe,
                refresh=True,
            )
            coverage_start = availability.start
            coverage_end = availability.end
            if availability.status != "ready" or coverage_start is None or coverage_end is None:
                logger.info(
                    "Availability for %s (%s) not ready; validating with historical query.",
                    timeframe,
                    args.symbol,
                )
                historical = await client.fetch_historical(
                    symbol=args.symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
                if historical.count > 0:
                    coverage_start = historical.start or coverage_start
                    coverage_end = historical.end or coverage_end

            missing_ranges = _compute_missing_ranges(start, end, coverage_start, coverage_end)
            if not missing_ranges:
                logger.info("Market data ready for %s (%s).", timeframe, args.symbol)
                continue

            _log_missing_ranges(args.symbol, timeframe, missing_ranges)
            backfill_hint = _describe_backfill_command(args, timeframe, start, end)
            
            if args.auto_backfill:
                logger.info("Auto-backfill enabled; scheduling backfill for %s.", timeframe)
                backfill_args = _build_backfill_args(args, timeframe)
                interval_delta = _parse_timeframe_interval(timeframe)
                for missing_start, missing_end in missing_ranges:
                    try:
                        await run_backfill(backfill_args, missing_start, missing_end, interval_delta)
                    except Exception as exc:
                        logger.error("Auto-backfill failed for %s: %s", timeframe, exc)
                        logger.error(
                            "Simulation will stop. Fix the backfill source/range and rerun this script."
                        )
                        sys.exit(1)
                
                # Re-verify local storage after backfill
                logger.info("Backfill completed. Verifying data...")
                provider = HistoricalDataProvider(base_path=args.data_root)
                bars = await provider.fetch_bars(
                    symbol=args.symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
                if not bars:
                    logger.error(f"Backfill finished but no data found for {timeframe}. The service might be returning empty results or the range is invalid.")
                    logger.error("Please check the logs above for 'Backfill job ... returned 0 records'.")
                    logger.error("Terminate this run and rerun the simulation after backfill succeeds.")
                    sys.exit(1)
                
                # Check coverage again
                first_bar_time = bars[0]['timestamp']
                last_bar_time = bars[-1]['timestamp']
                if first_bar_time.tzinfo is None:
                    first_bar_time = first_bar_time.replace(tzinfo=timezone.utc)
                if last_bar_time.tzinfo is None:
                    last_bar_time = last_bar_time.replace(tzinfo=timezone.utc)
                
                # Allow some buffer for start time (e.g. holidays)
                buffer = timedelta(hours=48)
                if first_bar_time > start + buffer:
                     logger.error(f"Data still incomplete after backfill: starts at {first_bar_time}, needed {start}")
                     logger.error("This suggests the backfill only retrieved partial data.")
                     logger.error("Terminate this run and rerun the simulation after backfill succeeds.")
                     sys.exit(1)
                
                logger.info("Data verification successful.")
            else:
                logger.warning("Run backfill to fill gaps: %s", backfill_hint)
    finally:
        await client.aclose()


def _interval_duration(interval: str) -> timedelta:
    spec = resolve_interval_spec(interval)
    return spec.duration


def _convert_market_bar_to_candle(
    bar: Mapping[str, Any],
    *,
    interval: str,
    symbol: str | None = None,
) -> Dict[str, Any]:
    timestamp = bar.get("timestamp") or bar.get("start") or bar.get("end")
    moment = ensure_utc_datetime(timestamp)
    if moment is None:
        raise ValueError("Market data bar missing timestamp")
    duration = _interval_duration(interval)
    start_time = floor_timestamp(moment, duration)
    end_time = start_time + duration
    candle = {
        "start": start_time,
        "end": end_time,
        "open": float(bar.get("open") or 0.0),
        "high": float(bar.get("high") or bar.get("open") or 0.0),
        "low": float(bar.get("low") or bar.get("open") or 0.0),
        "close": float(bar.get("close") or bar.get("open") or 0.0),
        "volume": float(bar.get("volume") or 0.0),
        "interval": interval,
        "is_closed": True,
    }
    if symbol:
        candle["symbol"] = symbol
    return candle


def _normalize_market_bars(
    bars: Iterable[Mapping[str, Any]],
    *,
    interval: str,
    symbol: str | None = None,
) -> List[Dict[str, Any]]:
    candles = [
        _convert_market_bar_to_candle(bar, interval=interval, symbol=symbol) for bar in bars
    ]
    candles.sort(key=lambda item: item["start"])
    return candles


def _aggregate_market_bars(
    bars: Iterable[Mapping[str, Any]],
    *,
    interval: str,
    symbol: str | None = None,
) -> List[Dict[str, Any]]:
    duration = _interval_duration(interval)
    records = [dict(bar) for bar in bars]
    aggregated = aggregate_records(
        records,
        symbol=symbol,
        interval=duration,
        timestamp_getter=lambda record: record.get("timestamp"),
    )
    for bucket in aggregated:
        bucket["interval"] = interval
    return aggregated


@dataclass(slots=True)
class ReplayPositionState:
    size: float = 0.0
    entry_price: float | None = None
    entry_time: datetime | None = None
    stop_loss: float | None = None
    take_profit: float | None = None


@dataclass(slots=True)
class Trade:
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    side: str
    quantity: float
    pnl: float
    exit_reason: str
    stop_loss: float | None = None
    take_profit: float | None = None
    mae: float | None = None
    mfe: float | None = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "entry_time": self.entry_time.isoformat(),
            "exit_time": self.exit_time.isoformat(),
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "side": self.side,
            "quantity": self.quantity,
            "pnl": self.pnl,
            "exit_reason": self.exit_reason,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "mae": self.mae,
            "mfe": self.mfe,
        }


class CandleReplayEngine:
    def __init__(
        self,
        strategy: Any,
        candles_by_interval: Mapping[str, Sequence[Mapping[str, Any]]],
        *,
        rr_ratio: float | None = None,
        risk_amount: float | None = None,
        exit_type: str = "fixed",
        atr_period: int = 14,
        atr_mult: float = 2.0,
        forbid_pyramiding: bool = False,
        max_position: float | None = None,
        single_trade_max_loss: float | None = None,
        daily_max_loss: float | None = None,
        weekend_force_close: bool = True,
    ) -> None:
        self.strategy = strategy
        self.candles_by_interval = {
            interval: list(candles) for interval, candles in candles_by_interval.items()
        }
        self.rr_ratio = rr_ratio
        self.risk_amount = risk_amount
        self.exit_type = exit_type
        self.atr_period = atr_period
        self.atr_mult = atr_mult
        self.forbid_pyramiding = bool(forbid_pyramiding)
        self.max_position = float(max_position) if max_position is not None else None
        self.single_trade_max_loss = float(single_trade_max_loss) if single_trade_max_loss is not None else None
        self.daily_max_loss = float(daily_max_loss) if daily_max_loss is not None else None
        self.weekend_force_close = bool(weekend_force_close)
        
        self.daily_pnl = 0.0
        self.current_day_key: str | None = None
        
        self.exit_check_interval = self._resolve_exit_interval()

        self.atrs: Mapping[datetime, float] = {}
        self.sorted_atr_keys: List[datetime] = []
        
        if self.exit_type in ("atr", "trail_atr"):
            atr_candles = self.candles_by_interval.get(self.exit_check_interval)
            if atr_candles:
                self.atrs = _calculate_atr(atr_candles, period=self.atr_period)
                self.sorted_atr_keys = sorted(self.atrs.keys())
            else:
                logging.warning(f"ATR interval {self.exit_check_interval} not found in candles. ATR exits will fail.")

        self.position_state = ReplayPositionState()
        
        # Inject position provider for strategies that check it (like orb_fvg)
        # We use a lambda that captures self so it always gets the current position state
        # Strategies might check self.position_provider(symbol)
        if not hasattr(self.strategy, "position_provider") or self.strategy.position_provider is None:
             self.strategy.position_provider = lambda symbol: self.position_state.size

        self.orders: list[Mapping[str, Any]] = []
        self.exit_events: list[Dict[str, Any]] = []
        self.trades: list[Trade] = []
        self.symbol = getattr(strategy, "symbol", None)
        self.point_value = resolve_index_future_point_value(self.symbol) or 1.0
        self.strategy.set_dependencies(position_provider=self._current_position)

    def _current_position(self, _: str) -> float:
        return float(self.position_state.size)

    def _is_trading_blocked(self, moment: datetime | None) -> bool:
        if not self.weekend_force_close or moment is None:
            return False
        return _is_trading_blocked_at(moment)

    def _should_force_close(
        self,
        moment: datetime | None,
        next_moment: datetime | None = None,
    ) -> bool:
        if not self.weekend_force_close or moment is None:
            return False
        return _should_force_close_with_next(moment, next_moment)

    def _resolve_exit_interval(self) -> str:
        candidates: list[tuple[int, str]] = []
        for interval in self.candles_by_interval.keys():
            try:
                spec = resolve_interval_spec(interval)
            except Exception:
                continue
            candidates.append((spec.seconds, interval))
        if not candidates:
            return "1m"
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    def _resolve_execution_price(
        self,
        candle: Mapping[str, Any],
        metadata: Mapping[str, Any] | None,
        *,
        allow_hint: bool,
    ) -> float:
        base_price = float(candle.get("close") or candle.get("open") or 0.0)
        if not allow_hint or not isinstance(metadata, Mapping):
            return base_price
        hint_value = metadata.get("entry_price_hint")
        if hint_value is None:
            return base_price
        try:
            hinted = float(hint_value)
        except (TypeError, ValueError):
            return base_price
        low = float(candle.get("low") or base_price)
        high = float(candle.get("high") or base_price)
        if low > high:
            low, high = high, low
        return max(low, min(high, hinted))

    def _build_timeline(self) -> List[Mapping[str, Any]]:
        timeline: list[tuple[datetime, int, Mapping[str, Any]]] = []
        for interval, candles in self.candles_by_interval.items():
            spec = resolve_interval_spec(interval)
            for candle in candles:
                start_time = ensure_utc_datetime(candle.get("start"))
                if start_time is None:
                    continue
                normalized = dict(candle)
                normalized["is_closed"] = True
                normalized["start"] = start_time
                normalized["end"] = ensure_utc_datetime(normalized.get("end")) or (
                    start_time + spec.duration
                )
                normalized["interval"] = interval
                timeline.append((start_time, spec.seconds, normalized))
        timeline.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in timeline]

    def _is_explicit_exit(self, order: Mapping[str, Any]) -> bool:
        metadata = order.get("metadata")
        reason = str(order.get("reason") or "").lower()
        if isinstance(metadata, Mapping) and metadata.get("close_position"):
            return True
        return "exit" in reason

    def _get_latest_atr(self, timestamp: datetime) -> float | None:
        if not self.sorted_atr_keys:
            return None
        idx = bisect.bisect_left(self.sorted_atr_keys, timestamp)
        if idx == 0:
            return None
        return self.atrs[self.sorted_atr_keys[idx - 1]]

    def _evaluate_exit_targets(
        self,
        *,
        position: float,
        entry_price: float,
        candle: Mapping[str, Any],
    ) -> Any:
        if self.exit_type in ("atr", "trail_atr"):
            atr = self._get_latest_atr(candle.get("start"))
            if atr is not None:
                dist = atr * self.atr_mult
                
                # Default RR to 2.0 if not specified to avoid infinite hold (0 win rate)
                rr = self.rr_ratio if self.rr_ratio is not None else 2.0
                
                if position > 0:
                    stop_loss = entry_price - dist
                    take_profit = entry_price + (dist * rr)
                else:
                    stop_loss = entry_price + dist
                    take_profit = entry_price - (dist * rr)
                
                @dataclass
                class SimpleExit:
                    stop_loss: float
                    take_profit: float | None
                return SimpleExit(stop_loss, take_profit)

        # If no CLI overrides are provided, respect the strategy's own exit configuration
        if self.rr_ratio is None and self.risk_amount is None:
            return self.strategy.evaluate_exit_signal(
                position=position,
                entry_price=entry_price,
                account_equity=getattr(self.strategy, "account_equity", None),
                bar=candle,
                is_dom=getattr(self.strategy, "_is_dom_strategy", False),
            )

        # Direct Fixed RR Calculation if overrides are present
        # This bypasses potential strategy implementation issues
        if self.risk_amount is not None:
            try:
                dist = abs(float(self.risk_amount))
            except (TypeError, ValueError):
                dist = 0.0
            if dist > 1e-9:
                rr = float(self.rr_ratio) if self.rr_ratio is not None else 1.0

                if position > 0:
                    stop_loss = entry_price - dist
                    take_profit = entry_price + (dist * rr)
                else:
                    stop_loss = entry_price + dist
                    take_profit = entry_price - (dist * rr)

                @dataclass
                class SimpleExit:
                    stop_loss: float
                    take_profit: float | None
                return SimpleExit(stop_loss, take_profit)

        original_config = self.strategy.exit_config
        override_config = replace(original_config)
        override_config.mode = ExitMode.FIXED_RR
        if self.rr_ratio is not None:
            override_config.rr_ratio = float(self.rr_ratio)
        if self.risk_amount is not None:
            override_config.risk_amount = float(self.risk_amount)
        self.strategy.exit_config = override_config
        try:
            return self.strategy.evaluate_exit_signal(
                position=position,
                entry_price=entry_price,
                account_equity=getattr(self.strategy, "account_equity", None),
                bar=candle,
                is_dom=getattr(self.strategy, "_is_dom_strategy", False),
            )
        finally:
            self.strategy.exit_config = original_config

    def _apply_order(self, order: Mapping[str, Any], candle: Mapping[str, Any]) -> None:
        self.orders.append(order)
        side = str(order.get("side") or "").strip().upper()
        quantity = float(order.get("quantity") or 0.0)
        metadata = order.get("metadata")
        is_explicit_exit = self._is_explicit_exit(order)

        if quantity <= 0 or side not in {OrderSide.BUY.value, OrderSide.SELL.value}:
            return

        direction = 1.0 if side == OrderSide.BUY.value else -1.0
        order_signed_qty = quantity * direction
        current_size = self.position_state.size
        is_reduce = abs(current_size) > 1e-9 and (
            (current_size > 0 and order_signed_qty < 0)
            or (current_size < 0 and order_signed_qty > 0)
        )
        allow_hint = not (is_explicit_exit or is_reduce)
        execution_price = self._resolve_execution_price(
            candle,
            metadata if isinstance(metadata, Mapping) else None,
            allow_hint=allow_hint,
        )

        if is_explicit_exit:
            if abs(self.position_state.size) > 1e-9:
                self._record_exit(
                    candle=candle,
                    exit_price=execution_price,
                    reason=str(order.get("reason") or "explicit_exit"),
                )
                self._reset_position()
            return

        # Check Daily Loss Limit before opening/increasing
        # We allow closing orders (reducing risk), but deny opening new risk
        is_increasing = (current_size >= 0 and order_signed_qty > 0) or (current_size <= 0 and order_signed_qty < 0)
        if is_increasing and self._is_trading_blocked(
            ensure_utc_datetime(candle.get("start") or candle.get("end"))
        ):
            return
        if is_increasing and self.daily_max_loss is not None and self.daily_pnl < -abs(self.daily_max_loss):
             return

        if self.forbid_pyramiding and abs(current_size) > 1e-9:
            if (current_size > 0 and order_signed_qty > 0) or (
                current_size < 0 and order_signed_qty < 0
            ):
                return
        if self.max_position is not None:
            projected = current_size + order_signed_qty
            if abs(projected) > self.max_position + 1e-9 and abs(projected) > abs(current_size) + 1e-9:
                return
        
        # Case 1: No current position, or adding to same side
        if abs(current_size) < 1e-9 or (current_size > 0 and order_signed_qty > 0) or (current_size < 0 and order_signed_qty < 0):
            # Weighted average entry price if adding? 
            # For simplicity in this simulator, if adding, we might keep original entry or average.
            # Let's average it for correctness.
            new_size = current_size + order_signed_qty
            total_cost = (abs(current_size) * (self.position_state.entry_price or execution_price)) + (abs(order_signed_qty) * execution_price)
            avg_price = total_cost / abs(new_size)
            
            self.position_state.size = new_size
            self.position_state.entry_price = avg_price
            if self.position_state.entry_time is None:
                self.position_state.entry_time = ensure_utc_datetime(candle.get("start") or candle.get("end"))

        # Case 2: Reducing position or Closing (Partial or Full)
        elif (current_size > 0 > order_signed_qty) or (current_size < 0 < order_signed_qty):
            # Determine if it's a flip or just a reduce
            remaining = current_size + order_signed_qty
            
            # Check for flip: signs changed
            is_flip = (remaining > 0 and current_size < 0) or (remaining < 0 and current_size > 0)
            
            # 2a. Close the portion that overlaps
            close_qty = min(abs(current_size), abs(order_signed_qty))
            # We record a "Trade" for the closed portion
            # Temporarily adjust state to represent the closed portion for _record_exit logic
            # But _record_exit assumes full close of self.position_state. 
            # We need a partial exit recorder or hack it.
            # Let's use _record_trade directly.
            
            pnl = (
                (execution_price - (self.position_state.entry_price or execution_price)) * close_qty
                if current_size > 0
                else ((self.position_state.entry_price or execution_price) - execution_price) * close_qty
            ) * self.point_value
            
            entry_time = self.position_state.entry_time
            exit_time = ensure_utc_datetime(candle.get("end") or candle.get("start")) or entry_time
            
            self.trades.append(
                Trade(
                    entry_time=entry_time,
                    exit_time=exit_time,
                    entry_price=self.position_state.entry_price or execution_price,
                    exit_price=execution_price,
                    side="LONG" if current_size > 0 else "SHORT",
                    quantity=close_qty,
                    pnl=pnl,
                    exit_reason=str(order.get("reason") or "trade_match"),
                    stop_loss=self.position_state.stop_loss,
                    take_profit=self.position_state.take_profit,
                )
            )
            
            # Update State
            if is_flip:
                # We closed the full current_size, now open the remainder
                new_size = remaining # This is the flip amount
                self.position_state.size = new_size
                self.position_state.entry_price = execution_price
                self.position_state.entry_time = exit_time
                # Reset SL/TP as it's a new position
                self.position_state.stop_loss = None
                self.position_state.take_profit = None
            else:
                # Just reduced
                self.position_state.size = remaining
                if abs(remaining) < 1e-9:
                    self._reset_position()

        # Check for explicit SL/TP in order metadata (applied to resulting position)
        meta_sl = metadata.get("stop_loss") if isinstance(metadata, Mapping) else None
        meta_tp = metadata.get("take_profit") if isinstance(metadata, Mapping) else None
        
        logging.getLogger("Simulation").debug(f"Applying order: meta_sl={meta_sl}, meta_tp={meta_tp}")

        # Determine if we should override strategy's explicit exit with CLI-configured exit
        should_override = False
        if self.exit_type in ("atr", "trail_atr"):
            should_override = True
        elif self.exit_type in ("fixed", "fixed_rr") and (self.risk_amount is not None or self.rr_ratio is not None):
            should_override = True

        explicit_exit_set = False
        if (meta_sl is not None or meta_tp is not None) and not should_override:
            if meta_sl is not None:
                self.position_state.stop_loss = float(meta_sl)
            if meta_tp is not None:
                self.position_state.take_profit = float(meta_tp)
            explicit_exit_set = True

        # Evaluate exit targets if not set explicitly OR if we are overriding
        if not explicit_exit_set and abs(self.position_state.size) > 1e-9:
            # Only evaluate if we have a position
            exit_targets = self._evaluate_exit_targets(
                position=self.position_state.size,
                entry_price=self.position_state.entry_price, # Use avg price
                candle=candle,
            )
            if exit_targets is not None:
                self.position_state.stop_loss = exit_targets.stop_loss
                self.position_state.take_profit = exit_targets.take_profit
        
        logging.getLogger("Simulation").debug(f"Position state after apply: SL={self.position_state.stop_loss}, TP={self.position_state.take_profit}")
        if hasattr(self.strategy, "_position"):
            setattr(self.strategy, "_position", self.position_state.size)
        if hasattr(self.strategy, "_entry_price"):
            setattr(self.strategy, "_entry_price", self.position_state.entry_price)

    def _reset_position(self) -> None:
        self.position_state = ReplayPositionState()

    def _record_exit(self, *, candle: Mapping[str, Any], exit_price: float, reason: str) -> None:
        self._record_trade(candle=candle, exit_price=exit_price, reason=reason)

        # Synchronize position with strategy (clear position)
        if hasattr(self.strategy, "_position"):
            setattr(self.strategy, "_position", 0)
        if hasattr(self.strategy, "_entry_price"):
            setattr(self.strategy, "_entry_price", None)

        self.exit_events.append(
            {
                "start": candle.get("start"),
                "end": candle.get("end"),
                "interval": candle.get("interval"),
                "position": self.position_state.size,
                "exit_price": exit_price,
                "reason": reason,
            }
        )

    def _record_trade(self, *, candle: Mapping[str, Any], exit_price: float, reason: str) -> None:
        entry_price = self.position_state.entry_price
        entry_time = self.position_state.entry_time
        if entry_price is None or entry_time is None:
            return
        exit_time = ensure_utc_datetime(candle.get("end") or candle.get("start")) or entry_time
        quantity = abs(self.position_state.size)
        if quantity <= 0:
            return
        side = "LONG" if self.position_state.size > 0 else "SHORT"
        pnl = (
            (exit_price - entry_price) * quantity
            if self.position_state.size > 0
            else (entry_price - exit_price) * quantity
        ) * self.point_value
        
        # Log PnL calculation details for debugging
        if abs(pnl) > 5000: # Threshold for large PnL investigation
             logging.getLogger("Simulation").warning(
                 f"Large PnL detected: {pnl:.2f}. "
                 f"Entry={entry_price}, Exit={exit_price}, Qty={quantity}, "
                 f"PointValue={self.point_value}, Symbol={self.symbol}"
             )
        
        self.daily_pnl += pnl

        self.trades.append(
            Trade(
                entry_time=entry_time,
                exit_time=exit_time,
                entry_price=entry_price,
                exit_price=exit_price,
                side=side,
                quantity=quantity,
                pnl=pnl,
                exit_reason=reason,
                stop_loss=self.position_state.stop_loss,
                take_profit=self.position_state.take_profit,
            )
        )

    def _check_offday_exit(
        self,
        candle: Mapping[str, Any],
        next_candle: Mapping[str, Any] | None = None,
    ) -> bool:
        if abs(self.position_state.size) <= 1e-9:
            return False
        if candle.get("interval") != self.exit_check_interval:
            return False

        candle_end = ensure_utc_datetime(candle.get("end"))
        next_end = ensure_utc_datetime(
            (next_candle or {}).get("end") if next_candle is not None else None
        )
        if self._should_force_close(candle_end, next_end):
            current_price = float(candle.get("close") or 0.0)
            self._record_exit(candle=candle, exit_price=current_price, reason="offday_force_close")
            self._reset_position()
            return True
        return False

    def _check_exit(
        self,
        candle: Mapping[str, Any],
        next_exit_candle: Mapping[str, Any] | None = None,
    ) -> None:
        if abs(self.position_state.size) <= 1e-9:
            return
        
        # Avoid checking exit on the same candle we entered
        candle_end = ensure_utc_datetime(candle.get("end"))
        if self.position_state.entry_time and candle_end and self.position_state.entry_time >= candle_end:
            # logging.getLogger("Simulation").debug(f"Skipping exit check: entry_time={self.position_state.entry_time} >= candle_end={candle_end}")
            return

        # --- Risk Checks ---
        current_price = float(candle.get("close") or 0.0)
        
        # 1. Single Trade Max Loss (Hard Cap)
        if self.single_trade_max_loss is not None and self.position_state.entry_price:
            qty = self.position_state.size
            pnl = (
                (current_price - self.position_state.entry_price) * qty
                if qty > 0
                else (self.position_state.entry_price - current_price) * abs(qty)
            ) * self.point_value
            
            if pnl < -abs(self.single_trade_max_loss):
                self._record_exit(candle=candle, exit_price=current_price, reason="risk_hard_cap")
                self._reset_position()
                return
        # -------------------

        # 1. Check for exit using EXISTING stop_loss/take_profit
        stop_loss = self.position_state.stop_loss
        take_profit = self.position_state.take_profit
        
        high = float(candle.get("high") or 0.0)
        low = float(candle.get("low") or 0.0)
        open_price = float(candle.get("open") or 0.0)
        
        # Robustness: Ensure High >= Low, Open within range
        # If bad data (e.g. Open > High), we rely on High/Low as limits
        if high < low:
            high, low = low, high # Swap if inverted
        
        exit_triggered = False
        
        if self.position_state.size > 0:
            stop_hit = stop_loss is not None and low <= stop_loss
            take_hit = take_profit is not None and high >= take_profit
            if stop_hit:
                # Long SL: Fill at min(SL, Open) to account for gaps down
                raw_fill = min(stop_loss, open_price)
                # Clamp to bar limits to handle bad data (e.g. Open < Low)
                fill_price = max(low, min(high, raw_fill))
                self._record_exit(candle=candle, exit_price=float(fill_price), reason="stop_loss")
                self._reset_position()
                exit_triggered = True
            elif take_hit:
                # Long TP: Fill at max(TP, Open) to account for gaps up
                raw_fill = max(take_profit, open_price)
                # Clamp to bar limits to handle bad data (e.g. Open > High)
                fill_price = max(low, min(high, raw_fill))
                self._record_exit(candle=candle, exit_price=float(fill_price), reason="take_profit")
                self._reset_position()
                exit_triggered = True
        else:
            stop_hit = stop_loss is not None and high >= stop_loss
            take_hit = take_profit is not None and low <= take_profit
            if stop_hit:
                # Short SL: Fill at max(SL, Open) to account for gaps up
                raw_fill = max(stop_loss, open_price)
                # Clamp to bar limits to handle bad data (e.g. Open > High)
                fill_price = max(low, min(high, raw_fill))
                self._record_exit(candle=candle, exit_price=float(fill_price), reason="stop_loss")
                self._reset_position()
                exit_triggered = True
            elif take_hit:
                # Short TP: Fill at min(TP, Open) to account for gaps down
                raw_fill = min(take_profit, open_price)
                # Clamp to bar limits to handle bad data (e.g. Open < Low)
                fill_price = max(low, min(high, raw_fill))
                self._record_exit(candle=candle, exit_price=float(fill_price), reason="take_profit")
                self._reset_position()
                exit_triggered = True
                
        if exit_triggered:
            return

        # 2. Update Trailing Stop for NEXT candle
        # We only update if we haven't exited yet.
        if self.exit_type == "trail_atr":
             atr = self._get_latest_atr(candle.get("start"))
             if atr is not None:
                 dist = atr * self.atr_mult
                 current_price = float(candle.get("close") or 0.0)
                 
                 if self.position_state.size > 0:
                     new_sl = current_price - dist
                     if self.position_state.stop_loss is None or new_sl > self.position_state.stop_loss:
                         self.position_state.stop_loss = new_sl
                 else:
                     new_sl = current_price + dist
                     if self.position_state.stop_loss is None or new_sl < self.position_state.stop_loss:
                         self.position_state.stop_loss = new_sl

    async def replay(self, simulation_start: datetime | None = None) -> Dict[str, Any]:
        timeline = self._build_timeline()
        exit_candles = [
            candle for candle in timeline if candle.get("interval") == self.exit_check_interval
        ]
        exit_candle_index = {id(candle): index for index, candle in enumerate(exit_candles)}

        # Patch strategy time providers to use simulation time
        current_sim_timestamp: float = 0.0

        def mock_monotonic() -> float:
            return current_sim_timestamp

        def mock_wall_clock() -> float:
            return current_sim_timestamp

        # Patch the methods on the strategy instance
        self.strategy._monotonic_now = mock_monotonic
        self.strategy._wall_clock_now = mock_wall_clock
        
        # Disable replay mode flag to allow order generation during simulation
        self.strategy._history_replay_in_progress = False

        # Reset strategy time guards to avoid "future" timestamps from initialization/warmup blocking simulation
        self.strategy._cooldown_until = 0.0
        self.strategy._last_signal_monotonic = 0.0
        self.strategy._last_signal_wall = None
        if hasattr(self.strategy, "_frequency_limit_reset"):
            self.strategy._frequency_limit_reset = 0.0

        warmup_logged = False

        for index, candle in enumerate(timeline):
            # Update simulation time based on candle start
            start_dt = candle.get("start")
            if start_dt:
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
                current_sim_timestamp = start_dt.timestamp()
                # Reset daily PnL on new day
                day_key = start_dt.astimezone(SIMULATION_TIMEZONE).strftime("%Y-%m-%d")
                if self.current_day_key != day_key:
                    self.current_day_key = day_key
                    self.daily_pnl = 0.0

            # Check if we are in warmup period
            is_warmup = False
            if simulation_start and start_dt:
                # Ensure timezone awareness compatibility
                sim_start_tz = simulation_start.replace(tzinfo=timezone.utc) if simulation_start.tzinfo is None else simulation_start
                start_dt_tz = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt
                if start_dt_tz < sim_start_tz:
                    is_warmup = True
                    if not warmup_logged:
                        logging.info(f"Processing warmup data starting from {start_dt_tz}...")
                        warmup_logged = True

            if hasattr(self.strategy, "_handle_runner_bar_payload"):
                # Wrap in "bar" key to mimic event payload
                res = self.strategy._handle_runner_bar_payload({"bar": candle})
                if asyncio.iscoroutine(res):
                    await res
            elif hasattr(self.strategy, "_ingest_bar_payload"):
                self.strategy._ingest_bar_payload(candle)
                res = self.strategy.on_candle(candle)
                if asyncio.iscoroutine(res):
                    await res
            else:
                res = self.strategy.on_candle(candle)
                if asyncio.iscoroutine(res):
                    await res
            
            if is_warmup:
                continue

            if candle.get("interval") == self.exit_check_interval:
                exit_index = exit_candle_index.get(id(candle), -1)
                next_exit_candle = (
                    exit_candles[exit_index + 1]
                    if exit_index >= 0 and exit_index + 1 < len(exit_candles)
                    else None
                )
                if self._should_force_close(
                    ensure_utc_datetime(candle.get("end")),
                    ensure_utc_datetime(
                        (next_exit_candle or {}).get("end") if next_exit_candle is not None else None
                    ),
                ):
                    self._check_offday_exit(candle, next_exit_candle)
                    continue
            orders = await self.strategy.generate_orders()
            if orders:
                logging.debug(f"Generated {len(orders)} orders at {candle.get('start')}")
            for order in orders:
                self._apply_order(order, candle)
            if candle.get("interval") == self.exit_check_interval:
                if self._check_offday_exit(candle, next_exit_candle):
                    continue
                self._check_exit(candle, next_exit_candle)
        
        # Force close any open position at the end of simulation
        if abs(self.position_state.size) > 1e-9 and timeline:
            last_candle = exit_candles[-1] if exit_candles else timeline[-1]
            exit_price = float(last_candle.get("close") or 0.0)
            self._record_exit(
                candle=last_candle,
                exit_price=exit_price,
                reason="simulation_end",
            )
            
        return {
            "orders": self.orders,
            "exits": self.exit_events,
            "trades": self.trades,
        }


def _build_equity_curve(trades: Sequence[Trade]) -> List[Dict[str, Any]]:
    curve: list[dict[str, Any]] = []
    total = 0.0
    for trade in trades:
        total += trade.pnl
        curve.append({"timestamp": trade.exit_time.isoformat(), "value": total})
    return curve


def _calculate_max_drawdown(curve: Sequence[Mapping[str, Any]]) -> float:
    if not curve:
        return 0.0
    peak = float(curve[0].get("value", 0.0))
    max_drawdown = 0.0
    for point in curve:
        value = float(point.get("value", 0.0))
        peak = max(peak, value)
        drawdown = peak - value
        if drawdown > max_drawdown:
            max_drawdown = drawdown
    return max_drawdown


def _calculate_sharpe_ratio(pnls: Sequence[float]) -> float:
    if len(pnls) < 2:
        return 0.0
    mean = sum(pnls) / len(pnls)
    variance = sum((value - mean) ** 2 for value in pnls) / (len(pnls) - 1)
    std_dev = math.sqrt(variance)
    if math.isclose(std_dev, 0.0):
        return 0.0
    return mean / std_dev


def _build_benchmark_curve(candles: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    if not candles:
        return []
    
    sorted_candles = sorted(candles, key=lambda c: c['start'])
    if not sorted_candles:
        return []
        
    # Use open if available, else close, else 0.0
    initial_open = float(sorted_candles[0].get('open') or sorted_candles[0].get('close') or 0.0)
    curve = []
    
    for c in sorted_candles:
        close = float(c.get('close', 0.0))
        pnl = close - initial_open
        end_time = c.get('end')
        if isinstance(end_time, datetime):
            end_time = end_time.isoformat()
        curve.append({'timestamp': end_time, 'value': pnl})
        
    return curve


def _annotate_trade_excursions(
    trades: Sequence[Trade],
    candles: Sequence[Mapping[str, Any]],
) -> None:
    if not trades or not candles:
        return
    ordered = sorted(candles, key=lambda c: c.get("start") or datetime.min)
    starts = [ensure_utc_datetime(c.get("start")) for c in ordered]
    for trade in trades:
        entry_time = trade.entry_time
        exit_time = trade.exit_time
        if entry_time is None or exit_time is None:
            continue
        if exit_time < entry_time:
            continue
        entry_price = float(trade.entry_price)
        start_idx = bisect.bisect_right(starts, entry_time) - 1
        if start_idx < 0:
            start_idx = 0
        min_low = None
        max_high = None
        idx = start_idx
        while idx < len(ordered):
            candle = ordered[idx]
            c_start = ensure_utc_datetime(candle.get("start"))
            c_end = ensure_utc_datetime(candle.get("end")) or c_start
            if c_start is None:
                idx += 1
                continue
            if c_start > exit_time:
                break
            if c_end < entry_time:
                idx += 1
                continue
            high = float(candle.get("high") or candle.get("open") or 0.0)
            low = float(candle.get("low") or candle.get("open") or 0.0)
            if min_low is None or low < min_low:
                min_low = low
            if max_high is None or high > max_high:
                max_high = high
            idx += 1
        if min_low is None or max_high is None:
            continue
        if trade.side == "SHORT":
            mae = max(0.0, max_high - entry_price)
            mfe = max(0.0, entry_price - min_low)
        else:
            mae = max(0.0, entry_price - min_low)
            mfe = max(0.0, max_high - entry_price)
        trade.mae = mae
        trade.mfe = mfe


def _compute_trade_metrics(
    trades: Sequence[Trade],
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> Dict[str, Any]:
    if not trades:
        return {
            "trade_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "total_pnl": 0.0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "win_rate": 0.0,
            "avg_pnl": 0.0,
            "profit_factor": 0.0,
            "max_drawdown": 0.0,
            "sharpe_ratio": 0.0,
            "avg_holding_time": "0s",
            "avg_daily_trades": 0.0,
            "avg_position_size": 0.0,
            "median_position_size": 0.0,
            "avg_mae": 0.0,
            "avg_mfe": 0.0,
            "equity_curve": [],
        }

    total_pnl = sum(trade.pnl for trade in trades)
    wins = [trade for trade in trades if trade.pnl > 0]
    losses = [trade for trade in trades if trade.pnl < 0]
    win_count = len(wins)
    loss_count = len(losses)
    gross_profit = sum(trade.pnl for trade in wins)
    gross_loss = -sum(trade.pnl for trade in losses)
    trade_count = len(trades)
    win_rate = (len(wins) / trade_count * 100) if trade_count else 0.0
    avg_pnl = total_pnl / trade_count if trade_count else 0.0
    profit_factor = (
        (gross_profit / gross_loss)
        if gross_loss
        else (float("inf") if gross_profit else 0.0)
    )

    equity_curve = _build_equity_curve(trades)
    max_drawdown = _calculate_max_drawdown(equity_curve)
    sharpe_ratio = _calculate_sharpe_ratio([trade.pnl for trade in trades])

    # Avg Holding Time
    holding_times = [(trade.exit_time - trade.entry_time).total_seconds() for trade in trades]
    avg_holding_seconds = sum(holding_times) / len(holding_times) if holding_times else 0.0
    
    def format_duration(seconds: float) -> str:
        if seconds < 60:
            return f"{int(seconds)}s"
        elif seconds < 3600:
            return f"{int(seconds // 60)}m {int(seconds % 60)}s"
        else:
            return f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m"
            
    avg_holding_time_str = format_duration(avg_holding_seconds)

    # Avg Daily Trades
    avg_daily_trades = 0.0
    days_span = 0.0
    
    if start_time and end_time:
        days_span = (end_time - start_time).total_seconds() / 86400.0
    elif trades:
        min_entry = min(t.entry_time for t in trades)
        max_exit = max(t.exit_time for t in trades)
        days_span = (max_exit - min_entry).total_seconds() / 86400.0
        
    if days_span > 0:
        avg_daily_trades = trade_count / days_span

    position_sizes = [abs(trade.quantity) for trade in trades]
    position_sizes.sort()
    avg_position_size = sum(position_sizes) / len(position_sizes) if position_sizes else 0.0
    median_position_size = 0.0
    if position_sizes:
        mid = len(position_sizes) // 2
        if len(position_sizes) % 2 == 1:
            median_position_size = position_sizes[mid]
        else:
            median_position_size = (position_sizes[mid - 1] + position_sizes[mid]) / 2

    mae_values = [trade.mae for trade in trades if trade.mae is not None]
    mfe_values = [trade.mfe for trade in trades if trade.mfe is not None]
    avg_mae = sum(mae_values) / len(mae_values) if mae_values else 0.0
    avg_mfe = sum(mfe_values) / len(mfe_values) if mfe_values else 0.0

    return {
        "trade_count": trade_count,
        "win_count": win_count,
        "loss_count": loss_count,
        "total_pnl": total_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "win_rate": win_rate,
        "avg_pnl": avg_pnl,
        "profit_factor": profit_factor,
        "max_drawdown": max_drawdown,
        "sharpe_ratio": sharpe_ratio,
        "avg_holding_time": avg_holding_time_str,
        "avg_daily_trades": avg_daily_trades,
        "avg_position_size": avg_position_size,
        "median_position_size": median_position_size,
        "avg_mae": avg_mae,
        "avg_mfe": avg_mfe,
        "equity_curve": equity_curve,
    }


def _log_metrics_table(metrics: Mapping[str, Any]) -> None:
    rows = [
        ("Trades", metrics.get("trade_count", 0)),
        ("Total PnL", f"{metrics.get('total_pnl', 0.0):.2f}"),
        ("Gross Profit", f"{metrics.get('gross_profit', 0.0):.2f}"),
        ("Gross Loss", f"{metrics.get('gross_loss', 0.0):.2f}"),
        ("Win Rate", f"{metrics.get('win_rate', 0.0):.2f}%"),
        ("Avg PnL", f"{metrics.get('avg_pnl', 0.0):.2f}"),
        ("Profit Factor", f"{metrics.get('profit_factor', 0.0):.2f}"),
        ("Max Drawdown", f"{metrics.get('max_drawdown', 0.0):.2f}"),
        ("Sharpe", f"{metrics.get('sharpe_ratio', 0.0):.2f}"),
        ("Avg Position", f"{metrics.get('avg_position_size', 0.0):.2f}"),
        ("Median Position", f"{metrics.get('median_position_size', 0.0):.2f}"),
        ("Avg MAE", f"{metrics.get('avg_mae', 0.0):.2f}"),
        ("Avg MFE", f"{metrics.get('avg_mfe', 0.0):.2f}"),
    ]
    logger.info("Performance Summary")
    for label, value in rows:
        logger.info("  %-14s %s", label, value)


async def _fetch_interval_candles(
    client: MarketDataServiceClient,
    *,
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    data_root: str = "data/market-data",
) -> List[Dict[str, Any]]:
    normalized = normalize_interval_token(interval) or interval
    source_interval = normalized if normalized in _BASE_INTERVALS else "1m"
    timeframe = _timeframe_for_interval(source_interval)

    items: List[Dict[str, Any]] = []
    # Try loading from local disk first to avoid HTTP overhead
    try:
        provider = HistoricalDataProvider(base_path=data_root)
        items = await provider.fetch_bars(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
        logger.info(f"Loaded {len(items)} bars from local storage for {timeframe}")
        if not items:
            logger.info("Local storage returned 0 items; falling back to service.")
            raise DataUnavailableError("Local storage empty")
    except (DataUnavailableError, ImportError, Exception) as exc:
        logger.info(f"Local storage load failed ({exc}); falling back to service.")
        response = await client.fetch_historical(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
        items = [bar.model_dump() for bar in response.items]

    if source_interval != normalized:
        candles = _aggregate_market_bars(items, interval=normalized, symbol=symbol)
    else:
        candles = _normalize_market_bars(items, interval=normalized, symbol=symbol)
    return candles

def create_candle(
    start_time: datetime,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    volume: float = 1000.0,
    interval: str = "1m"
) -> Dict[str, Any]:
    """Helper to create a candle dictionary."""
    duration = timedelta(minutes=1)
    if interval == "5m":
        duration = timedelta(minutes=5)
    elif interval == "1h":
        duration = timedelta(hours=1)
        
    end_time = start_time + duration
    return {
        "start": start_time,
        "end": end_time,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "close": close_p,
        "volume": volume,
        "interval": interval,
        "is_closed": True,
    }

async def simulate_mean_reversion():
    logger.info("=== Simulating MeanReversionStrategy ===")
    strategy = MeanReversionStrategy(name="test_mr")
    base_time = datetime.now(SIMULATION_TIMEZONE)
    price = 100.0
    for i in range(25):
        c = create_candle(base_time + timedelta(minutes=i), price, price+1, price-1, price, interval="5m")
        await strategy.on_candle(c)
    logger.info("Feeding drop...")
    for i in range(25, 35):
        price -= 2.0 
        c = create_candle(base_time + timedelta(minutes=i*5), price+1, price+1, price-1, price, interval="5m")
        await strategy.on_candle(c)
    logger.info("Feeding reversal...")
    c = create_candle(base_time + timedelta(minutes=35*5), price, price+2, price, price+1.5, interval="5m")
    await strategy.on_candle(c)
    logger.info("Simulation MeanReversion finished.")

async def simulate_orb_fvg():
    logger.info("=== Simulating ORBFVGBreakoutStrategy ===")
    strategy = OpeningRangeBreakoutStrategy(
        name="test_orb",
        session_open_time="09:30",
        opening_range_minutes=15,
        symbol="NQ",
        session_timezone="America/New_York"
    )
    today = datetime.now(SIMULATION_TIMEZONE).date()
    base_time = datetime.combine(today, datetime.strptime("09:30", "%H:%M").time()).replace(tzinfo=SIMULATION_TIMEZONE)
    logger.info(f"Starting session at {base_time} (America/New_York)")
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        p_open = 105
        p_close = 105
        p_high = 110 if i == 0 else 108
        p_low = 100 if i == 1 else 102
        c = create_candle(t, p_open, p_high, p_low, p_close)
        await strategy.on_candle(c)
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 110, 112.5, 110, 112)
    await strategy.on_candle(c_break)
    t1 = base_time + timedelta(minutes=16)
    c1 = create_candle(t1, 112, 114, 112, 114) 
    await strategy.on_candle(c1)
    t2 = base_time + timedelta(minutes=17)
    c2 = create_candle(t2, 115, 116, 115, 116) 
    await strategy.on_candle(c2)
    t3 = base_time + timedelta(minutes=18)
    c3 = create_candle(t3, 116, 118, 116, 118) 
    await strategy.on_candle(c3)
    logger.info("Simulation ORB finished.")

async def simulate_brr():
    logger.info("=== Simulating BRRStrategy ===")
    strategy = BRRStrategy(
        name="test_brr",
        level_lookback=10,
        retest_window=5,
        rejection_window=5,
        use_fibonacci_confirmation=False
    )
    # Monkey patch to bypass fib check
    strategy._passes_fibonacci = lambda *args: True
    
    strategy._bias_warmup_bars = lambda x: 0
    if "15m" in strategy._trend_trackers:
        strategy._trend_trackers["15m"][21].value = 100.0
        strategy._trend_trackers["15m"][21].ready = True
        strategy._trend_trackers["15m"][50].value = 90.0
        strategy._trend_trackers["15m"][50].ready = True
    
    base_time = datetime.now(SIMULATION_TIMEZONE).replace(minute=10, second=0)

    # 1. Establish Level
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        c = create_candle(t, 98, 100, 98, 99)
        await strategy.on_candle(c)
        
    # 2. Breakout
    logger.info("Feeding breakout...")
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 100, 102, 100, 101.8)
    await strategy.on_candle(c_break)
    
    # 3. Retest
    logger.info("Feeding retest...")
    t_retest = base_time + timedelta(minutes=16)
    c_retest = create_candle(t_retest, 100.05, 100.2, 100.0, 100.05) 
    await strategy.on_candle(c_retest)
    
    # 4. Rejection
    logger.info("Feeding rejection...")
    t_reject = base_time + timedelta(minutes=17)
    c_reject = create_candle(t_reject, 100.2, 102.1, 99.0, 102.0) 
    await strategy.on_candle(c_reject)
    
    logger.info("Simulation BRR finished.")

async def simulate_momentum():
    logger.info("=== Simulating FiveMinuteMomentumStrategy ===")
    strategy = FiveMinuteMomentumStrategy(name="test_mom")
    
    strategy._five_ema_values[21] = 105.0
    strategy._five_ema_values[50] = 103.0
    strategy._five_ema_values[200] = 100.0
    for period, val in strategy._five_ema_values.items():
        if val is not None:
            strategy._ema_5m[period].value = val
            strategy._ema_5m[period].ready = True

    strategy._hourly_bias_value = "long"
    
    for _ in range(50):
        strategy._history["5m"].append({}) 
        strategy._history["1h"].append({}) 
    for x in range(20):
        strategy._rsi_5m.update(60.0) 

    base_time = datetime.now(SIMULATION_TIMEZONE).replace(minute=10, second=0)
    
    logger.info(f"Bias before touch: {strategy._hourly_bias_value}")
    logger.info("Feeding Touch candle...")
    c_touch = create_candle(base_time, 105.5, 106, 104.5, 105.8)
    await strategy.on_candle(c_touch)
    logger.info(f"Bias after touch: {strategy._hourly_bias_value}")
    
    logger.info("Feeding Push candle...")
    t_push = base_time + timedelta(minutes=5)
    c_push = create_candle(t_push, 105.2, 106.5, 105.2, 106.2) 
    await strategy.on_candle(c_push)
    
    logger.info("Simulation Momentum finished.")


def _parse_params(params_list: List[str] | None) -> Dict[str, Any]:
    params = {}
    if not params_list:
        return params
    for p in params_list:
        if "=" not in p:
            continue
        key, value = p.split("=", 1)
        if value.lower() == "true":
            value = True
        elif value.lower() == "false":
            value = False
        else:
            try:
                value = int(value)
            except ValueError:
                try:
                    value = float(value)
                except ValueError:
                    pass
        params[key] = value
    return params


def _resolve_strategy_database_dsn(candidate: str | None) -> str | None:
    if candidate and candidate.strip():
        return candidate.strip()
    for key in ("STRATEGY_DATABASE_URL", "MARIADB_URL", "DATABASE_URL"):
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()
    return None


def _normalise_symbol(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    token = value.strip().upper()
    return token or None


async def _load_persisted_strategy_parameters(
    *,
    strategy_type: str,
    symbol: str | None,
    dsn: str | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    resolved_dsn = _resolve_strategy_database_dsn(dsn)
    if not resolved_dsn:
        logger.info(
            "Strategy DB parameter auto-load skipped: no DSN provided (set --strategy-db-dsn or MARIADB_URL)."
        )
        return {}, None

    engine = None
    try:
        settings = DatabaseSettings(dsn=resolved_dsn)
        engine = create_async_engine(settings)
        repository = StrategyRepository(create_session_factory(engine))
        records = await repository.list()
    except Exception as exc:
        logger.warning("Strategy DB parameter auto-load failed: %s", exc)
        if engine is not None:
            try:
                await engine.dispose()
            except Exception:
                pass
        return {}, None

    try:
        target_type = (strategy_type or "").strip()
        if not target_type:
            return {}, None
        symbol_token = _normalise_symbol(symbol)
        candidates = [
            record
            for record in records
            if (record.strategy_type or "").strip() == target_type
        ]
        if not candidates:
            logger.info("No persisted strategy config found for strategy_type=%s", target_type)
            return {}, None

        def _candidate_score(record: Any) -> tuple[int, int, float, int]:
            rec_symbol = _normalise_symbol(
                record.primary_symbol
                or (record.parameters or {}).get("symbol")
                or (record.parameters or {}).get("primary_symbol")
            )
            if symbol_token and rec_symbol == symbol_token:
                symbol_score = 2
            elif rec_symbol is None:
                symbol_score = 1
            else:
                symbol_score = 0
            enabled_score = 1 if bool(getattr(record, "enabled", False)) else 0
            updated_at = getattr(record, "updated_at", None)
            if isinstance(updated_at, datetime):
                updated_score = updated_at.timestamp()
            else:
                updated_score = 0.0
            record_id = int(getattr(record, "id", 0) or 0)
            return enabled_score, symbol_score, updated_score, record_id

        selected = max(candidates, key=_candidate_score)
        persisted = dict(getattr(selected, "parameters", {}) or {})
        metadata = {
            "id": int(getattr(selected, "id", 0) or 0),
            "title": str(getattr(selected, "title", "") or ""),
            "strategy_type": str(getattr(selected, "strategy_type", "") or ""),
            "enabled": bool(getattr(selected, "enabled", False)),
            "primary_symbol": _normalise_symbol(getattr(selected, "primary_symbol", None)),
            "updated_at": (
                selected.updated_at.isoformat()
                if isinstance(getattr(selected, "updated_at", None), datetime)
                else None
            ),
            "parameter_count": len(persisted),
        }
        logger.info(
            "Loaded persisted strategy config id=%s title=%s strategy_type=%s symbol=%s parameters=%s",
            metadata["id"],
            metadata["title"],
            metadata["strategy_type"],
            metadata["primary_symbol"],
            metadata["parameter_count"],
        )
        return persisted, metadata
    finally:
        if engine is not None:
            await engine.dispose()


def _partition_strategy_parameters(
    strategy: Any, params: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    if not params:
        return {}, []
    describe = getattr(strategy, "get_parameter_definitions", None)
    if not callable(describe):
        return {}, list(params.keys())
    definitions = describe() or {}
    if not isinstance(definitions, Mapping):
        return {}, list(params.keys())
    supported: dict[str, Any] = {}
    ignored: list[str] = []
    for key, value in params.items():
        if key in definitions:
            supported[key] = value
        else:
            ignored.append(key)
    return supported, ignored


def _apply_strategy_parameters(
    strategy: Any, params: Mapping[str, Any], *, source: str
) -> dict[str, Any]:
    supported, ignored = _partition_strategy_parameters(strategy, params)
    if ignored:
        logger.info(
            "Ignored %s parameter keys for %s: %s",
            source,
            getattr(strategy, "name", type(strategy).__name__),
            ",".join(sorted(ignored)),
        )
    if not supported:
        return {}
    apply_updates = getattr(strategy, "apply_parameter_updates", None)
    if not callable(apply_updates):
        return {}
    try:
        applied = apply_updates(supported)
        if isinstance(applied, Mapping):
            return dict(applied)
        return {}
    except Exception as exc:
        logger.warning(
            "Batch apply for %s parameters failed (%s), retrying key-by-key.",
            source,
            exc,
        )
        applied: dict[str, Any] = {}
        for key, value in supported.items():
            try:
                result = apply_updates({key: value})
                if isinstance(result, Mapping):
                    applied.update(dict(result))
            except Exception as key_exc:
                logger.warning(
                    "Skipping %s parameter '%s' for %s: %s",
                    source,
                    key,
                    getattr(strategy, "name", type(strategy).__name__),
                    key_exc,
                )
        return applied


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate strategies with market data checks.")
    parser.add_argument("--symbol", required=True, help="Instrument symbol (e.g. ES).")
    parser.add_argument(
        "--intervals",
        required=True,
        help="Comma-separated list of intervals (e.g. 1m,5m,1h).",
    )
    parser.add_argument(
        "--start",
        required=True,
        help="Inclusive start timestamp (ISO 8601, e.g. 2024-01-01T00:00:00Z).",
    )
    parser.add_argument(
        "--end",
        required=True,
        help="Inclusive end timestamp (ISO 8601, e.g. 2024-01-31T00:00:00Z).",
    )
    parser.add_argument(
        "--market-data-url",
        required=True,
        help="Market data service base URL (e.g. http://localhost:8102).",
    )
    parser.add_argument(
        "--data-root",
        default="data/market-data",
        help="Directory where cached parquet files will be written.",
    )
    parser.add_argument(
        "--auto-backfill",
        action="store_true",
        help="Automatically run backfills for missing ranges.",
    )
    parser.add_argument(
        "--strategy",
        default="mean_reversion",
        choices=("mean_reversion", "orb_fvg", "brr", "momentum", "dynamic_orb_breakout", "buy_the_dip"),
        help="Strategy to replay over historical candles.",
    )
    parser.add_argument(
        "--replay",
        action="store_true",
        help="Replay historical candles instead of running synthetic simulations.",
    )
    parser.add_argument(
        "--rr-ratio",
        type=float,
        default=None,
        help="Fixed RR ratio override when evaluating exits.",
    )
    parser.add_argument(
        "--risk-amount",
        type=float,
        default=None,
        help="Fixed RR risk amount override when evaluating exits.",
    )
    parser.add_argument(
        "--exit-type",
        choices=["fixed", "atr", "trail_atr"],
        default="fixed",
        help="Exit mode: 'fixed' (RR), 'atr' (ATR target), or 'trail_atr' (Trailing ATR). Default: fixed.",
    )
    parser.add_argument(
        "--atr-period",
        type=int,
        default=14,
        help="ATR period for exit calculations. Default: 14.",
    )
    parser.add_argument(
        "--atr-mult",
        type=float,
        default=2.0,
        help="ATR multiplier for SL distance. Default: 2.0.",
    )
    parser.add_argument(
        "--warmup-days",
        type=int,
        default=30,
        help="Days of historical data to pre-load for strategy warmup (default: 30).",
    )
    parser.add_argument(
        "--forbid-pyramiding",
        action="store_true",
        default=False,
        help="Forbid adding to existing positions (pyramiding). Default: false.",
    )
    parser.add_argument(
        "--max-position",
        type=float,
        default=None,
        help="Maximum absolute position size allowed during simulation.",
    )
    parser.add_argument(
        "--single-trade-max-loss",
        type=float,
        default=None,
        help="Hard cap for single trade loss (triggers market close).",
    )
    parser.add_argument(
        "--daily-max-loss",
        type=float,
        default=None,
        help="Daily max loss limit (stops trading for the day).",
    )
    parser.add_argument(
        "--weekend-force-close",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Force close positions before weekends/holidays and stop trading.",
    )
    parser.add_argument(
        "--param",
        action="append",
        help="Strategy parameter in key=value format (e.g., stop_loss_atr_multiple=2.0). Can be used multiple times.",
    )
    parser.add_argument(
        "--load-db-params",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Auto-load persisted strategy parameters from database (default: true).",
    )
    parser.add_argument(
        "--strategy-db-dsn",
        default=None,
        help="Database DSN for strategy config loading (overrides env).",
    )
    args = parser.parse_args()
    if callable(load_dotenv):
        load_dotenv()

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")

    try:
        intervals = _parse_intervals(args.intervals)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        async def _run() -> None:
            if args.replay:
                warmup_start = start - timedelta(days=args.warmup_days)
                params = _parse_params(args.param)
                strategy_map = {
                    "mean_reversion": MeanReversionStrategy,
                    "orb_fvg": OpeningRangeBreakoutStrategy,
                    "brr": BRRStrategy,
                    "momentum": FiveMinuteMomentumStrategy,
                    "dynamic_orb_breakout": DynamicORBStrategy,
                    "buy_the_dip": BuyTheDipStrategy,
                }
                strategy_cls = strategy_map[args.strategy]
                
                # Filter valid params for this strategy class
                sig = inspect.signature(strategy_cls)
                valid_params = {k: v for k, v in params.items() if k in sig.parameters}
                if args.load_db_params:
                    logger.info(
                        "Replay applies persisted DB parameters first, then CLI --param overrides."
                    )
                else:
                    logger.info(
                        "Replay DB parameter auto-load disabled; using strategy defaults + CLI --param only."
                    )
                local_intervals = list(intervals)
                preferred_interval = valid_params.get("interval") or getattr(strategy_cls, "interval", None)
                if preferred_interval:
                    normalized_interval = normalize_interval_token(str(preferred_interval)) or str(preferred_interval)
                    if normalized_interval not in local_intervals:
                        local_intervals.append(normalized_interval)
                    if local_intervals[0] != normalized_interval:
                        local_intervals = [
                            normalized_interval,
                            *[item for item in local_intervals if item != normalized_interval],
                        ]
                await _ensure_market_data(args, local_intervals, warmup_start, end)
                db_metadata: dict[str, Any] | None = None
                db_params_applied: dict[str, Any] = {}
                cli_params_applied: dict[str, Any] = {}
                
                if args.strategy == "orb_fvg":
                    orb_kwargs = dict(valid_params)
                    orb_kwargs.pop("symbol", None)
                    orb_kwargs.pop("interval", None)
                    strategy = strategy_cls(
                        name=f"replay_{args.strategy}",
                        symbol=args.symbol,
                        interval=local_intervals[0],
                        **orb_kwargs,
                    )
                elif args.strategy == "brr":
                    strategy = strategy_cls(name=f"replay_{args.strategy}")
                    setattr(strategy, "symbol", args.symbol)
                    # Tell strategy we are replaying history to prevent auto-backfill
                    setattr(strategy, "_history_replay_in_progress", True)
                    # Set entry_timeframe to match the first interval provided
                    setattr(strategy, "entry_timeframe", local_intervals[0])
                    
                    # Force update of internal interval state including trend trackers
                    if hasattr(strategy, "_setup_state"):
                        strategy._setup_state()
                        # Also update intervals list for the strategy base class
                        strategy.intervals = [strategy._entry_interval, strategy._trend_interval]
                    elif hasattr(strategy, "_resolve_mode_intervals"):
                        strategy._entry_interval, strategy._trend_interval = strategy._resolve_mode_intervals()
                        strategy.intervals = [strategy._entry_interval, strategy._trend_interval]
                        strategy._refresh_interval_state()
                elif args.strategy == "momentum":
                    momentum_kwargs = dict(valid_params)
                    momentum_kwargs.pop("symbol", None)
                    momentum_kwargs.pop("interval", None)
                    strategy = strategy_cls(
                        name=f"replay_{args.strategy}",
                        interval=local_intervals[0],
                        symbol=args.symbol,
                        **momentum_kwargs,
                    )
                    setattr(strategy, "_history_replay_in_progress", True)
                elif args.strategy == "mean_reversion":
                    mean_reversion_kwargs = dict(valid_params)
                    mean_reversion_kwargs.pop("symbol", None)
                    mean_reversion_kwargs.pop("interval", None)
                    strategy = strategy_cls(
                        name=f"replay_{args.strategy}",
                        interval=local_intervals[0],
                        symbol=args.symbol,
                        **mean_reversion_kwargs,
                    )
                    setattr(strategy, "_history_replay_in_progress", True)
                elif args.strategy == "dynamic_orb_breakout":
                    # Set defaults but allow override from params
                    if "session_mode" not in valid_params:
                        valid_params["session_mode"] = "New-York"
                    if "enable_auto_stage_orders" not in valid_params:
                        valid_params["enable_auto_stage_orders"] = True
                        
                    strategy = strategy_cls(
                        name=f"replay_{args.strategy}",
                        interval=local_intervals[0],
                        symbol=args.symbol,
                        **valid_params,
                    )
                    setattr(strategy, "_history_replay_in_progress", True)
                elif args.strategy == "buy_the_dip":
                    strategy = strategy_cls(
                        name=f"replay_{args.strategy}",
                        interval=local_intervals[0],
                        symbol=args.symbol,
                        **valid_params,
                    )
                    setattr(strategy, "_history_replay_in_progress", True)
                else:
                    strategy = strategy_cls(name=f"replay_{args.strategy}")
                    setattr(strategy, "symbol", args.symbol)
                    setattr(strategy, "_history_replay_in_progress", True)

                runtime_strategy_type = (
                    getattr(strategy, "strategy_type", None)
                    or getattr(strategy_cls, "strategy_type", None)
                    or args.strategy
                )
                if args.load_db_params:
                    persisted_params, db_metadata = await _load_persisted_strategy_parameters(
                        strategy_type=str(runtime_strategy_type),
                        symbol=args.symbol,
                        dsn=args.strategy_db_dsn,
                    )
                    if persisted_params:
                        db_params_applied = _apply_strategy_parameters(
                            strategy, persisted_params, source="database"
                        )
                if hasattr(strategy, "symbol") and args.symbol:
                    setattr(strategy, "symbol", args.symbol)
                if params:
                    cli_params_applied = _apply_strategy_parameters(
                        strategy, params, source="cli --param"
                    )

                setattr(strategy, "forbid_pyramiding", bool(args.forbid_pyramiding))
                if args.max_position is not None:
                    setattr(strategy, "max_position", float(args.max_position))
                client = MarketDataServiceClient(args.market_data_url)
                try:
                    # Fetch data including warmup period
                    all_candles_by_interval: dict[str, List[Dict[str, Any]]] = {}
                    for interval in local_intervals:
                        all_candles_by_interval[interval] = await _fetch_interval_candles(
                            client,
                            symbol=args.symbol,
                            interval=interval,
                            start=warmup_start,
                            end=end,
                            data_root=args.data_root,
                        )

                    # Split into warmup and simulation sets
                    warmup_candles: List[Dict[str, Any]] = []
                    sim_candles_by_interval: dict[str, List[Dict[str, Any]]] = {}

                    for interval, candles in all_candles_by_interval.items():
                        sim_subset = []
                        for candle in candles:
                            c_start = candle.get("start")
                            if c_start is None:
                                continue
                            if c_start < start:
                                warmup_candles.append(candle)
                            else:
                                sim_subset.append(candle)
                        sim_candles_by_interval[interval] = sim_subset

                    # Sort warmup candles by time to feed them in order
                    warmup_candles.sort(key=lambda c: c.get("start"))

                    # Initialize strategy lifecycle
                    if hasattr(strategy, "on_start"):
                        res = strategy.on_start()
                        if asyncio.iscoroutine(res):
                            await res

                    logger.info(f"Warming up strategy with {len(warmup_candles)} candles from {warmup_start} to {start}...")
                    
                    # Manual warmup is removed in favor of CandleReplayEngine handling it
                    # This ensures indicators (like ATR) in the engine have access to full history
                    
                    # Enable trading for simulation
                    if hasattr(strategy, "_history_replay_in_progress"):
                        setattr(strategy, "_history_replay_in_progress", False)

                    # Pass ALL candles (warmup + sim) to the engine so it can calculate indicators correctly
                    engine = CandleReplayEngine(
                        strategy,
                        all_candles_by_interval,
                        rr_ratio=args.rr_ratio,
                        risk_amount=args.risk_amount,
                        exit_type=args.exit_type,
                        atr_period=args.atr_period,
                        atr_mult=args.atr_mult,
                        forbid_pyramiding=args.forbid_pyramiding,
                        max_position=args.max_position,
                        single_trade_max_loss=args.single_trade_max_loss,
                        daily_max_loss=args.daily_max_loss,
                        weekend_force_close=args.weekend_force_close,
                    )
                    
                    # Start replay from the simulation start time
                    # The engine will handle warmup for candles before this time
                    results = await engine.replay(simulation_start=start)
                    
                    if hasattr(strategy, "log_statistics"):
                        strategy.log_statistics()
                        
                    trades = results["trades"]
                    if local_intervals and local_intervals[0] in sim_candles_by_interval:
                        _annotate_trade_excursions(
                            trades,
                            sim_candles_by_interval[local_intervals[0]],
                        )
                    summary = _compute_trade_metrics(trades, start_time=start, end_time=end)
                    _log_metrics_table(summary)

                    # Prepare report data
                    cmd_line = " ".join(sys.argv)
                    timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
                    start_str = start.strftime('%Y%m%d')
                    end_str = end.strftime('%Y%m%d')
                    
                    # Compute Benchmark Curve (Buy and Hold)
                    benchmark_curve = []
                    if local_intervals and local_intervals[0] in sim_candles_by_interval:
                        benchmark_curve = _build_benchmark_curve(
                            sim_candles_by_interval[local_intervals[0]]
                        )

                    # Convert candles to serializable format (dates to strings)
                    serializable_candles = {}
                    for interval, candles in sim_candles_by_interval.items():
                         # Limit candle data size if needed, but user asked for full data
                         serializable_candles[interval] = []
                         for c in candles:
                             sc = c.copy()
                             if isinstance(sc.get("start"), datetime):
                                 sc["start"] = sc["start"].isoformat()
                             if isinstance(sc.get("end"), datetime):
                                 sc["end"] = sc["end"].isoformat()
                             serializable_candles[interval].append(sc)

                    report_id = uuid4().hex
                    report = {
                        "meta": {
                            "command": cmd_line,
                            "timestamp": datetime.now().isoformat(),
                            "strategy": args.strategy,
                            "symbol": args.symbol,
                            "intervals": local_intervals,
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "exit_type": args.exit_type,
                            "rr_ratio": args.rr_ratio,
                            "risk_amount": args.risk_amount,
                            "atr_period": args.atr_period,
                            "atr_mult": args.atr_mult,
                            "report_id": report_id,
                            "load_db_params": bool(args.load_db_params),
                            "db_strategy_config": db_metadata,
                            "db_params_applied_count": len(db_params_applied),
                            "cli_params_applied_count": len(cli_params_applied),
                        },
                        "summary": {k: v for k, v in summary.items() if k != "equity_curve"},
                        "equity_curve": summary.get("equity_curve", []),
                        "benchmark_curve": benchmark_curve,
                        "trades": [trade.as_dict() for trade in trades],
                        "candles": serializable_candles,
                    }
                    
                    # Ensure reports directory exists
                    reports_dir = Path("reports")
                    reports_dir.mkdir(exist_ok=True)
                    
                    # Save report to JSON file
                    filename = f"{args.strategy}_{args.symbol}_{start_str}_{end_str}_{timestamp_str}.json"
                    report_path = reports_dir / filename
                    
                    with open(report_path, "w", encoding="utf-8") as f:
                        json.dump(report, f, ensure_ascii=False, indent=2)
                        
                    # Also save as JSONP/JS file for easier local loading
                    js_filename = f"data_{filename}.js"
                    js_path = reports_dir / js_filename
                    with open(js_path, "w", encoding="utf-8") as f:
                        f.write(f"window.reportData = {json.dumps(report, ensure_ascii=False)};")

                    # Update manifest.js
                    manifest_path = reports_dir / "data_manifest.js"
                    manifest_entry = {
                        "id": filename,
                        "js_file": js_filename,
                        "meta": report["meta"],
                        "summary": report["summary"],
                        "report_id": report_id,
                    }
                    
                    manifest = []
                    # Try to read existing manifest from the JS file
                    if manifest_path.exists():
                        try:
                            with open(manifest_path, "r", encoding="utf-8") as f:
                                content = f.read()
                                # Extract JSON part: window.reportManifest = [...];
                                if content.startswith("window.reportManifest = ") and content.strip().endswith(";"):
                                    json_part = content[len("window.reportManifest = "):-1]
                                    manifest = json.loads(json_part)
                        except Exception as e:
                            logger.warning(f"Failed to load existing manifest: {e}")
                    
                    # Prepend new entry
                    manifest.insert(0, manifest_entry)
                    
                    with open(manifest_path, "w", encoding="utf-8") as f:
                        f.write(f"window.reportManifest = {json.dumps(manifest, ensure_ascii=False, indent=2)};")

                    logger.info(f"Simulation report saved to {report_path}")
                    print(f"Report generated: {report_path}")
                    logger.info(
                        "Replay complete: %d orders, %d exits",
                        len(results["orders"]),
                        len(results["exits"]),
                    )
                finally:
                    await client.aclose()
            else:
                await simulate_mean_reversion()
                print("-" * 50)
                await simulate_orb_fvg()
                print("-" * 50)
                await simulate_brr()
                print("-" * 50)
                await simulate_momentum()

        asyncio.run(_run())
    except Exception:
        logger.exception("Simulation failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
