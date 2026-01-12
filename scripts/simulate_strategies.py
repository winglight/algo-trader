import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence

# Add project root to path
sys.path.append(os.getcwd())

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("Simulation")

from scripts.run_backfill import (
    MAX_BARS_PER_REQUEST,
    ONE_MONTH,
    _parse_timeframe_interval,
    iter_chunk_ranges,
    parse_timestamp,
    run_backfill,
)
from src.common.market_data.aggregation import normalize_interval_token
from src.server.market_data import MarketDataServiceClient
from src.strategies.mean_reversion_strategy import MeanReversionStrategy
from src.strategies.orb_fvg import OpeningRangeBreakoutStrategy
from src.strategies.brr_strategy import BRRStrategy
from src.strategies.five_minute_momentum import FiveMinuteMomentumStrategy

_DEFAULT_TIMEOUT = 20.0
_DEFAULT_CONNECT_TIMEOUT = 10.0
_DEFAULT_READ_TIMEOUT = 120.0
_DEFAULT_WRITE_TIMEOUT = 30.0
_DEFAULT_POOL_TIMEOUT = 5.0
_DEFAULT_CHUNK_DELAY = 3.0
_DEFAULT_RETRY_ATTEMPTS = 3
_DEFAULT_RETRY_DELAY = 2.0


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
        max_span_days=ONE_MONTH.days,
        retry_attempts=_DEFAULT_RETRY_ATTEMPTS,
        retry_delay=_DEFAULT_RETRY_DELAY,
    )


def _describe_backfill_command(
    args: argparse.Namespace,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> str:
    return (
        "python scripts/run_backfill.py"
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
    for missing_start, missing_end in missing_ranges:
        logger.warning(
            "Missing range: %s -> %s", missing_start.isoformat(), missing_end.isoformat()
        )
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
                logger.info("  %s -> %s", chunk_start.isoformat(), chunk_end.isoformat())


async def _ensure_market_data(
    args: argparse.Namespace,
    intervals: Sequence[str],
    start: datetime,
    end: datetime,
) -> None:
    client = MarketDataServiceClient(args.market_data_url)
    try:
        for interval_token in intervals:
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
            logger.warning("Run backfill to fill gaps: %s", backfill_hint)

            if args.auto_backfill:
                logger.info("Auto-backfill enabled; scheduling backfill for %s.", timeframe)
                backfill_args = _build_backfill_args(args, timeframe)
                interval_delta = _parse_timeframe_interval(timeframe)
                for missing_start, missing_end in missing_ranges:
                    await run_backfill(backfill_args, missing_start, missing_end, interval_delta)
    finally:
        await client.aclose()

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
        "is_closed": True
    }

def simulate_mean_reversion():
    logger.info("=== Simulating MeanReversionStrategy ===")
    strategy = MeanReversionStrategy(name="test_mr")
    base_time = datetime.now(timezone.utc)
    price = 100.0
    for i in range(25):
        c = create_candle(base_time + timedelta(minutes=i), price, price+1, price-1, price, interval="5m")
        strategy.on_candle(c)
    logger.info("Feeding drop...")
    for i in range(25, 35):
        price -= 2.0 
        c = create_candle(base_time + timedelta(minutes=i*5), price+1, price+1, price-1, price, interval="5m")
        strategy.on_candle(c)
    logger.info("Feeding reversal...")
    c = create_candle(base_time + timedelta(minutes=35*5), price, price+2, price, price+1.5, interval="5m")
    strategy.on_candle(c)
    logger.info("Simulation MeanReversion finished.")

def simulate_orb_fvg():
    logger.info("=== Simulating ORBFVGBreakoutStrategy ===")
    strategy = OpeningRangeBreakoutStrategy(
        name="test_orb",
        session_open_time="09:30",
        opening_range_minutes=15,
        symbol="NQ",
        session_timezone="UTC"
    )
    today = datetime.now(timezone.utc).date()
    base_time = datetime.combine(today, datetime.strptime("09:30", "%H:%M").time()).replace(tzinfo=timezone.utc)
    logger.info(f"Starting session at {base_time} (UTC)")
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        p_open = 105
        p_close = 105
        p_high = 110 if i == 0 else 108
        p_low = 100 if i == 1 else 102
        c = create_candle(t, p_open, p_high, p_low, p_close)
        strategy.on_candle(c)
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 110, 112.5, 110, 112)
    strategy.on_candle(c_break)
    t1 = base_time + timedelta(minutes=16)
    c1 = create_candle(t1, 112, 114, 112, 114) 
    strategy.on_candle(c1)
    t2 = base_time + timedelta(minutes=17)
    c2 = create_candle(t2, 115, 116, 115, 116) 
    strategy.on_candle(c2)
    t3 = base_time + timedelta(minutes=18)
    c3 = create_candle(t3, 116, 118, 116, 118) 
    strategy.on_candle(c3)
    logger.info("Simulation ORB finished.")

def simulate_brr():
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
    
    base_time = datetime.now(timezone.utc).replace(minute=10, second=0)

    # 1. Establish Level
    for i in range(15):
        t = base_time + timedelta(minutes=i)
        c = create_candle(t, 98, 100, 98, 99)
        strategy.on_candle(c)
        
    # 2. Breakout
    logger.info("Feeding breakout...")
    t_break = base_time + timedelta(minutes=15)
    c_break = create_candle(t_break, 100, 102, 100, 101.8)
    strategy.on_candle(c_break)
    
    # 3. Retest
    logger.info("Feeding retest...")
    t_retest = base_time + timedelta(minutes=16)
    c_retest = create_candle(t_retest, 100.05, 100.2, 100.0, 100.05) 
    strategy.on_candle(c_retest)
    
    # 4. Rejection
    logger.info("Feeding rejection...")
    t_reject = base_time + timedelta(minutes=17)
    c_reject = create_candle(t_reject, 100.2, 102.1, 99.0, 102.0) 
    strategy.on_candle(c_reject)
    
    logger.info("Simulation BRR finished.")

def simulate_momentum():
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

    base_time = datetime.now(timezone.utc).replace(minute=10, second=0)
    
    logger.info(f"Bias before touch: {strategy._hourly_bias_value}")
    logger.info("Feeding Touch candle...")
    c_touch = create_candle(base_time, 105.5, 106, 104.5, 105.8)
    strategy.on_candle(c_touch)
    logger.info(f"Bias after touch: {strategy._hourly_bias_value}")
    
    logger.info("Feeding Push candle...")
    t_push = base_time + timedelta(minutes=5)
    c_push = create_candle(t_push, 105.2, 106.5, 105.2, 106.2) 
    strategy.on_candle(c_push)
    
    logger.info("Simulation Momentum finished.")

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
    args = parser.parse_args()

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")

    try:
        intervals = _parse_intervals(args.intervals)
    except ValueError as exc:
        parser.error(str(exc))

    try:
        asyncio.run(_ensure_market_data(args, intervals, start, end))
        simulate_mean_reversion()
        print("-" * 50)
        simulate_orb_fvg()
        print("-" * 50)
        simulate_brr()
        print("-" * 50)
        simulate_momentum()
    except Exception:
        logger.exception("Simulation failed")


if __name__ == "__main__":
    main()
