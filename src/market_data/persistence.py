"""Asynchronous Parquet persistence helpers for market data streams."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import inspect
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
import time

from .config import MarketDataPersistenceSettings, MarketDataSubscription
from .storage import HistoricalDataProvider

LOGGER = logging.getLogger(__name__)


def _writer_supports_date_partition_name(writer_cls: Any) -> bool:
    """Return ``True`` if ``writer_cls`` accepts a ``date_partition_name`` argument."""

    if writer_cls is None:
        return False

    if hasattr(writer_cls, "date_partition_name"):
        return True

    candidates: list[Any] = []
    candidates.append(writer_cls)
    init = getattr(writer_cls, "__init__", None)
    if init is not None:
        candidates.append(init)

    for candidate in candidates:
        try:
            signature = inspect.signature(candidate)
        except (TypeError, ValueError):  # pragma: no cover - C extensions without signature
            continue

        if "date_partition_name" in signature.parameters:
            return True

    return False


def _load_parquet_io() -> tuple[Any | None, Any | None, str | None]:
    """Attempt to import a compatible ``ParquetWriter`` implementation."""

    writer: Any | None = None
    schema: Any | None = None
    source: str | None = None

    try:  # pragma: no cover - optional dependency import guard
        from parquet_io import ParquetWriter as ExternalParquetWriter  # type: ignore[import-not-found]
        from parquet_io.schema import ensure_schema as external_ensure_schema  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        if _writer_supports_date_partition_name(ExternalParquetWriter):
            writer = ExternalParquetWriter
            schema = external_ensure_schema
            source = "parquet_io"
        else:
            LOGGER.warning(
                "parquet_io.ParquetWriter lacks configurable date partition support; "
                "falling back to bundled src.parquet_io implementation.",
            )

    if writer is None or schema is None:
        try:  # pragma: no cover - development fallback when PYTHONPATH lacks ``src``
            from src.parquet_io import ParquetWriter as BundledParquetWriter  # type: ignore[import-not-found]
            from src.parquet_io.schema import ensure_schema as bundled_ensure_schema  # type: ignore[import-not-found]
        except ImportError:
            pass
        else:
            writer = BundledParquetWriter
            schema = bundled_ensure_schema
            source = "src.parquet_io"

    if writer is not None:
        LOGGER.info(
            "Market data persistence using %s.ParquetWriter", source or "unknown"
        )

    return writer, schema, source


ParquetWriter, ensure_schema, PARQUET_WRITER_IMPLEMENTATION = _load_parquet_io()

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
        self._bar_writers: dict[tuple[str, str], ParquetWriter] = {}
        self._dom_writers: dict[str, ParquetWriter] = {}
        self._dom_metrics_writers: dict[str, ParquetWriter] = {}
        self._bar_writer_last_used: dict[tuple[str, str], float] = {}
        self._dom_writer_last_used: dict[str, float] = {}
        self._dom_metrics_writer_last_used: dict[str, float] = {}
        self._bars_root: Path | None = None
        self._dom_base_path: Path | None = None
        self._dom_metrics_base_path: Path | None = None
        self._bar_schema: Any | None = None
        self._dom_schema: Any | None = None
        self._dom_metrics_schema: Any | None = None
        self._bar_storage: HistoricalDataProvider | None = None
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
        writers.extend(self._dom_writers.values())
        writers.extend(self._dom_metrics_writers.values())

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

        self._dom_base_path = dom_path
        self._dom_metrics_base_path = dom_metrics_path
        self._bar_storage = HistoricalDataProvider(base_path=bars_root)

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
            if message.kind == "bar":
                storage = self._bar_storage
                if storage is None:
                    continue
                records = []
                for record in message.records:
                    timestamp = record.get("timestamp")
                    if timestamp is None:
                        continue
                    records.append(
                        {
                            "symbol": record.get("symbol", ""),
                            "timestamp": timestamp,
                            "open": record.get("open"),
                            "high": record.get("high"),
                            "low": record.get("low"),
                            "close": record.get("close"),
                            "volume": record.get("volume"),
                        }
                    )
                if records:
                    try:
                        await storage.cache_bars(
                            str(message.partition_keys.get("symbol", "")),
                            records,
                            timeframe=message.timeframe or "bar_1m",
                        )
                    except Exception as exc:
                        LOGGER.exception("Failed to persist bar batch to monthly cache")
                        self._handle_flush_error(exc)
                        break
                continue
            writer, partitions = self._resolve_writer(message)
            if writer is None:
                continue
            try:
                await asyncio.to_thread(
                    writer.write_batch,
                    message.records,
                    partitions,
                )
            except Exception as exc:
                LOGGER.exception("Failed to write %s batch to Parquet", message.kind)
                self._handle_flush_error(exc)
                break
        self._evict_idle_writers()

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

    def _resolve_writer(
        self, message: _PersistenceMessage
    ) -> tuple[ParquetWriter | None, Mapping[str, Any]]:
        partitions = dict(message.partition_keys)
        symbol = partitions.get("symbol")
        if message.kind == "bar":
            timeframe = message.timeframe
            if not timeframe:
                LOGGER.warning("Bar batch missing timeframe; skipping write")
                return None, partitions
            if symbol is None:
                LOGGER.warning("Bar batch missing symbol; skipping write")
                return None, partitions
            writer = self._bar_writer_for(timeframe, str(symbol))
        elif message.kind == "dom":
            if symbol is None:
                LOGGER.warning("DOM batch missing symbol; skipping write")
                return None, partitions
            writer = self._dom_writer_for(str(symbol))
        elif message.kind == "dom_metrics":
            if symbol is None:
                LOGGER.warning("DOM metrics batch missing symbol; skipping write")
                return None, partitions
            writer = self._dom_metrics_writer_for(str(symbol))
        else:
            LOGGER.warning("Unknown persistence kind: %s", message.kind)
            return None, partitions

        if writer is None:
            return None, partitions

        partition_payload = dict(partitions)
        date_value = partition_payload.get("date")
        if date_value is not None:
            partition_payload["date"] = _normalise_partition_date(
                date_value, supports_named_partition=hasattr(writer, "date_partition_name")
            )

        # mark writer usage
        now = time.monotonic()
        if message.kind == "bar":
            timeframe = message.timeframe or ""
            symbol_key = str(partition_payload.get("symbol") or "")
            self._bar_writer_last_used[(timeframe, symbol_key)] = now
        elif message.kind == "dom":
            symbol_key = str(partition_payload.get("symbol") or "")
            self._dom_writer_last_used[symbol_key] = now
        elif message.kind == "dom_metrics":
            symbol_key = str(partition_payload.get("symbol") or "")
            self._dom_metrics_writer_last_used[symbol_key] = now

        return writer, partition_payload

    def _bar_writer_for(self, timeframe: str, symbol: str) -> ParquetWriter | None:
        key = (timeframe, symbol)
        writer = self._bar_writers.get(key)
        if writer is not None:
            self._bar_writer_last_used[key] = time.monotonic()
            return writer

        if ParquetWriter is None or ensure_schema is None:
            return None

        root = self._bars_root or Path(self.settings.base_path)
        timeframe_key = timeframe.replace(" ", "_").replace("/", "-")
        dataset_dir = _resolve_dataset_directory(
            root / timeframe_key,
            symbol,
        )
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

        writer = self._initialise_writer(
            dataset_dir,
            schema,
            partition_columns=_filtered_partitions(
                self.settings.bar_partition_columns
            ),
            file_prefix="bars",
            date_partition_name="date",
        )
        self._bar_writers[key] = writer
        self._bar_writer_last_used[key] = time.monotonic()
        self._enforce_writer_cache_limits(kind="bar")
        return writer

    def _dom_writer_for(self, symbol: str) -> ParquetWriter | None:
        writer = self._dom_writers.get(symbol)
        if writer is not None:
            self._dom_writer_last_used[symbol] = time.monotonic()
            return writer

        if ParquetWriter is None or ensure_schema is None:
            return None

        base_path = self._dom_base_path or Path(self.settings.base_path) / self.settings.dom_subdirectory
        dataset_dir = _resolve_dataset_directory(base_path, symbol)
        dataset_dir.mkdir(parents=True, exist_ok=True)

        schema = self._dom_schema
        if schema is None:
            schema = ensure_schema(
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
            self._dom_schema = schema

        writer = self._initialise_writer(
            dataset_dir,
            schema,
            partition_columns=_filtered_partitions(
                self.settings.dom_partition_columns
            ),
            file_prefix="dom",
            date_partition_name="date",
        )
        self._dom_writers[symbol] = writer
        self._dom_writer_last_used[symbol] = time.monotonic()
        self._enforce_writer_cache_limits(kind="dom")
        return writer

    def _dom_metrics_writer_for(self, symbol: str) -> ParquetWriter | None:
        writer = self._dom_metrics_writers.get(symbol)
        if writer is not None:
            self._dom_metrics_writer_last_used[symbol] = time.monotonic()
            return writer

        if ParquetWriter is None or ensure_schema is None:
            return None

        base_path = self._dom_metrics_base_path or Path(self.settings.base_path) / "dom_metrics"
        dataset_dir = _resolve_dataset_directory(base_path, symbol)
        dataset_dir.mkdir(parents=True, exist_ok=True)

        schema = self._dom_metrics_schema
        if schema is None:
            schema = ensure_schema(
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
            self._dom_metrics_schema = schema

        writer = self._initialise_writer(
            dataset_dir,
            schema,
            partition_columns=_filtered_partitions(
                self.settings.dom_metrics_partition_columns
            ),
            file_prefix="dom_metrics",
            date_partition_name="date",
        )
        self._dom_metrics_writers[symbol] = writer
        self._dom_metrics_writer_last_used[symbol] = time.monotonic()
        self._enforce_writer_cache_limits(kind="dom_metrics")
        return writer

    def _initialise_writer(
        self,
        path: Path,
        schema: Any,
        *,
        partition_columns: Iterable[str] | Sequence[str],
        file_prefix: str,
        date_partition_name: str | None = "date",
    ) -> ParquetWriter:
        """Create a :class:`ParquetWriter` compatible with varying constructor signatures."""

        kwargs: dict[str, Any] = {"partition_columns": tuple(partition_columns)}

        try:
            signature = inspect.signature(ParquetWriter)
        except (TypeError, ValueError):  # pragma: no cover - C extensions without signature
            signature = None

        if signature is None:
            kwargs["file_prefix"] = file_prefix
            if date_partition_name is not None:
                kwargs["date_partition_name"] = date_partition_name
        else:
            parameters = signature.parameters
            if "file_prefix" in parameters:
                kwargs["file_prefix"] = file_prefix
            if "legacy_file_prefixes" in parameters:
                kwargs["legacy_file_prefixes"] = (file_prefix,)
            if date_partition_name is not None and "date_partition_name" in parameters:
                kwargs["date_partition_name"] = date_partition_name

        return ParquetWriter(path, schema, **kwargs)

    def _enforce_writer_cache_limits(self, *, kind: str) -> None:
        try:
            if kind == "bar":
                limit = max(1, int(getattr(self.settings, "max_bar_writer_cache_size", 64)))
                cache = self._bar_writers
                last_used = self._bar_writer_last_used
            elif kind == "dom":
                limit = max(1, int(getattr(self.settings, "max_dom_writer_cache_size", 64)))
                cache = self._dom_writers
                last_used = self._dom_writer_last_used
            else:
                limit = max(1, int(getattr(self.settings, "max_dom_metrics_writer_cache_size", 64)))
                cache = self._dom_metrics_writers
                last_used = self._dom_metrics_writer_last_used
        except Exception:
            return

        if len(cache) <= limit:
            return

        items = list(last_used.items())
        items.sort(key=lambda kv: kv[1])
        for key, _ in items[: max(0, len(cache) - limit)]:
            writer = cache.pop(key, None)
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.flush()
                    writer.close()
            last_used.pop(key, None)

    def _evict_idle_writers(self) -> None:
        now = time.monotonic()
        try:
            idle_seconds = float(getattr(self.settings, "writer_idle_seconds", 600.0) or 600.0)
        except Exception:
            idle_seconds = 600.0

        def evict(cache: dict, marks: dict) -> None:
            remove_keys: list[Any] = []
            for key, ts in list(marks.items()):
                if now - float(ts) >= idle_seconds:
                    remove_keys.append(key)
            for key in remove_keys:
                writer = cache.pop(key, None)
                if writer is not None:
                    with contextlib.suppress(Exception):
                        writer.flush()
                        writer.close()
                marks.pop(key, None)

        evict(self._bar_writers, self._bar_writer_last_used)
        evict(self._dom_writers, self._dom_writer_last_used)
        evict(self._dom_metrics_writers, self._dom_metrics_writer_last_used)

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


def _filtered_partitions(columns: Iterable[str] | Sequence[str]) -> tuple[str, ...]:
    return tuple(column for column in columns if column != "symbol")


def _resolve_dataset_directory(base: Path, symbol: str) -> Path:
    sanitized = _format_partition_component("symbol", symbol)
    new_path = base / sanitized
    legacy_path = base / f"symbol={sanitized}"

    if new_path.exists():
        return new_path
    if legacy_path.exists():
        return legacy_path
    return new_path


def _format_partition_component(prefix: str, value: Any) -> str:
    token = str(value)
    sanitized = token.replace("/", "_")
    return sanitized


def _normalise_partition_date(value: Any, *, supports_named_partition: bool) -> Any:
    candidate = value
    if isinstance(candidate, datetime):
        candidate = candidate.date()
    if isinstance(candidate, date):
        return candidate if supports_named_partition else candidate.isoformat()

    if isinstance(candidate, str):
        text = candidate.strip()
        if not text:
            return text
        if supports_named_partition:
            try:
                return date.fromisoformat(text)
            except ValueError:
                return text
        return text.replace("/", "_")

    return candidate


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
