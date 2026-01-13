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
import copy
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import sys
from pathlib import Path
import httpx
import os

# Ensure project root is on sys.path so `src.*` imports work when running directly
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts._env_shared import ROOT_DIR, load_env_file
from src.ib.client import IBAsyncClient
from src.ib.config import IBGatewaySettings, _parse_client_id_fallbacks
from src.ib.contract_builder import ContractDefaults, ContractParams, IBContractFactory
from src.market_data.config import load_market_data_settings
from src.market_data.history_chunks import (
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
    _format_ib_timestamp,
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


def _resolve_ib_settings(args: argparse.Namespace) -> IBGatewaySettings:
    env_map: dict[str, str] = {}
    env_path = ROOT_DIR / ".env"
    if env_path.exists():
        env_map.update(load_env_file(env_path))
    else:
        fallback_path = ROOT_DIR / "config" / "market_data_service.env"
        if fallback_path.exists():
            env_map.update(load_env_file(fallback_path))
        else:
            example_path = ROOT_DIR / ".env.example"
            if example_path.exists():
                env_map.update(load_env_file(example_path))
    env_map.update(os.environ)
    settings = IBGatewaySettings.from_env(env=env_map)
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
        env_id = os.getenv("IB_BACKFILL_CLIENT_ID")
        if env_id:
            try:
                client_id = int(env_id)
            except ValueError:
                client_id = None
    if client_id is None:
        env_id = os.getenv("IB_CLIENT_ID")
        if env_id:
            try:
                client_id = int(env_id) + 1
            except ValueError:
                client_id = None
    if client_id is None:
        client_id = 101
    settings.client_id = client_id

    fallback_value = args.ib_client_id_fallbacks
    if not fallback_value:
        fallback_value = os.getenv("IB_BACKFILL_CLIENT_ID_FALLBACKS")
    if fallback_value:
        settings.client_id_fallbacks = _parse_client_id_fallbacks(fallback_value)
    else:
        settings.client_id_fallbacks = tuple(range(client_id + 1, client_id + 6))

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


def _duration_for_async(range_start: datetime, range_end: datetime, override: str | None) -> str:
    if override:
        return override
    duration = _duration_from_bounds(range_start, range_end)
    if duration.endswith(" S"):
        return "1 D"
    return duration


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
    ib_client: IBAsyncClient | None = None
    qualified_contract: Any | None = None
    contract_factory: IBContractFactory | None = None
    normalizer: PriceNormalizer | None = None
    bar_what_to_show = "TRADES"
    bar_use_rth = False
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
                    if args.direct_ib:
                        assert ib_client is not None
                        assert contract_factory is not None
                        assert normalizer is not None

                        async def _runner(target: Any) -> dict[str, Any]:
                            nonlocal qualified_contract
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
                                expiry=args.ib_expiry,
                            )
                            await manager.append_log(
                                target.id,
                                f"Resolved IB contract: {_contract_debug_snapshot(contract)}",
                            )

                            if qualified_contract is None:
                                details = await ib_client._execute_with_reconnect_async(  # type: ignore[attr-defined]
                                    lambda ib: ib.reqContractDetailsAsync(contract)
                                )
                                if not details:
                                    raise RuntimeError(
                                        "No contract details returned for historical request"
                                    )
                                qualified_contract = details[0].contract
                                await manager.append_log(
                                    target.id,
                                    f"Qualified IB contract: {_contract_debug_snapshot(qualified_contract)}",
                                )

                            bar_size = _timeframe_to_ib_bar_size(target.data_type)
                            start_utc = target.start.astimezone(timezone.utc)

                            async def _fetch_range(
                                range_start: datetime,
                                range_end: datetime,
                            ) -> list[dict[str, Any]]:
                                duration = _duration_for_async(
                                    range_start, range_end, args.ib_duration
                                )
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
                                        retry_contract = _mutate_contract_for_retry(
                                            qualified_contract,
                                            exchange=args.ib_retry_exchange,
                                            primary_exchange=args.ib_retry_primary_exchange,
                                            local_symbol=args.ib_retry_local_symbol,
                                            trading_class=args.ib_retry_trading_class,
                                            expiry=args.ib_retry_expiry,
                                        )
                                        retry_details = await ib_client._execute_with_reconnect_async(  # type: ignore[attr-defined]
                                            lambda ib: ib.reqContractDetailsAsync(retry_contract)
                                        )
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
                                except Exception as exc:
                                    await manager.append_log(
                                        target.id,
                                        f"Direct IB request failed: {exc}",
                                    )
                                    return []
                                return _normalize_bar_records(
                                    bars,
                                    symbol=target.symbol,
                                    sec_type=sec_type,
                                    start_utc=range_start,
                                    end_utc=range_end,
                                    normalizer=normalizer,
                                )

                            records = await _fetch_range(start_utc, end_utc)
                            if not records:
                                # IB can time out or cancel large 1m requests. Retry with smaller windows.
                                sub_span_days = 7 if interval <= timedelta(minutes=1) else 30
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
                                    records.extend(sub_records)
                                    if args.chunk_delay > 0:
                                        await asyncio.sleep(args.chunk_delay)
                            records.sort(key=lambda item: item["timestamp"])
                            if not records:
                                await manager.append_log(
                                    target.id,
                                    "Direct IB request returned no bars",
                                )
                                return {
                                    "file_path": None,
                                    "record_count": 0,
                                    "timeframe": target.data_type,
                                    "source_start": target.start.isoformat(),
                                    "source_end": target.end.isoformat(),
                                }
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
                
                # Check for empty results which indicate backfill failure (suppression or no data)
                record_count = job.metadata.get("record_count", 0)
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
        await client.aclose()
        if ib_client is not None:
            await ib_client.disconnect(reason="backfill_complete")

    if had_empty_result:
        raise RuntimeError("Backfill returned 0 records for at least one chunk")
    return True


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
    parser.add_argument(
        "--direct-ib",
        action="store_true",
        help="Fetch historical bars directly from IB using a dedicated client id.",
    )
    parser.add_argument("--ib-host", help="IB gateway host for direct IB backfill.")
    parser.add_argument("--ib-port", type=int, help="IB gateway port for direct IB backfill.")
    parser.add_argument("--ib-client-id", type=int, help="IB client id for direct IB backfill.")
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
        "--ib-duration",
        help="Override IB durationStr for direct IB requests (e.g. '10 D').",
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

    start = parse_timestamp(args.start)
    end = parse_timestamp(args.end)
    if end <= start:
        parser.error("--end must be greater than --start")
    if args.chunk_delay < 0:
        parser.error("--chunk-delay must be non-negative")

    timeframes = [t.strip() for t in args.timeframe.split(",") if t.strip()]
    if not timeframes:
        parser.error("No valid timeframe provided")

    for tf in timeframes:
        args.timeframe = tf
        print(f"\n=== Processing timeframe: {tf} ===")
        try:
            interval = _parse_timeframe_interval(args.timeframe)
        except ValueError as exc:
            print(f"Error parsing timeframe {tf}: {exc}")
            continue

        current_start = start
        try:
            asyncio.run(run_backfill(args, current_start, end, interval))
        except Exception as exc:
            print(f"Failed to backfill {tf}: {exc}")


if __name__ == "__main__":
    main()
