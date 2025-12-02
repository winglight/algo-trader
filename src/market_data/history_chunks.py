"""Shared helpers for chunked historical backfill requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Mapping, MutableMapping, Sequence

from src.data_layer import DataSourceError, DataSourceManagerProtocol, DataSubscriptionRequest

__all__ = [
    "DEFAULT_HISTORY_MAX_BARS_PER_REQUEST",
    "DEFAULT_HISTORY_MAX_SPAN",
    "DEFAULT_HISTORY_RETRY_ATTEMPTS",
    "DEFAULT_HISTORY_RETRY_DELAY",
    "DEFAULT_HISTORY_BACKOFF_MULTIPLIER",
    "HistoryReplayConfig",
    "iter_chunk_ranges",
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
    batch_handler: Callable[[Sequence[Mapping[str, Any]]], Awaitable[None]] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Replay history for ``base_request`` yielding records chunk by chunk.

    Parameters
    ----------
    batch_handler:
        Optional async callable invoked for each chunk before yielding its records. This
        allows callers to consume results incrementally without storing the entire
        history window in memory.
    """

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

    options_template: MutableMapping[str, Any]
    base_options = base_request.options or {}
    if isinstance(base_options, Mapping):
        options_template = dict(base_options)
    else:
        options_template = dict(base_options)

    for index, (chunk_start, chunk_end) in enumerate(
        iter_chunk_ranges(
            start,
            end,
            interval,
            max_bars=max_bars,
            max_span=max_span,
        ),
        start=1,
    ):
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
                            "Historical backfill chunk %s failed for %s (%s → %s): %s",
                            index,
                            base_request.symbol,
                            chunk_start,
                            chunk_end,
                            exc,
                        )
                    raise
                if logger is not None:
                    logger.warning(
                        "Historical backfill chunk %s failed for %s (attempt %s/%s, %s → %s): %s. Retrying in %.2fs",
                        index,
                        base_request.symbol,
                        attempt,
                        retry_attempts,
                        chunk_start,
                        chunk_end,
                        exc,
                        delay,
                    )
                await sleep(delay)
                attempt += 1
                delay *= backoff_multiplier
                continue
            if result:
                if batch_handler is not None:
                    await batch_handler(result)
                for item in result:
                    yield item
            break
