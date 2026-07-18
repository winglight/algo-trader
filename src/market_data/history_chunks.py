"""Shared helpers for chunked historical backfill requests."""

from __future__ import annotations

from ati_shared_sdk.common.market_data.history_chunks import (
    DEFAULT_HISTORY_BACKOFF_MULTIPLIER,
    DEFAULT_HISTORY_MAX_BARS_PER_REQUEST,
    DEFAULT_HISTORY_MAX_SPAN,
    DEFAULT_HISTORY_RETRY_ATTEMPTS,
    DEFAULT_HISTORY_RETRY_DELAY,
    HistoryReplayConfig,
    is_index_future_symbol,
    iter_chunk_ranges,
    iter_future_chunk_ranges,
    load_history_with_backoff,
)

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
    "is_index_future_symbol",
]
