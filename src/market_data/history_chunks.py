"""Shared helpers for chunked historical backfill requests."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterator, Mapping, MutableMapping

from src.data_layer import DataSourceError, DataSourceManagerProtocol, DataSubscriptionRequest
from src.ib.contract_builder import QUARTERLY_CONTRACT_MONTHS, _third_friday

__all__ = [
    "DEFAULT_HISTORY_MAX_BARS_PER_REQUEST",
    "DEFAULT_HISTORY_MAX_SPAN",
    "DEFAULT_HISTORY_RETRY_ATTEMPTS",
    "DEFAULT_HISTORY_RETRY_DELAY",
    "DEFAULT_HISTORY_BACKOFF_MULTIPLIER",
    "HistoryReplayConfig",
    "iter_chunk_ranges",
    "iter_future_chunk_ranges",
    "load_history_with_backoff",
]


DEFAULT_HISTORY_MAX_BARS_PER_REQUEST = 100_000
DEFAULT_HISTORY_MAX_SPAN = timedelta(days=30)
DEFAULT_HISTORY_RETRY_ATTEMPTS = 3
DEFAULT_HISTORY_RETRY_DELAY = 2.0
DEFAULT_HISTORY_BACKOFF_MULTIPLIER = 2.0


@dataclass(frozen=True)
class HistoryReplayConfig:
    """Configuration for chunked historical replay requests."""

    max_bars_per_request: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN
    retry_attempts: int = DEFAULT_HISTORY_RETRY_ATTEMPTS
    retry_delay: float = DEFAULT_HISTORY_RETRY_DELAY
    backoff_multiplier: float = DEFAULT_HISTORY_BACKOFF_MULTIPLIER


def iter_chunk_ranges(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    max_bars: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN,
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

    # Chunking is driven by max_bars to keep request size predictable.
    # Also respect max_span if provided.
    
    current_start = start
    while current_start <= end:
        limit_by_bars = current_start + interval * (max_bars - 1)
        limit_by_span = current_start + max_span
        
        chunk_end = min(end, limit_by_bars, limit_by_span)
        if chunk_end < current_start:
            chunk_end = current_start

        yield current_start, chunk_end

        if chunk_end >= end:
            break
        # For next chunk, start at chunk_end + interval?
        # IB is inclusive start/end.
        # If we query [T1, T2] and then [T2+interval, T3].
        # We assume no gap.
        # Original code: current_start = chunk_end + interval
        current_start = chunk_end + interval


def _get_expiry_dates(start_dt: datetime, end_dt: datetime) -> list[datetime]:
    """Return all quarterly expiry dates within (start_dt, end_dt)."""
    expiries = []
    current_year = start_dt.year
    while current_year <= end_dt.year:
        for month in QUARTERLY_CONTRACT_MONTHS:
            expiry_date = _third_friday(current_year, month)
            dt = datetime(current_year, month, expiry_date.day, tzinfo=timezone.utc)
            if start_dt < dt < end_dt:
                expiries.append(dt)
        current_year += 1
    expiries.sort()
    return expiries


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


def is_index_future_symbol(symbol: str) -> bool:
    token = (symbol or "").strip().upper()
    if not token:
        return False
    if token.startswith("FUT:"):
        token = token[4:]
    root = re.sub(r"\d+.*", "", token)
    return root in _INDEX_FUTURE_ROOTS


def iter_future_chunk_ranges(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    max_bars: int = DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    max_span: timedelta = DEFAULT_HISTORY_MAX_SPAN,
) -> Iterator[tuple[datetime, datetime]]:
    """
    Yield inclusive chunk ranges covering ``[start, end]``, split by quarterly expiries.
    
    This ensures that each chunk falls within a single futures contract validity period,
    preventing issues where a single request spans across an expiry boundary (which
    IBKR or other providers might handle poorly for continuous futures).
    """
    expiries = _get_expiry_dates(start, end)
    boundaries = sorted(list(set([start] + expiries + [end])))

    for i in range(len(boundaries) - 1):
        seg_start = boundaries[i]
        seg_end = boundaries[i+1]
        if seg_end <= seg_start:
            continue
        yield from iter_chunk_ranges(
            seg_start, seg_end, interval, max_bars=max_bars, max_span=max_span
        )


async def load_history_with_backoff(
    manager: DataSourceManagerProtocol,
    base_request: DataSubscriptionRequest,
    *,
    start: datetime,
    end: datetime,
    interval: timedelta,
    config: HistoryReplayConfig | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    logger: Any | None = None,
) -> list[Mapping[str, Any]]:
    """Replay history for ``base_request`` using chunked requests with retries."""

    if config is None:
        config = HistoryReplayConfig()

    max_bars = max(1, int(config.max_bars_per_request))
    retry_attempts = max(1, int(config.retry_attempts))
    retry_delay = max(0.0, float(config.retry_delay))
    backoff_multiplier = max(1.0, float(config.backoff_multiplier))
    max_span = config.max_span
    if not isinstance(max_span, timedelta):
        raise TypeError("config.max_span must be a timedelta")
    if max_span <= timedelta(0):
        raise ValueError("config.max_span must be positive")

    aggregated: list[Mapping[str, Any]] = []
    if is_index_future_symbol(base_request.symbol):
        chunk_iterator = iter_future_chunk_ranges(
            start,
            end,
            interval,
            max_bars=max_bars,
            max_span=max_span,
        )
    else:
        chunk_iterator = iter_chunk_ranges(
            start,
            end,
            interval,
            max_bars=max_bars,
            max_span=max_span,
        )

    chunk_ranges = list(chunk_iterator)

    if not chunk_ranges:
        return aggregated

    base_options = base_request.options or {}
    if isinstance(base_options, Mapping):
        options_template = dict(base_options)
    else:
        options_template = dict(base_options)

    for index, (chunk_start, chunk_end) in enumerate(chunk_ranges, start=1):
        attempt = 1
        delay = retry_delay
        while True:
            options: MutableMapping[str, Any] = dict(options_template)
            options.update({"start": chunk_start, "end": chunk_end})
            chunk_request = DataSubscriptionRequest(
                channel=base_request.channel,
                symbol=base_request.symbol,
                interval=base_request.interval,
                options=options,
            )
            try:
                result = await manager.history(chunk_request)
            except DataSourceError as exc:
                if attempt >= retry_attempts:
                    if logger is not None:
                        logger.error(
                            "Historical backfill chunk %s/%s failed for %s: %s",
                            index,
                            len(chunk_ranges),
                            base_request.symbol,
                            exc,
                        )
                    raise
                if logger is not None:
                    logger.warning(
                        "Historical backfill chunk %s/%s failed for %s (attempt %s/%s): %s. Retrying in %.2fs",
                        index,
                        len(chunk_ranges),
                        base_request.symbol,
                        attempt,
                        retry_attempts,
                        exc,
                        delay,
                    )
                await sleep(delay)
                attempt += 1
                delay *= backoff_multiplier
                continue
            if result:
                aggregated.extend(result)
            break

    return aggregated
