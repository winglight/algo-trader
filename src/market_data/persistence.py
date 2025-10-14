"""Asynchronous Parquet persistence helpers for market data streams."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .config import MarketDataPersistenceSettings, MarketDataSubscription

LOGGER = logging.getLogger(__name__)

try:  # pragma: no cover - optional dependency import guard
    from parquet_io import ParquetWriter  # type: ignore[import-not-found]
    from parquet_io.schema import ensure_schema  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    try:  # pragma: no cover - development fallback when PYTHONPATH lacks ``src``
        from src.parquet_io import ParquetWriter  # type: ignore[import-not-found]
        from src.parquet_io.schema import ensure_schema  # type: ignore[import-not-found]
    except ImportError:
        ParquetWriter = None  # type: ignore[assignment]
        ensure_schema = None  # type: ignore[assignment]

__all__ = ["ParquetPersistenceWorker"]


@dataclass(slots=True, frozen=True)
class _PersistenceMessage:
    kind: str
    records: list[Mapping[str, Any]]
    partition_keys: Mapping[str, Any]
    timeframe: str | None = None


class ParquetPersistenceWorker:
    """Background writer that persists DOM and bar payloads to Parquet files."""

    def __init__(self, settings: MarketDataPersistenceSettings) -> None:
        self.settings = settings
        self._queue: asyncio.Queue[_PersistenceMessage | None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._bar_writers: dict[str, ParquetWriter] = {}
        self._dom_writer: ParquetWriter | None = None
        self._dom_metrics_writer: ParquetWriter | None = None
        self._bars_root: Path | None = None
        self._bar_schema: Any | None = None
        self._dom_schema: Any | None = None
        self._dom_metrics_schema: Any | None = None
        self._started = False
        self._stopped = False
        self._error: Exception | None = None

    async def start(self) -> None:
        """Initialise writers and launch the background worker if enabled."""

        if self._started or not self.settings.enabled:
            return

        if ParquetWriter is None or ensure_schema is None:
            LOGGER.warning(
                "Parquet persistence disabled because parquet_io/pyarrow is not available",
            )
            return

        self._queue = asyncio.Queue(maxsize=max(0, self.settings.max_queue_size))
        self._error = None
        try:
            self._initialise_writers()
        except Exception:
            LOGGER.exception("Failed to initialise Parquet writers")
            self._queue = None
            raise

        self._task = asyncio.create_task(self._run(), name="market-data-persistence")
        self._started = True

    async def shutdown(self) -> None:
        """Flush pending messages and stop the background worker."""

        if self._stopped:
            return

        self._stopped = True

        queue = self._queue
        if queue is not None:
            await queue.put(None)

        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

        writers: list[ParquetWriter] = []
        writers.extend(self._bar_writers.values())
        if self._dom_writer is not None:
            writers.append(self._dom_writer)
        if self._dom_metrics_writer is not None:
            writers.append(self._dom_metrics_writer)

        for writer in writers:
            with contextlib.suppress(Exception):  # pragma: no cover - defensive
                writer.flush()
                writer.close()

    async def enqueue_bars(
        self,
        subscription: MarketDataSubscription,
        bars: Iterable[Mapping[str, Any]],
        *,
        timeframe: str,
    ) -> None:
        """Queue bar payloads for persistence."""

        if self._error is not None:
            raise RuntimeError("Parquet persistence worker failed") from self._error

        if not self._started or self._queue is None:
            return

        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for bar in bars:
            normalised = self._normalise_bar_record(subscription, bar, timeframe)
            if normalised is None:
                continue
            date_key = normalised["timestamp"].date().isoformat()
            grouped.setdefault(date_key, []).append(normalised)

        await self._enqueue_groups(
            "bar",
            grouped,
            _build_bar_partitions(subscription),
            timeframe=timeframe,
        )

    async def enqueue_dom(
        self,
        subscription: MarketDataSubscription,
        payload: Mapping[str, Any],
    ) -> None:
        """Queue DOM snapshots for persistence."""

        if self._error is not None:
            raise RuntimeError("Parquet persistence worker failed") from self._error

        if not self._started or self._queue is None:
            return

        record = self._normalise_dom_record(subscription, payload)
        if record is None:
            return

        date_key = record["timestamp"].date().isoformat()
        await self._enqueue_groups(
            "dom",
            {date_key: [record]},
            _build_dom_partitions(subscription),
        )

    async def enqueue_dom_metrics(
        self,
        subscription: MarketDataSubscription,
        metrics: Mapping[str, Any],
    ) -> None:
        """Queue derived DOM analytics for persistence."""

        if self._error is not None:
            raise RuntimeError("Parquet persistence worker failed") from self._error

        if not self._started or self._queue is None:
            return

        record = self._normalise_dom_metrics_record(subscription, metrics)
        if record is None:
            return

        date_key = record["timestamp"].date().isoformat()
        await self._enqueue_groups(
            "dom_metrics",
            {date_key: [record]},
            _build_dom_metrics_partitions(subscription),
        )

    def _initialise_writers(self) -> None:
        assert ParquetWriter is not None
        assert ensure_schema is not None

        base_path = Path(self.settings.base_path)
        base_path.mkdir(parents=True, exist_ok=True)

        bars_root = base_path
        bars_subdir = self.settings.bars_subdirectory
        if bars_subdir:
            bars_root = bars_root / bars_subdir
            bars_root.mkdir(parents=True, exist_ok=True)
        self._bars_root = bars_root

        dom_path = base_path / self.settings.dom_subdirectory
        dom_metrics_path = base_path / self.settings.dom_metrics_subdirectory
        dom_path.mkdir(parents=True, exist_ok=True)
        dom_metrics_path.mkdir(parents=True, exist_ok=True)

        bar_schema = ensure_schema(
            {
                "subscription_id": str,
                "symbol": str,
                "exchange": str,
                "currency": str,
                "timeframe": str,
                "timestamp": "datetime64[us]",
                "open": float,
                "high": float,
                "low": float,
                "close": float,
                "volume": float,
                "wap": float,
                "count": float,
                "metadata": str,
            }
        )
        dom_schema = ensure_schema(
            {
                "subscription_id": str,
                "symbol": str,
                "exchange": str,
                "currency": str,
                "timestamp": "datetime64[us]",
                "depth": int,
                "mid_price": float,
                "spread": float,
                "total_bid_size": float,
                "total_ask_size": float,
                "best_bid_price": float,
                "best_bid_size": float,
                "best_ask_price": float,
                "best_ask_size": float,
                "bids": str,
                "asks": str,
                "metadata": str,
                "exchanges": str,
            }
        )
        dom_metrics_schema = ensure_schema(
            {
                "subscription_id": str,
                "symbol": str,
                "exchange": str,
                "currency": str,
                "timestamp": "datetime64[us]",
                "mid_price": float,
                "spread": float,
                "total_bid_size": float,
                "total_ask_size": float,
                "obi": float,
                "ofi": float,
                "cvd": float,
                "imbalance_ratio": float,
                "stacking_intensity_buy": float,
                "stacking_intensity_sell": float,
                "pulling_intensity_buy": float,
                "pulling_intensity_sell": float,
                "wall_strength_buy": float,
                "wall_strength_sell": float,
                "fake_breakout_prob": float,
                "delta_mid_price": float,
                "delta_spread": float,
                "metadata": str,
            }
        )

        self._bar_schema = bar_schema
        self._dom_schema = dom_schema
        self._dom_metrics_schema = dom_metrics_schema
        self._bar_writers.clear()

        self._dom_writer = ParquetWriter(
            dom_path,
            dom_schema,
            partition_columns=self.settings.dom_partition_columns,
            legacy_file_prefixes=("dom",),
        )
        self._dom_metrics_writer = ParquetWriter(
            dom_metrics_path,
            dom_metrics_schema,
            partition_columns=self.settings.dom_metrics_partition_columns,
            legacy_file_prefixes=("dom_metrics",),
        )

    async def _enqueue_groups(
        self,
        kind: str,
        grouped: Mapping[str, Sequence[Mapping[str, Any]]],
        partition_builder: Mapping[str, str],
        *,
        timeframe: str | None = None,
    ) -> None:
        if not grouped:
            return

        assert self._queue is not None

        for date_key, records in grouped.items():
            if not records:
                continue
            partition = dict(partition_builder)
            partition["date"] = date_key
            message = _PersistenceMessage(kind, list(records), partition, timeframe)
            await self._queue.put(message)

    async def _run(self) -> None:
        if self._queue is None:
            return

        pending: list[_PersistenceMessage] = []
        timeout = max(0.1, self.settings.flush_interval_seconds)

        while True:
            try:
                message = await asyncio.wait_for(self._queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                message = None

            if message is None:
                if pending:
                    await self._flush(pending)
                if self._queue.empty():
                    break
                continue

            pending.append(message)
            if len(pending) >= self.settings.max_batch_size:
                await self._flush(pending)

        if pending:
            await self._flush(pending)

    async def _flush(self, pending: list[_PersistenceMessage]) -> None:
        if not pending:
            return

        messages = list(pending)
        pending.clear()

        for message in messages:
            writer = self._resolve_writer(message)
            if writer is None:
                continue
            try:
                await asyncio.to_thread(
                    writer.write_batch,
                    message.records,
                    message.partition_keys,
                )
            except Exception as exc:
                LOGGER.exception("Failed to write %s batch to Parquet", message.kind)
                self._handle_flush_error(exc)
                break

    def _handle_flush_error(self, exc: Exception) -> None:
        self._error = exc
        self._started = False

        queue = self._queue
        if queue is None:
            return

        while True:
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
                continue
            break

        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(None)

    def _resolve_writer(self, message: _PersistenceMessage) -> ParquetWriter | None:
        if message.kind == "bar":
            timeframe = message.timeframe
            if not timeframe:
                LOGGER.warning("Bar batch missing timeframe; skipping write")
                return None
            return self._bar_writer_for(timeframe)
        if message.kind == "dom":
            return self._dom_writer
        if message.kind == "dom_metrics":
            return self._dom_metrics_writer
        LOGGER.warning("Unknown persistence kind: %s", message.kind)
        return None

    def _bar_writer_for(self, timeframe: str) -> ParquetWriter | None:
        writer = self._bar_writers.get(timeframe)
        if writer is not None:
            return writer

        if ParquetWriter is None or ensure_schema is None:
            return None

        root = self._bars_root or Path(self.settings.base_path)
        timeframe_key = timeframe.replace(" ", "_").replace("/", "-")
        dataset_dir = root / timeframe_key
        dataset_dir.mkdir(parents=True, exist_ok=True)

        schema = self._bar_schema
        if schema is None:
            schema = ensure_schema(
                {
                    "subscription_id": str,
                    "symbol": str,
                    "exchange": str,
                    "currency": str,
                    "timeframe": str,
                    "timestamp": "datetime64[us]",
                    "open": float,
                    "high": float,
                    "low": float,
                    "close": float,
                    "volume": float,
                    "wap": float,
                    "count": float,
                    "metadata": str,
                }
            )
            self._bar_schema = schema

        writer = ParquetWriter(
            dataset_dir,
            schema,
            partition_columns=self.settings.bar_partition_columns,
            legacy_file_prefixes=("bars",),
        )
        self._bar_writers[timeframe] = writer
        return writer

    def _normalise_bar_record(
        self,
        subscription: MarketDataSubscription,
        bar: Mapping[str, Any],
        timeframe: str,
    ) -> Mapping[str, Any] | None:
        timestamp = _coerce_timestamp(bar.get("timestamp"))
        if timestamp is None:
            return None
        return {
            "subscription_id": subscription.subscription_id,
            "symbol": subscription.symbol,
            "exchange": subscription.exchange or "",
            "currency": subscription.currency or "",
            "timeframe": timeframe,
            "timestamp": timestamp,
            "open": _coerce_float(bar.get("open")),
            "high": _coerce_float(bar.get("high")),
            "low": _coerce_float(bar.get("low")),
            "close": _coerce_float(bar.get("close")),
            "volume": _coerce_float(bar.get("volume")),
            "wap": _coerce_optional_float(bar.get("wap")),
            "count": _coerce_optional_float(bar.get("count")),
            "metadata": _dump_metadata(subscription.metadata),
        }

    def _normalise_dom_record(
        self,
        subscription: MarketDataSubscription,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        timestamp = _coerce_timestamp(payload.get("timestamp"))
        if timestamp is None:
            return None

        best_bid = payload.get("best_bid") or {}
        best_ask = payload.get("best_ask") or {}

        return {
            "subscription_id": subscription.subscription_id,
            "symbol": subscription.symbol,
            "exchange": subscription.exchange or "",
            "currency": subscription.currency or "",
            "timestamp": timestamp,
            "depth": int(payload.get("depth") or 0),
            "mid_price": _coerce_optional_float(payload.get("mid_price")),
            "spread": _coerce_optional_float(payload.get("spread")),
            "total_bid_size": _coerce_optional_float(payload.get("total_bid_size")),
            "total_ask_size": _coerce_optional_float(payload.get("total_ask_size")),
            "best_bid_price": _coerce_optional_float(best_bid.get("price")),
            "best_bid_size": _coerce_optional_float(best_bid.get("size")),
            "best_ask_price": _coerce_optional_float(best_ask.get("price")),
            "best_ask_size": _coerce_optional_float(best_ask.get("size")),
            "bids": _json_dumps(payload.get("bids")),
            "asks": _json_dumps(payload.get("asks")),
            "metadata": _dump_metadata(subscription.metadata),
            "exchanges": _json_dumps(payload.get("exchanges")),
        }

    def _normalise_dom_metrics_record(
        self,
        subscription: MarketDataSubscription,
        metrics: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        timestamp = _coerce_timestamp(metrics.get("timestamp"))
        if timestamp is None:
            return None

        return {
            "subscription_id": subscription.subscription_id,
            "symbol": subscription.symbol,
            "exchange": subscription.exchange or "",
            "currency": subscription.currency or "",
            "timestamp": timestamp,
            "mid_price": _coerce_optional_float(metrics.get("mid_price")),
            "spread": _coerce_optional_float(metrics.get("spread")),
            "total_bid_size": _coerce_optional_float(metrics.get("total_bid_size")),
            "total_ask_size": _coerce_optional_float(metrics.get("total_ask_size")),
            "obi": _coerce_optional_float(metrics.get("obi")),
            "ofi": _coerce_optional_float(metrics.get("ofi")),
            "cvd": _coerce_optional_float(metrics.get("cvd")),
            "imbalance_ratio": _coerce_optional_float(metrics.get("imbalance_ratio")),
            "stacking_intensity_buy": _coerce_optional_float(
                metrics.get("stacking_intensity_buy")
            ),
            "stacking_intensity_sell": _coerce_optional_float(
                metrics.get("stacking_intensity_sell")
            ),
            "pulling_intensity_buy": _coerce_optional_float(
                metrics.get("pulling_intensity_buy")
            ),
            "pulling_intensity_sell": _coerce_optional_float(
                metrics.get("pulling_intensity_sell")
            ),
            "wall_strength_buy": _coerce_optional_float(metrics.get("wall_strength_buy")),
            "wall_strength_sell": _coerce_optional_float(
                metrics.get("wall_strength_sell")
            ),
            "fake_breakout_prob": _coerce_optional_float(metrics.get("fake_breakout_prob")),
            "delta_mid_price": _coerce_optional_float(metrics.get("delta_mid_price")),
            "delta_spread": _coerce_optional_float(metrics.get("delta_spread")),
            "metadata": _dump_metadata(subscription.metadata),
        }


def _build_bar_partitions(subscription: MarketDataSubscription) -> Mapping[str, str]:
    return {
        "symbol": subscription.symbol,
    }


def _build_dom_partitions(subscription: MarketDataSubscription) -> Mapping[str, str]:
    return {
        "symbol": subscription.symbol,
    }


def _build_dom_metrics_partitions(subscription: MarketDataSubscription) -> Mapping[str, str]:
    return {
        "symbol": subscription.symbol,
    }


def _coerce_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            LOGGER.debug("Invalid ISO timestamp: %s", value)
            return None
    return None


def _coerce_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _coerce_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _dump_metadata(metadata: Mapping[str, Any] | None) -> str:
    if not metadata:
        return "{}"
    return _json_dumps(metadata)

