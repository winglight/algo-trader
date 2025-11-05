#!/usr/bin/env python3
"""
Run a market-data backfill job locally without starting the FastAPI server.

This script enqueues a backfill job via BackfillManager and executes it
immediately using the existing MarketDataServiceClient and
HistoricalDataProvider implementations. Progress events are printed to the
console so you can observe the lifecycle without relying on the websocket
hub or Redis forwarding.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import sys
from pathlib import Path
import httpx

# Ensure project root is on sys.path so `src.*` imports work when running directly
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.server.market_data import (
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
)
from src.market_data.storage import HistoricalDataProvider


MAX_BARS_PER_REQUEST = 100_000
ONE_MONTH = timedelta(days=30)
_TIMEFRAME_PATTERN = re.compile(r"^bar_(\d+)([smhdw])$")

# 指数期货根符号集合（包含微型与常规合约），用于有效期起始日期对齐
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


class ConsoleHub:
    """Simple hub that prints backfill progress events to stdout."""

    async def broadcast(self, channel: str, payload: dict[str, Any]) -> None:
        progress = payload.get("progress") or {}
        status = progress.get("status") or "update"
        message = progress.get("message") or ""
        job = payload.get("job") or {}
        timestamp = datetime.now(timezone.utc).isoformat()
        print(f"[{timestamp}] {job.get('id', channel)} {status.upper()}: {message}")


def parse_timestamp(raw: str) -> datetime:
    """Parse ISO-8601 timestamps (with optional trailing Z)."""

    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_timeframe_interval(timeframe: str) -> timedelta:
    """Return the interval represented by a ``bar_*`` timeframe."""

    match = _TIMEFRAME_PATTERN.fullmatch(timeframe.strip().lower())
    if not match:
        raise ValueError(f"Unsupported timeframe: {timeframe!r}")

    quantity = int(match.group(1))
    unit = match.group(2)
    if quantity <= 0:
        raise ValueError("Timeframe interval must be greater than zero")

    if unit == "s":
        interval = timedelta(seconds=quantity)
    elif unit == "m":
        interval = timedelta(minutes=quantity)
    elif unit == "h":
        interval = timedelta(hours=quantity)
    elif unit == "d":
        interval = timedelta(days=quantity)
    elif unit == "w":
        interval = timedelta(weeks=quantity)
    else:  # pragma: no cover - guarded by regex
        raise ValueError(f"Unsupported timeframe unit: {unit!r}")

    if interval <= timedelta(0):
        raise ValueError("Timeframe interval must be greater than zero")
    return interval


def _iter_chunk_ranges(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    max_bars: int = MAX_BARS_PER_REQUEST,
    max_span: timedelta = ONE_MONTH,
) -> Iterator[tuple[datetime, datetime]]:
    """Yield inclusive chunk ranges covering ``[start, end]`` without overlap."""

    if end < start:
        raise ValueError("end must be greater than or equal to start")
    if interval <= timedelta(0):
        raise ValueError("interval must be greater than zero")
    if max_bars < 1:
        raise ValueError("max_bars must be at least 1")
    if max_span <= timedelta(0):
        raise ValueError("max_span must be greater than zero")

    current_start = start
    while current_start <= end:
        limit_by_bars = current_start + interval * (max_bars - 1)
        limit_by_time = current_start + max_span
        chunk_end = min(end, limit_by_bars, limit_by_time)
        if chunk_end < current_start:
            chunk_end = current_start

        yield current_start, chunk_end

        if chunk_end >= end:
            break
        current_start = chunk_end + interval


def _is_index_future_symbol(symbol: str) -> bool:
    token = (symbol or "").strip().upper()
    if not token:
        return False
    if token.startswith("FUT:"):
        token = token[4:]
    root = re.sub(r"\d+.*", "", token)
    return root in _INDEX_FUTURE_ROOTS


def _quarter_month_start(now: datetime) -> datetime:
    """返回与 ``now`` 对应的当前季度合约月份的月初（UTC）。

    例如：
    - 3/6/9/12 月：取该月 1 日 00:00:00Z；
    - 其他月份：回退到最近的季度月（1-2 -> 上年12；4-5 -> 3；7-8 -> 6；10-11 -> 9）。
    该策略满足“同一个月份即可”的实测要求，并确保 start <= end。
    """
    month = now.month
    year = now.year
    if month in (3, 6, 9, 12):
        return datetime(year, month, 1, tzinfo=timezone.utc)
    if month in (1, 2):
        return datetime(year - 1, 12, 1, tzinfo=timezone.utc)
    if month in (4, 5):
        return datetime(year, 3, 1, tzinfo=timezone.utc)
    if month in (7, 8):
        return datetime(year, 6, 1, tzinfo=timezone.utc)
    return datetime(year, 9, 1, tzinfo=timezone.utc)


async def run_backfill(
    args: argparse.Namespace,
    start: datetime,
    end: datetime,
    interval: timedelta,
) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    catalog = MarketDataCatalog(base_path=args.output_dir)
    provider = HistoricalDataProvider(base_path=args.output_dir)
    hub = ConsoleHub()
    manager = BackfillManager(catalog=catalog, websocket_hub=hub)

    # Construct httpx.Timeout with granular overrides when provided
    timeout: float | httpx.Timeout
    timeout = httpx.Timeout(
        timeout=args.timeout,
        connect=args.connect_timeout,
        read=args.read_timeout,
        write=args.write_timeout,
        pool=args.pool_timeout,
    )

    client = MarketDataServiceClient(args.service_url, timeout=timeout)

    chunk_ranges = list(
        _iter_chunk_ranges(
            start,
            end,
            interval,
            max_bars=args.max_bars_per_request,
            max_span=timedelta(days=args.max_span_days),
        )
    )
    total_chunks = len(chunk_ranges)

    try:
        for index, (chunk_start, chunk_end) in enumerate(chunk_ranges, start=1):
            print(
                "Processing chunk"
                f" {index}/{total_chunks}: {chunk_start.isoformat()} -> {chunk_end.isoformat()}"
            )

            job = await manager.enqueue_backfill(
                args.symbol,
                args.timeframe,
                start=chunk_start,
                end=chunk_end,
            )
            print(f"Enqueued job {job.id} for chunk {index}/{total_chunks}")

            # Execute the backfill job, with simple retries on transient service issues
            attempt = 1
            backoff = args.retry_delay
            while True:
                try:
                    job = await manager.run_backfill_job_with_service(
                        job.id,
                        client=client,
                        storage=provider,
                    )
                    break
                except MarketDataServiceUnavailable as exc:
                    if attempt >= args.retry_attempts or not getattr(exc, "retryable", True):
                        raise
                    print(
                        f"Market data service unavailable (attempt {attempt}/{args.retry_attempts}): {exc}. "
                        f"Retrying in {backoff:.2f}s..."
                    )
                    await asyncio.sleep(backoff)
                    attempt += 1
                    backoff *= 2.0

            print(f"Job {job.id} finished with status: {job.status}")
            if job.metadata:
                print("Result metadata:")
                for key, value in job.metadata.items():
                    print(f"  {key}: {value}")
            if job.logs:
                print("Job logs:")
                for entry in job.logs:
                    print(f"  - {entry}")

            if index < total_chunks:
                print(f"Waiting {args.chunk_delay:.2f} seconds before the next chunk...")
                await asyncio.sleep(args.chunk_delay)
    finally:
        await client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a market-data backfill locally.")
    parser.add_argument("--service-url", required=True, help="Market data service base URL.")
    parser.add_argument("--symbol", required=True, help="Instrument symbol (e.g. ES).")
    parser.add_argument("--timeframe", default="bar_1m", help="Data type / timeframe.")
    parser.add_argument("--start", required=True, help="Inclusive start (ISO 8601, e.g. 2024-01-01T00:00:00Z).")
    parser.add_argument("--end", required=True, help="Inclusive end (ISO 8601).")
    parser.add_argument(
        "--output-dir",
        default="data/market-data",
        help="Directory where cached parquet files will be written.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Base HTTP timeout in seconds (applies to all phases unless overridden).",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=10.0,
        help="HTTP connect timeout in seconds.",
    )
    parser.add_argument(
        "--read-timeout",
        type=float,
        default=120.0,
        help="HTTP read timeout in seconds (defaults to a safer 120s for historical backfill).",
    )
    parser.add_argument(
        "--write-timeout",
        type=float,
        default=30.0,
        help="HTTP write timeout in seconds.",
    )
    parser.add_argument(
        "--pool-timeout",
        type=float,
        default=5.0,
        help="HTTP connection pool acquisition timeout in seconds.",
    )
    parser.add_argument(
        "--chunk-delay",
        type=float,
        default=3.0,
        help="Seconds to wait between sequential chunk requests.",
    )
    parser.add_argument(
        "--max-bars-per-request",
        type=int,
        default=MAX_BARS_PER_REQUEST,
        help="Maximum number of bars per request to the market data service.",
    )
    parser.add_argument(
        "--max-span-days",
        type=int,
        default=ONE_MONTH.days,
        help="Maximum calendar span per request (in days).",
    )
    parser.add_argument(
        "--retry-attempts",
        type=int,
        default=3,
        help="Number of retry attempts when the market data service is temporarily unavailable.",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=2.0,
        help="Initial retry delay in seconds; doubles on each subsequent attempt.",
    )
    args = parser.parse_args()

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")
    if args.chunk_delay < 0:
        parser.error("--chunk-delay must be non-negative")

    try:
        interval = _parse_timeframe_interval(args.timeframe)
    except ValueError as exc:
        parser.error(str(exc))

    # 指数期货自动对齐起始时间到当前季度合约月份的月初
    if _is_index_future_symbol(args.symbol):
        aligned_start = _quarter_month_start(end)
        if aligned_start > end:
            parser.error("Aligned start exceeds end; please check input timestamps.")
        if aligned_start != start:
            print(
                f"Aligning start for index future {args.symbol}: "
                f"{start.isoformat()} -> {aligned_start.isoformat()}"
            )
            start = aligned_start

    asyncio.run(run_backfill(args, start, end, interval))


if __name__ == "__main__":
    main()
