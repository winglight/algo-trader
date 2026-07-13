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
from contextlib import suppress
import copy
import asyncio
import logging
import re
import shlex
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import sys
from pathlib import Path
import httpx
import os

# Ensure project root is on sys.path so `src.*` imports work when running directly
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.env._env_shared import ROOT_DIR, load_env_file
from src.common.ib_gateway import IBGatewaySettings, _parse_client_id_fallbacks
from src.common.market_hours import is_us_equity_trading_day
from src.ib.client import IBAsyncClient
from src.ib.contract_builder import ContractDefaults, ContractParams, IBContractFactory
from src.market_data.config import load_market_data_settings
from src.common.market_data.history_chunks import (
    DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    DEFAULT_HISTORY_MAX_SPAN,
    iter_chunk_ranges,
    iter_future_chunk_ranges,
)
from src.market_data.pricing import PriceNormalizer
from src.market_data.storage import HistoricalDataProvider
from src.market_data.service import (
    _contract_debug_snapshot,
    _duration_from_bounds,
    _build_contract_qualification_candidates,
    _timeframe_to_ib_bar_size,
)
from src.server.market_data import (
    BackfillManager,
    MarketDataCatalog,
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
)


MAX_BARS_PER_REQUEST = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST
ONE_MONTH = DEFAULT_HISTORY_MAX_SPAN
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

_QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)
_NEW_YORK = ZoneInfo("America/New_York")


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


def _third_friday(year: int, month: int) -> datetime:
    first_day = datetime(year, month, 1, tzinfo=timezone.utc)
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


def _nearest_index_future_contract_month(reference: datetime) -> str:
    """Return the quarterly futures contract month active for a historical chunk."""

    reference_utc = reference.astimezone(timezone.utc)
    year = reference_utc.year
    while True:
        for month in _QUARTERLY_CONTRACT_MONTHS:
            expiry = _third_friday(year, month)
            if reference_utc <= expiry:
                return f"{year}{month:02d}"
        year += 1


def _resolve_ib_settings(args: argparse.Namespace) -> IBGatewaySettings:
    env_map: dict[str, str] = {}
    broker_runner_path = ROOT_DIR / "config" / "broker_runner_service.env"
    if broker_runner_path.exists():
        env_map.update(load_env_file(broker_runner_path))
    else:
        broker_runner_example_path = ROOT_DIR / "config" / "broker_runner_service.env.example"
        if broker_runner_example_path.exists():
            env_map.update(load_env_file(broker_runner_example_path))
    env_map.update(os.environ)
    settings = IBGatewaySettings.from_env(prefix="BROKER_RUNNER_IB_", env=env_map)
    if args.ib_host:
        settings.host = args.ib_host
    if args.ib_port:
        settings.port = args.ib_port
    if args.ib_connect_timeout is not None:
        settings.connect_timeout = args.ib_connect_timeout
    if args.ib_historical_timeout is not None:
        settings.historical_timeout = args.ib_historical_timeout
    if args.ib_read_only:
        settings.read_only = True
    if args.ib_account:
        settings.account = args.ib_account

    client_id = args.ib_client_id
    if client_id is None:
        env_id = env_map.get("IB_BACKFILL_CLIENT_ID")
        if env_id:
            try:
                client_id = int(env_id)
            except ValueError:
                client_id = None
    if client_id is None:
        client_id = (
            settings.client_id_fallbacks[0]
            if settings.client_id_fallbacks
            else settings.client_id + 1
        )
    if client_id is not None:
        settings.client_id = client_id

    fallback_value = args.ib_client_id_fallbacks
    if not fallback_value:
        fallback_value = env_map.get("IB_BACKFILL_CLIENT_ID_FALLBACKS")
    if fallback_value:
        settings.client_id_fallbacks = _parse_client_id_fallbacks(fallback_value)
    elif not settings.client_id_fallbacks:
        settings.client_id_fallbacks = tuple(
            range(settings.client_id + 1, settings.client_id + 6)
        )

    settings.validate()
    return settings


def _load_contract_factory() -> IBContractFactory:
    settings = load_market_data_settings()
    defaults = ContractDefaults(
        stock_exchange=settings.default_stock_exchange,
        stock_currency=settings.default_stock_currency,
        future_exchange=settings.default_future_exchange,
        future_currency=settings.default_future_currency,
        index_exchange=settings.default_index_exchange,
        index_currency=settings.default_index_currency,
        forex_exchange=settings.default_forex_exchange,
        forex_currency=settings.default_forex_currency,
    )
    return IBContractFactory(defaults)


def _build_contract(
    factory: IBContractFactory,
    *,
    symbol: str,
    end_utc: datetime,
    sec_type: str | None = None,
    exchange: str | None = None,
    currency: str | None = None,
    local_symbol: str | None = None,
    primary_exchange: str | None = None,
    trading_class: str | None = None,
    expiry: str | None = None,
) -> tuple[Any, str]:
    metadata = {
        "reference_date": end_utc.date().isoformat(),
        "include_expired": True,
    }
    params = ContractParams(
        symbol=symbol,
        sec_type=sec_type,
        exchange=exchange,
        currency=currency,
        local_symbol=local_symbol,
        primary_exchange=primary_exchange,
        trading_class=trading_class,
        last_trade_date_or_contract_month=expiry,
        metadata=metadata,
    )
    result = factory.build(params)
    return result.contract, result.sec_type


def _normalize_bar_records(
    bars: list[Any],
    *,
    symbol: str,
    sec_type: str,
    start_utc: datetime | None,
    end_utc: datetime,
    normalizer: PriceNormalizer,
) -> list[dict[str, Any]]:
    context = normalizer.resolve(symbol, sec_type, {})
    records: list[dict[str, Any]] = []
    for bar in bars:
        timestamp = getattr(bar, "time", None)
        if not isinstance(timestamp, datetime):
            continue
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        else:
            timestamp = timestamp.astimezone(timezone.utc)
        if start_utc and timestamp < start_utc:
            continue
        if timestamp > end_utc:
            continue
        record = {
            "symbol": symbol,
            "timestamp": timestamp,
            "open": float(getattr(bar, "open", 0.0)),
            "high": float(getattr(bar, "high", 0.0)),
            "low": float(getattr(bar, "low", 0.0)),
            "close": float(getattr(bar, "close", 0.0)),
            "volume": float(getattr(bar, "volume", 0.0)),
        }
        for field in ("open", "high", "low", "close"):
            record[field] = context.apply(record[field]) or record[field]
        records.append(record)
    records.sort(key=lambda item: item["timestamp"])
    return records


def _duration_for_async(range_start: datetime, range_end: datetime) -> str:
    duration = _duration_from_bounds(range_start, range_end)
    if duration.endswith(" S"):
        return "1 D"
    return duration


def _expected_bar_count(start: datetime, end: datetime, interval: timedelta) -> int:
    if end <= start:
        return 0
    interval_seconds = max(interval.total_seconds(), 1.0)
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    if interval_seconds >= 86400:
        total_seconds = (end_utc - start_utc).total_seconds()
        return int(total_seconds // interval_seconds) + 1

    total = 0
    current = datetime(
        start_utc.year,
        start_utc.month,
        start_utc.day,
        tzinfo=timezone.utc,
    )
    while current <= end_utc:
        next_day = current + timedelta(days=1)
        if current.weekday() < 5:
            day_start = max(start_utc, current)
            day_end = min(end_utc, next_day)
            if day_end > day_start:
                seconds = (day_end - day_start).total_seconds()
                total += int(seconds // interval_seconds) + 1
        current = next_day
    return total


def _format_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _build_retry_command(
    args: argparse.Namespace,
    start: datetime,
    end: datetime,
) -> str:
    parts = [
        "python",
        "scripts/data/run_backfill.py",
    ]
    if args.service_url:
        parts.extend(["--service-url", args.service_url])
    elif args.direct_ib:
        parts.append("--direct-ib")

    parts.extend([
        "--symbol",
        args.symbol,
        "--timeframe",
        args.timeframe,
        "--start",
        _format_iso(start),
        "--end",
        _format_iso(end),
    ])
    if args.direct_ib:
        if args.ib_host:
            parts.extend(["--ib-host", args.ib_host])
        if args.ib_port:
            parts.extend(["--ib-port", str(args.ib_port)])
        if args.ib_client_id:
            parts.extend(["--ib-client-id", str(args.ib_client_id)])
        if args.ib_client_id_fallbacks:
            parts.extend(["--ib-client-id-fallbacks", args.ib_client_id_fallbacks])
        if args.ib_connect_timeout is not None:
            parts.extend(["--ib-connect-timeout", str(args.ib_connect_timeout)])
        if args.ib_historical_timeout is not None:
            parts.extend(["--ib-historical-timeout", str(args.ib_historical_timeout)])
        ib_contract_details_timeout = getattr(args, "ib_contract_details_timeout", None)
        if ib_contract_details_timeout is not None:
            parts.extend(["--ib-contract-details-timeout", str(ib_contract_details_timeout)])
        if args.ib_read_only:
            parts.append("--ib-read-only")
        if args.ib_account:
            parts.extend(["--ib-account", args.ib_account])
        if args.ib_sec_type:
            parts.extend(["--ib-sec-type", args.ib_sec_type])
        if args.ib_exchange:
            parts.extend(["--ib-exchange", args.ib_exchange])
        if args.ib_primary_exchange:
            parts.extend(["--ib-primary-exchange", args.ib_primary_exchange])
        if args.ib_currency:
            parts.extend(["--ib-currency", args.ib_currency])
        if args.ib_local_symbol:
            parts.extend(["--ib-local-symbol", args.ib_local_symbol])
        if args.ib_trading_class:
            parts.extend(["--ib-trading-class", args.ib_trading_class])
        if args.ib_expiry:
            parts.extend(["--ib-expiry", args.ib_expiry])
        if args.ib_retry_exchange:
            parts.extend(["--ib-retry-exchange", args.ib_retry_exchange])
        if args.ib_retry_primary_exchange:
            parts.extend(["--ib-retry-primary-exchange", args.ib_retry_primary_exchange])
        if args.ib_retry_local_symbol:
            parts.extend(["--ib-retry-local-symbol", args.ib_retry_local_symbol])
        if args.ib_retry_trading_class:
            parts.extend(["--ib-retry-trading-class", args.ib_retry_trading_class])
        if args.ib_retry_expiry:
            parts.extend(["--ib-retry-expiry", args.ib_retry_expiry])
        if args.ib_what_to_show:
            parts.extend(["--ib-what-to-show", args.ib_what_to_show])
        if args.ib_retry_attempts:
            parts.extend(["--ib-retry-attempts", str(args.ib_retry_attempts)])
        if args.ib_retry_delay is not None:
            parts.extend(["--ib-retry-delay", str(args.ib_retry_delay)])
        if args.ib_retry_backoff is not None:
            parts.extend(["--ib-retry-backoff", str(args.ib_retry_backoff)])
        if args.ib_request_pause is not None:
            parts.extend(["--ib-request-pause", str(args.ib_request_pause)])
        if args.ib_sub_span_days is not None:
            parts.extend(["--ib-sub-span-days", str(args.ib_sub_span_days)])
    if args.skip_catalog_refresh:
        parts.append("--skip-catalog-refresh")
    return " ".join(shlex.quote(part) for part in parts)


def _normalise_symbol_component(symbol: str) -> str:
    text = symbol.strip()
    if not text:
        return text
    return text.replace("/", "_")


def _parse_cached_range(stem: str) -> tuple[datetime | None, datetime | None]:
    parts = stem.split("-")
    if len(parts) < 2:
        return None, None
    try:
        start = datetime.strptime(parts[0], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        end = datetime.strptime(parts[1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None, None
    return start, end


def _cached_bar_count(
    base_path: Path,
    timeframe: str,
    symbol: str,
    start: datetime,
    end: datetime,
) -> int | None:
    dataset_dir = base_path / timeframe / _normalise_symbol_component(symbol)
    legacy_dir = base_path / timeframe / f"symbol={_normalise_symbol_component(symbol)}"
    if not dataset_dir.exists() and legacy_dir.exists():
        dataset_dir = legacy_dir
    if not dataset_dir.exists():
        return 0
    try:
        import pyarrow.parquet as pq  # type: ignore
    except Exception:
        return None

    total = 0
    for file_path in dataset_dir.rglob("*.parquet"):
        if not file_path.is_file():
            continue
        file_start, file_end = _parse_cached_range(file_path.stem)
        if file_start is None or file_end is None:
            try:
                parquet_file = pq.ParquetFile(file_path)
                metadata = parquet_file.metadata
                if metadata is None:
                    continue
                try:
                    ts_index = parquet_file.schema.get_field_index("timestamp")
                except Exception:
                    ts_index = -1
                if ts_index < 0:
                    continue
                min_ts = None
                max_ts = None
                for row_group in range(metadata.num_row_groups):
                    column = metadata.row_group(row_group).column(ts_index)
                    stats = column.statistics
                    if stats is None:
                        continue
                    group_min = stats.min
                    group_max = stats.max
                    if group_min is not None:
                        min_ts = group_min if min_ts is None else min(min_ts, group_min)
                    if group_max is not None:
                        max_ts = group_max if max_ts is None else max(max_ts, group_max)
                if min_ts is None or max_ts is None:
                    continue
                file_start = min_ts
                file_end = max_ts
            except Exception:
                continue
        if file_end < start or file_start > end:
            continue
        try:
            table = pq.read_table(
                file_path,
                columns=["timestamp"],
                filters=[("timestamp", ">=", start), ("timestamp", "<=", end)],
            )
            total += table.num_rows
        except Exception:
            continue
    return total


def _expected_daily_bar_timestamps(start: datetime, end: datetime) -> list[datetime]:
    """Return expected daily-bar boundaries for the selected New York date range.

    Daily futures cache entries are timestamped at the New York trading-date
    boundary (04:00Z or 05:00Z depending on daylight saving time).  A raw
    record count cannot prove coverage because it can hide holes between two
    otherwise populated dates.
    """

    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    current = start_utc.astimezone(_NEW_YORK).date()
    final = end_utc.astimezone(_NEW_YORK).date()
    expected: list[datetime] = []
    while current <= final:
        if is_us_equity_trading_day(current):
            boundary = datetime.combine(current, time.min, tzinfo=_NEW_YORK).astimezone(timezone.utc)
            if start_utc <= boundary <= end_utc:
                expected.append(boundary)
        current += timedelta(days=1)
    return expected


async def _missing_cached_daily_ranges(
    provider: HistoricalDataProvider,
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    """Return exact daily trading-date ranges absent from the local cache."""

    if timeframe.strip().lower() != "bar_1d":
        return []
    try:
        records = await provider.fetch_bars(symbol, timeframe, start=start, end=end)
    except Exception:
        records = []
    actual = {
        value.astimezone(timezone.utc)
        for item in records
        for value in [item.get("timestamp")]
        if isinstance(value, datetime)
    }
    missing: list[tuple[datetime, datetime]] = []
    for expected in _expected_daily_bar_timestamps(start, end):
        if expected not in actual:
            next_boundary = (expected.astimezone(_NEW_YORK).date() + timedelta(days=1))
            range_end = datetime.combine(next_boundary, time.min, tzinfo=_NEW_YORK).astimezone(timezone.utc)
            missing.append((expected, range_end - timedelta(microseconds=1)))
    return missing


def _mutate_contract_for_retry(
    contract: Any,
    *,
    exchange: str | None = None,
    primary_exchange: str | None = None,
    local_symbol: str | None = None,
    trading_class: str | None = None,
    expiry: str | None = None,
) -> Any:
    updated = copy.copy(contract)
    if exchange is not None:
        setattr(updated, "exchange", exchange)
    if primary_exchange is not None:
        setattr(updated, "primaryExchange", primary_exchange)
    if local_symbol is not None:
        setattr(updated, "localSymbol", local_symbol)
    if trading_class is not None:
        setattr(updated, "tradingClass", trading_class)
    if expiry is not None:
        setattr(updated, "lastTradeDateOrContractMonth", expiry)
    return updated


async def run_backfill(
    args: argparse.Namespace,
    start: datetime,
    end: datetime,
    interval: timedelta,
) -> bool:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cache_skip_ratio = min(max(float(args.skip_cache_min_ratio), 0.0), 1.0)
    skip_catalog_refresh = bool(args.skip_catalog_refresh)
    catalog = None if skip_catalog_refresh else MarketDataCatalog(base_path=args.output_dir)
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

    client: MarketDataServiceClient | None = None
    client = MarketDataServiceClient(args.service_url, timeout=timeout)
    ib_client: IBAsyncClient | None = None
    qualified_contract: Any | None = None
    qualified_contract_key: tuple[Any, ...] | None = None
    contract_factory: IBContractFactory | None = None
    normalizer: PriceNormalizer | None = None
    bar_what_to_show = "TRADES"
    bar_use_rth = False
    configured_contract_details_timeout = getattr(args, "ib_contract_details_timeout", None)
    contract_details_timeout = max(
        1.0,
        float(
            configured_contract_details_timeout
            if configured_contract_details_timeout is not None
            else 30.0
        ),
    )
    if args.direct_ib:
        if not args.ib_verbose:
            for name in ("ib_async", "ib_async.wrapper", "ib_async.client"):
                logging.getLogger(name).setLevel(logging.WARNING)
        ib_settings = _resolve_ib_settings(args)
        ib_client = IBAsyncClient(ib_settings)
        await ib_client.connect()
        contract_factory = _load_contract_factory()
        md_settings = load_market_data_settings()
        normalizer = PriceNormalizer(rules=md_settings.price_normalization_rules)
        bar_what_to_show = md_settings.default_bar_what_to_show
        bar_use_rth = md_settings.default_bar_use_rth
        if args.ib_what_to_show:
            bar_what_to_show = args.ib_what_to_show

    max_span_days = args.max_span_days
    if _is_index_future_symbol(args.symbol) and interval <= timedelta(minutes=1):
        max_span_days = min(max_span_days, ONE_MONTH.days)

    if _is_index_future_symbol(args.symbol):
        chunk_iterator = iter_future_chunk_ranges(
            start,
            end,
            interval,
            max_bars=args.max_bars_per_request,
            max_span=timedelta(days=max_span_days),
        )
    else:
        chunk_iterator = iter_chunk_ranges(
            start,
            end,
            interval,
            max_bars=args.max_bars_per_request,
            max_span=timedelta(days=max_span_days),
        )

    chunk_ranges = list(chunk_iterator)
    total_chunks = len(chunk_ranges)

    had_empty_result = False
    chunk_summaries: list[dict[str, object]] = []
    missing_recommendations: list[str] = []
    try:
        for index, (chunk_start, chunk_end) in enumerate(chunk_ranges, start=1):
            print(
                "Processing chunk"
                f" {index}/{total_chunks}: {chunk_start.isoformat()} -> {chunk_end.isoformat()}"
            )

            target_bars = _expected_bar_count(chunk_start, chunk_end, interval)
            cached_bars = _cached_bar_count(
                Path(args.output_dir),
                args.timeframe,
                args.symbol,
                chunk_start,
                chunk_end,
            )
            cached_daily_gaps = await _missing_cached_daily_ranges(
                provider,
                symbol=args.symbol,
                timeframe=args.timeframe,
                start=chunk_start,
                end=chunk_end,
            )
            if (
                args.skip_if_cached
                and cached_bars is not None
                and cached_bars >= int(target_bars * cache_skip_ratio)
                and not cached_daily_gaps
            ):
                chunk_summaries.append(
                    {
                        "index": index,
                        "start": chunk_start,
                        "end": chunk_end,
                        "target_bars": target_bars,
                        "actual_bars": 0,
                        "cached_bars": cached_bars,
                        "status": "SKIPPED",
                    }
                )
                print(
                    "Skipping chunk due to cached coverage:"
                    f" cached_bars={cached_bars} target_bars={target_bars}"
                )
                continue
            if cached_daily_gaps:
                print(
                    "Cached daily coverage has missing trading dates; refetching chunk: "
                    + ", ".join(start.isoformat() for start, _end in cached_daily_gaps)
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
                    if args.direct_ib:
                        assert ib_client is not None
                        assert contract_factory is not None
                        assert normalizer is not None

                        async def _runner(target: Any) -> dict[str, Any]:
                            nonlocal qualified_contract
                            nonlocal qualified_contract_key
                            end_utc = target.end.astimezone(timezone.utc)
                            contract, sec_type = _build_contract(
                                contract_factory,
                                symbol=target.symbol,
                                end_utc=end_utc,
                                sec_type=args.ib_sec_type,
                                exchange=args.ib_exchange,
                                currency=args.ib_currency,
                                local_symbol=args.ib_local_symbol,
                                primary_exchange=args.ib_primary_exchange,
                                trading_class=args.ib_trading_class,
                                expiry=(
                                    args.ib_expiry
                                    or (
                                        _nearest_index_future_contract_month(end_utc)
                                        if _is_index_future_symbol(target.symbol)
                                        else None
                                    )
                                ),
                            )
                            await manager.append_log(
                                target.id,
                                f"Resolved IB contract: {_contract_debug_snapshot(contract)}",
                            )

                            contract_key = (
                                getattr(contract, "symbol", None),
                                getattr(contract, "secType", None),
                                getattr(contract, "exchange", None),
                                getattr(contract, "primaryExchange", None),
                                getattr(contract, "currency", None),
                                getattr(contract, "localSymbol", None),
                                getattr(contract, "tradingClass", None),
                                getattr(contract, "lastTradeDateOrContractMonth", None),
                            )
                            if qualified_contract is None or qualified_contract_key != contract_key:
                                candidates = _build_contract_qualification_candidates(contract)
                                details = None
                                for index, candidate in enumerate(candidates):
                                    try:
                                        await manager.append_log(
                                            target.id,
                                            "Requesting IB contract details "
                                            f"(candidate {index + 1}/{len(candidates)}, "
                                            f"timeout={contract_details_timeout:.1f}s): "
                                            f"{_contract_debug_snapshot(candidate)}",
                                        )
                                        details = await asyncio.wait_for(
                                            ib_client._execute_with_reconnect_async(  # type: ignore[attr-defined]
                                                lambda ib, _c=candidate: ib.reqContractDetailsAsync(_c)
                                            ),
                                            timeout=contract_details_timeout,
                                        )
                                    except asyncio.TimeoutError:
                                        await manager.append_log(
                                            target.id,
                                            "IB contract details request timed out "
                                            f"after {contract_details_timeout:.1f}s "
                                            f"(candidate {index + 1}/{len(candidates)})",
                                        )
                                        details = None
                                    if details:
                                        if index > 0:
                                            await manager.append_log(
                                                target.id,
                                                "Qualified IB contract using fallback "
                                                f"{index}/{len(candidates) - 1}: "
                                                f"{_contract_debug_snapshot(candidate)}",
                                            )
                                        qualified_contract = details[0].contract
                                        qualified_contract_key = contract_key
                                        await manager.append_log(
                                            target.id,
                                            f"Qualified IB contract: {_contract_debug_snapshot(qualified_contract)}",
                                        )
                                        break
                                if not details:
                                    preview = ", ".join(
                                        str(_contract_debug_snapshot(candidate))
                                        for candidate in candidates[:6]
                                    )
                                    if len(candidates) > 6:
                                        preview += ", ..."
                                    raise RuntimeError(
                                        "No contract details returned for historical request "
                                        f"(attempted {len(candidates)} candidates: {preview})"
                                    )

                            bar_size = _timeframe_to_ib_bar_size(target.data_type)
                            start_utc = target.start.astimezone(timezone.utc)

                            async def _fetch_range(
                                range_start: datetime,
                                range_end: datetime,
                            ) -> list[dict[str, Any]]:
                                duration = _duration_for_async(
                                    range_start, range_end
                                )
                                retry_attempts = max(1, args.ib_retry_attempts)
                                retry_delay = max(0.0, args.ib_retry_delay)
                                retry_backoff = max(1.0, args.ib_retry_backoff)
                                request_pause = max(0.0, args.ib_request_pause)
                                for attempt in range(1, retry_attempts + 1):
                                    try:
                                        bars = await ib_client.get_historical_data(
                                            qualified_contract,
                                            end_datetime=range_end,
                                            duration=duration,
                                            bar_size=bar_size,
                                            what_to_show=bar_what_to_show,
                                            use_rth=bar_use_rth,
                                        )
                                        if not bars and args.ib_retry_exchange:
                                            retry_local_symbol = args.ib_retry_local_symbol
                                            retry_trading_class = args.ib_retry_trading_class
                                            if retry_local_symbol is None:
                                                retry_local_symbol = ""
                                            if retry_trading_class is None:
                                                retry_trading_class = ""
                                            retry_contract = _mutate_contract_for_retry(
                                                qualified_contract,
                                                exchange=args.ib_retry_exchange,
                                                primary_exchange=args.ib_retry_primary_exchange,
                                                local_symbol=retry_local_symbol,
                                                trading_class=retry_trading_class,
                                                expiry=args.ib_retry_expiry,
                                            )
                                            await manager.append_log(
                                                target.id,
                                                "Requesting IB fallback contract details "
                                                f"(timeout={contract_details_timeout:.1f}s): "
                                                f"{_contract_debug_snapshot(retry_contract)}",
                                            )
                                            try:
                                                retry_details = await asyncio.wait_for(
                                                    ib_client._execute_with_reconnect_async(  # type: ignore[attr-defined]
                                                        lambda ib: ib.reqContractDetailsAsync(
                                                            retry_contract
                                                        )
                                                    ),
                                                    timeout=contract_details_timeout,
                                                )
                                            except asyncio.TimeoutError:
                                                await manager.append_log(
                                                    target.id,
                                                    "IB fallback contract details request timed out "
                                                    f"after {contract_details_timeout:.1f}s",
                                                )
                                                retry_details = None
                                            if retry_details:
                                                retry_contract = retry_details[0].contract
                                                await manager.append_log(
                                                    target.id,
                                                    "Retrying IB historical request with fallback contract "
                                                    f"{_contract_debug_snapshot(retry_contract)}",
                                                )
                                                bars = await ib_client.get_historical_data(
                                                    retry_contract,
                                                    end_datetime=range_end,
                                                    duration=duration,
                                                    bar_size=bar_size,
                                                    what_to_show=bar_what_to_show,
                                                    use_rth=bar_use_rth,
                                                )
                                        if bars:
                                            if request_pause > 0:
                                                await asyncio.sleep(request_pause)
                                            return _normalize_bar_records(
                                                bars,
                                                symbol=target.symbol,
                                                sec_type=sec_type,
                                                start_utc=range_start,
                                                end_utc=range_end,
                                                normalizer=normalizer,
                                            )
                                        await manager.append_log(
                                            target.id,
                                            "Direct IB request returned no bars on "
                                            f"attempt {attempt}/{retry_attempts}",
                                        )
                                    except Exception as exc:
                                        await manager.append_log(
                                            target.id,
                                            "Direct IB request failed on "
                                            f"attempt {attempt}/{retry_attempts}: {exc}",
                                        )
                                    if request_pause > 0:
                                        await asyncio.sleep(request_pause)
                                    if attempt < retry_attempts and retry_delay > 0:
                                        delay = retry_delay * (retry_backoff ** (attempt - 1))
                                        await manager.append_log(
                                            target.id,
                                            "Retrying direct IB request in "
                                            f"{delay:.1f}s (attempt {attempt + 1}/{retry_attempts})",
                                        )
                                        await asyncio.sleep(delay)
                                return []

                            records = await _fetch_range(start_utc, end_utc)
                            if not records:
                                # IB can time out or cancel large 1m requests. Retry with smaller windows.
                                if interval <= timedelta(minutes=1):
                                    sub_span_days = args.ib_sub_span_days
                                else:
                                    sub_span_days = max(args.ib_sub_span_days, 30)
                                sub_ranges = list(
                                    iter_chunk_ranges(
                                        start_utc,
                                        end_utc,
                                        interval,
                                        max_bars=args.max_bars_per_request,
                                        max_span=timedelta(days=sub_span_days),
                                    )
                                )
                                if len(sub_ranges) > 1:
                                    await manager.append_log(
                                        target.id,
                                        f"Retrying with smaller chunks (max {sub_span_days}d) after empty response",
                                    )
                                for sub_start, sub_end in sub_ranges:
                                    if sub_start >= sub_end:
                                        continue
                                    sub_records = await _fetch_range(sub_start, sub_end)
                                    await manager.append_log(
                                        target.id,
                                        f"Subrange {sub_start.isoformat()} -> {sub_end.isoformat()} "
                                        f"returned {len(sub_records)} bars",
                                    )
                                    records.extend(sub_records)
                                    if args.chunk_delay > 0:
                                        await asyncio.sleep(args.chunk_delay)
                            records.sort(key=lambda item: item["timestamp"])
                            await manager.append_log(
                                target.id,
                                f"Direct IB request produced {len(records)} bars for "
                                f"{target.symbol} {target.data_type} "
                                f"{start_utc.isoformat()} -> {end_utc.isoformat()}",
                            )
                            if not records:
                                await manager.append_log(
                                    target.id,
                                    "Direct IB request returned no bars",
                                )
                                raise RuntimeError(
                                    "IB returned no bars for requested historical range "
                                    f"{start_utc.isoformat()} -> {end_utc.isoformat()} "
                                    f"({target.symbol} {target.data_type}, "
                                    f"contract={_contract_debug_snapshot(qualified_contract)})"
                                )
                            file_path = await provider.cache_bars(
                                target.symbol,
                                records,
                                timeframe=target.data_type,
                            )
                            return {
                                "file_path": str(file_path),
                                "record_count": len(records),
                                "timeframe": target.data_type,
                                "source_start": records[0]["timestamp"].isoformat(),
                                "source_end": records[-1]["timestamp"].isoformat(),
                            }

                        job = await manager.run_backfill_job(job.id, runner=_runner)
                    else:
                        assert client is not None
                        job = await manager.run_backfill_job_with_service(
                            job.id,
                            client=client,
                            storage=provider,
                        )

                    missing_daily_ranges = await _missing_cached_daily_ranges(
                        provider,
                        symbol=args.symbol,
                        timeframe=args.timeframe,
                        start=chunk_start,
                        end=chunk_end,
                    )
                    if missing_daily_ranges:
                        await manager.append_log(
                            job.id,
                            "Daily coverage incomplete after chunk fetch; retrying exact missing ranges: "
                            + ", ".join(start.isoformat() for start, _end in missing_daily_ranges),
                        )
                    for missing_start, missing_end in missing_daily_ranges:
                        repair_job = await manager.enqueue_backfill(
                            args.symbol,
                            args.timeframe,
                            start=missing_start,
                            end=missing_end,
                        )
                        print(
                            "Retrying missing daily range: "
                            f"{missing_start.isoformat()} -> {missing_end.isoformat()}"
                        )
                        if args.direct_ib:
                            repair_job = await manager.run_backfill_job(repair_job.id, runner=_runner)
                        else:
                            assert client is not None
                            repair_job = await manager.run_backfill_job_with_service(
                                repair_job.id,
                                client=client,
                                storage=provider,
                            )
                        if str(repair_job.status).lower() != "completed":
                            raise RuntimeError(
                                "Backfill retry failed for missing daily range "
                                f"{missing_start.isoformat()} -> {missing_end.isoformat()}"
                            )
                    remaining_daily_ranges = await _missing_cached_daily_ranges(
                        provider,
                        symbol=args.symbol,
                        timeframe=args.timeframe,
                        start=chunk_start,
                        end=chunk_end,
                    )
                    if remaining_daily_ranges:
                        raise RuntimeError(
                            "Backfill completed without full daily coverage: "
                            + ", ".join(start.isoformat() for start, _end in remaining_daily_ranges)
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

                # Summarize chunk outcome
                record_count = int(job.metadata.get("record_count", 0) or 0)
                if record_count == 0:
                    status_label = "FAILED"
                    missing_recommendations.append(
                        _build_retry_command(args, chunk_start, chunk_end)
                    )
                else:
                    status_label = "SUCCESS"
                chunk_summaries.append(
                    {
                        "index": index,
                        "start": chunk_start,
                        "end": chunk_end,
                        "target_bars": target_bars,
                        "actual_bars": record_count,
                        "cached_bars": cached_bars,
                        "status": status_label,
                    }
                )

                # Check for empty results which indicate backfill failure (suppression or no data)
                if record_count == 0:
                    had_empty_result = True
                    print(
                        f"ERROR: Backfill job {job.id} returned 0 records. "
                        "This usually means the data source returned no bars for the requested range."
                    )
                    print(
                        "Aborting remaining chunks so you can adjust the range, contract, or data source."
                    )
                    break

            if job.logs:
                print("Job logs:")
                for entry in job.logs:
                    print(f"  - {entry}")

            if index < total_chunks:
                print(f"Waiting {args.chunk_delay:.2f} seconds before the next chunk...")
                await asyncio.sleep(args.chunk_delay)
    finally:
        if client is not None:
            await client.aclose()
        if ib_client is not None:
            with suppress(Exception):
                await ib_client.disconnect(reason="backfill_complete")

    if chunk_summaries:
        print("\nBackfill summary:")
        for summary in chunk_summaries:
            print(
                "  "
                f"chunk {summary['index']}/{total_chunks}: "
                f"{summary['start'].isoformat()} -> {summary['end'].isoformat()} "
                f"target_bars={summary['target_bars']} "
                f"actual_bars={summary['actual_bars']} "
                f"cached_bars={summary['cached_bars']} "
                f"status={summary['status']}"
            )
        failed = sum(1 for summary in chunk_summaries if summary["status"] == "FAILED")
        partial = sum(1 for summary in chunk_summaries if summary["status"] == "PARTIAL")
        status_line = "SUCCESS"
        if failed:
            status_line = "FAILED"
        elif partial:
            status_line = "PARTIAL"
        print(f"Backfill result: {status_line} (failed={failed}, partial={partial})")
    if missing_recommendations:
        print("\nRecommended retry commands:")
        for command in dict.fromkeys(missing_recommendations):
            print(f"  {command}")

    if had_empty_result:
        raise RuntimeError("Backfill returned 0 records for at least one chunk")
    return True


def main() -> None:
    # Load environment variables for defaults
    env_map: dict[str, str] = {}
    env_path = ROOT_DIR / ".env"
    if env_path.exists():
        env_map.update(load_env_file(env_path))
    broker_runner_path = ROOT_DIR / "config" / "broker_runner_service.env"
    if broker_runner_path.exists():
        env_map.update(load_env_file(broker_runner_path))
    else:
        broker_runner_example_path = ROOT_DIR / "config" / "broker_runner_service.env.example"
        if broker_runner_example_path.exists():
            env_map.update(load_env_file(broker_runner_example_path))
    fallback_path = ROOT_DIR / "config" / "market_data_service.env"
    if fallback_path.exists():
        env_map.update(load_env_file(fallback_path))

    # Resolve defaults
    if any(key.startswith("BROKER_RUNNER_IB_") for key in env_map):
        default_ib_settings = IBGatewaySettings.from_env(
            prefix="BROKER_RUNNER_IB_",
            env={**env_map, **os.environ},
        )
    else:
        default_ib_settings = IBGatewaySettings.from_env(env={**env_map, **os.environ})
    def_ib_host = default_ib_settings.host
    def_ib_port = default_ib_settings.port
    def_service_url = env_map.get("MARKET_DATA_SERVICE_URL")
    if not def_service_url:
        reg_host = env_map.get("MARKET_DATA_SERVICE_REGISTRY_HOST", "127.0.0.1")
        reg_port = env_map.get("MARKET_DATA_SERVICE_REGISTRY_PORT", "8102")
        def_service_url = f"http://{reg_host}:{reg_port}"

    parser = argparse.ArgumentParser(description="Run a market-data backfill locally.")
    mode_group = parser.add_mutually_exclusive_group(required=False)
    mode_group.add_argument(
        "--service-url",
        nargs="?",
        const=def_service_url,
        default=None,
        help="Market data service base URL (default: from .env).",
    )
    mode_group.add_argument(
        "--direct-ib",
        action="store_true",
        help="Fetch historical bars directly from IB using a dedicated client id (default mode).",
    )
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
        default=180.0,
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
        default=5,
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
    parser.add_argument(
        "--skip-if-cached",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip a chunk when cached bars already cover the target range.",
    )
    parser.add_argument(
        "--skip-cache-min-ratio",
        type=float,
        default=0.98,
        help="Minimum cached/target ratio required to skip a chunk.",
    )
    parser.add_argument(
        "--skip-catalog-refresh",
        action="store_true",
        help="Skip catalog refresh after each chunk (avoids long filesystem scans).",
    )
    parser.add_argument(
        "--ib-host",
        default=def_ib_host,
        help="IB gateway host for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-port",
        type=int,
        default=def_ib_port,
        help="IB gateway port for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-client-id",
        type=int,
        help="IB client id for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-client-id-fallbacks",
        help="Comma-separated IB client id fallbacks for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-connect-timeout",
        type=float,
        help="IB connect timeout in seconds for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-historical-timeout",
        type=float,
        help="IB historical request timeout in seconds for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-contract-details-timeout",
        type=float,
        default=30.0,
        help="IB contract details request timeout in seconds for direct IB backfill.",
    )
    parser.add_argument(
        "--ib-retry-attempts",
        type=int,
        default=3,
        help="Number of retry attempts for direct IB historical requests.",
    )
    parser.add_argument(
        "--ib-retry-delay",
        type=float,
        default=10.0,
        help="Initial retry delay in seconds for direct IB historical requests.",
    )
    parser.add_argument(
        "--ib-retry-backoff",
        type=float,
        default=2.0,
        help="Backoff multiplier for direct IB retry delays.",
    )
    parser.add_argument(
        "--ib-request-pause",
        type=float,
        default=10.0,
        help="Pause in seconds after each direct IB historical request.",
    )
    parser.add_argument(
        "--ib-sub-span-days",
        type=int,
        default=7,
        help="Max days per sub-range when splitting large direct IB requests.",
    )
    parser.add_argument(
        "--ib-read-only",
        action="store_true",
        help="Connect to IB in read-only mode for direct IB backfill.",
    )
    parser.add_argument("--ib-account", help="IB account for direct IB backfill.")
    parser.add_argument(
        "--ib-verbose",
        action="store_true",
        help="Enable verbose IB gateway logs during direct IB backfill.",
    )
    parser.add_argument("--ib-sec-type", help="Override IB contract secType (e.g. FUT).")
    parser.add_argument("--ib-exchange", help="Override IB contract exchange (e.g. CME).")
    parser.add_argument("--ib-primary-exchange", help="Override IB primaryExchange.")
    parser.add_argument("--ib-currency", help="Override IB contract currency (e.g. USD).")
    parser.add_argument("--ib-local-symbol", help="Override IB localSymbol (e.g. MNQH5).")
    parser.add_argument("--ib-trading-class", help="Override IB tradingClass (e.g. MNQ).")
    parser.add_argument(
        "--ib-expiry",
        help="Override IB lastTradeDateOrContractMonth (YYYYMM or YYYYMMDD).",
    )
    parser.add_argument(
        "--ib-retry-exchange",
        help="Fallback exchange to retry when IB returns no bars (e.g. GLOBEX).",
    )
    parser.add_argument(
        "--ib-retry-primary-exchange",
        help="Fallback primaryExchange for retry contract.",
    )
    parser.add_argument(
        "--ib-retry-local-symbol",
        help="Fallback localSymbol for retry contract.",
    )
    parser.add_argument(
        "--ib-retry-trading-class",
        help="Fallback tradingClass for retry contract.",
    )
    parser.add_argument(
        "--ib-retry-expiry",
        help="Fallback lastTradeDateOrContractMonth for retry contract.",
    )
    parser.add_argument(
        "--ib-what-to-show",
        help="Override IB whatToShow (e.g. MIDPOINT, TRADES).",
    )
    args = parser.parse_args()

    if not args.service_url and not args.direct_ib:
        print("No mode specified, defaulting to direct IB backfill.")
        args.direct_ib = True

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")
    if args.chunk_delay < 0:
        parser.error("--chunk-delay must be non-negative")
    if args.ib_retry_attempts <= 0:
        parser.error("--ib-retry-attempts must be positive")
    if args.ib_contract_details_timeout <= 0:
        parser.error("--ib-contract-details-timeout must be positive")
    if args.ib_retry_delay < 0:
        parser.error("--ib-retry-delay must be non-negative")
    if args.ib_retry_backoff < 1:
        parser.error("--ib-retry-backoff must be at least 1")
    if args.ib_request_pause < 0:
        parser.error("--ib-request-pause must be non-negative")
    if args.ib_sub_span_days <= 0:
        parser.error("--ib-sub-span-days must be positive")
    if args.skip_cache_min_ratio <= 0:
        parser.error("--skip-cache-min-ratio must be positive")

    timeframes = [t.strip() for t in args.timeframe.split(",") if t.strip()]
    if not timeframes:
        parser.error("No valid timeframe provided")

    failed_timeframes: list[str] = []
    for tf in timeframes:
        args.timeframe = tf
        print(f"\n=== Processing timeframe: {tf} ===")
        try:
            interval = _parse_timeframe_interval(args.timeframe)
        except ValueError as exc:
            print(f"Error parsing timeframe {tf}: {exc}")
            failed_timeframes.append(tf)
            continue

        current_start = start
        try:
            asyncio.run(run_backfill(args, current_start, end, interval))
        except Exception as exc:
            print(f"Failed to backfill {tf}: {exc}")
            failed_timeframes.append(tf)

    if failed_timeframes:
        print(f"Backfill script failed for timeframe(s): {', '.join(failed_timeframes)}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
