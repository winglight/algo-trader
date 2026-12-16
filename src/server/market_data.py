"""Market data catalog indexing and backfill management utilities."""

from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
import calendar
import logging
import json
import math
import time
from pathlib import Path
import re
import shutil
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Sequence, TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from .service_client_retry import await_service_readiness, request_with_retry
try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from ati_shared_sdk.queue_manager.queue import TaskQueue

if TYPE_CHECKING:  # pragma: no cover - used for type hints only
    from .websocket import WebSocketHub
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as HistoricalDataProviderType
    from ati_shared_sdk.redis_client.pubsub import PubSubChannel as PubSubChannelType
else:  # pragma: no cover - avoid importing heavy dependency eagerly
    HistoricalDataProviderType = Any
    WebSocketHub = Any  # type: ignore[assignment]
    PubSubChannelType = Any  # type: ignore[assignment]

try:  # pragma: no cover - optional dependency at runtime
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider
except Exception:  # pragma: no cover - fallback or missing dependency
    try:
        from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider  # type: ignore
    except Exception:  # pragma: no cover - pyarrow missing or incompatible
        _RuntimeHistoricalDataProvider = None  # type: ignore[assignment]

_SENTINEL = object()

LOGGER = logging.getLogger(__name__)

__all__ = [
    "BackfillJob",
    "BackfillJobNotFound",
    "BackfillManager",
    "CatalogEntry",
    "MarketDataAvailability",
    "MarketDataBarPayload",
    "MarketDataCatalog",
    "MarketDataKlineResponse",
    "MarketDataPriceResponse",
    "MarketDataRangeResponse",
    "MarketDataServiceClient",
    "MarketDataServiceError",
    "MarketDataServiceResponseError",
    "MarketDataServiceUnavailable",
    "MarketDataSubscriptionConfig",
    "MarketDataSubscriptionSubscriber",
    "MarketDataSymbolState",
    "MarketDataSnapshotEntry",
    "MarketDataSnapshotHistoricalEntry",
    "MarketDataSubscriptionResponse",
    "MarketDataSubscriptionStartRequest",
    "MarketDataSubscriptionStopRequest",
    "MarketDataSubscriptionStopResponse",
    "MarketDataSubscriptionStatus",
    "MarketLatestBarResponse",
    "MarketLatestDOMResponse",
    "MarketLatestTickerResponse",
]


try:  # pragma: no cover - optional dependency at runtime
    import pyarrow.parquet as _pyarrow_parquet
except Exception:  # pragma: no cover - pyarrow missing or incompatible
    _pyarrow_parquet = None  # type: ignore[assignment]


@dataclass(slots=True)
class CatalogEntry:
    """Represents a single file contributing to a market data range."""

    symbol: str
    data_type: str
    start: datetime | None
    end: datetime | None
    path: Path
    size_bytes: int
    updated_at: datetime
    record_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the catalog entry for API responses."""

        return {
            "symbol": self.symbol,
            "data_type": self.data_type,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "updated_at": self.updated_at.isoformat(),
            "record_count": self.record_count,
        }


def _read_parquet_record_count(path: Path) -> int | None:
    """Return the row count from a parquet file if possible."""

    if _pyarrow_parquet is None:
        return None

    try:
        parquet_file = _pyarrow_parquet.ParquetFile(path)
    except Exception:  # pragma: no cover - optional dependency failure
        LOGGER.debug("Failed to open parquet file for metadata: %s", path, exc_info=True)
        return None

    try:
        metadata = parquet_file.metadata
    except Exception:  # pragma: no cover - defensive
        LOGGER.debug("Failed to access parquet metadata: %s", path, exc_info=True)
        return None

    if metadata is None:
        return None

    try:
        return int(metadata.num_rows)
    except Exception:  # pragma: no cover - defensive
        LOGGER.debug("Failed to read parquet row count: %s", path, exc_info=True)
        return None


class MarketDataCatalog:
    """Index available market data files grouped by symbol and data type."""

    def __init__(self, base_path: str | Path = Path("data/market-data")) -> None:
        self._base_path = Path(base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, dict[str, list[CatalogEntry]]] = {}
        self._lock = asyncio.Lock()
        self._loaded = False
        self._last_refreshed: datetime | None = None
        self._directory_snapshot: dict[str, Any] | None = None
        self._directory_last_refreshed: datetime | None = None

    @property
    def base_path(self) -> Path:
        return self._base_path

    @property
    def last_refreshed(self) -> datetime | None:
        return self._last_refreshed

    @property
    def directory_last_refreshed(self) -> datetime | None:
        return self._directory_last_refreshed

    async def list_directory(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return the light-weight directory hierarchy snapshot."""

        if refresh or self._directory_snapshot is None:
            snapshot, refreshed_at = await asyncio.to_thread(self._scan_directory_structure)
            async with self._lock:
                self._directory_snapshot = snapshot
                self._directory_last_refreshed = refreshed_at

        async with self._lock:
            snapshot = deepcopy(self._directory_snapshot) if self._directory_snapshot else {}
            refreshed_at = self._directory_last_refreshed

        snapshot["last_refreshed"] = refreshed_at.isoformat() if refreshed_at else None
        return snapshot

    async def refresh_catalog(self) -> None:
        """Rebuild the catalog by scanning the market data directory."""

        index, refreshed_at = await asyncio.to_thread(
            self._scan_filesystem,
            read_counts=False,
        )
        async with self._lock:
            self._index = index
            self._loaded = True
            self._last_refreshed = refreshed_at

    async def refresh_catalog_for(
        self,
        symbol: str | None = None,
        data_type: str | None = None,
        *,
        read_counts: bool = True,
    ) -> None:
        """Refresh catalog entries for a single symbol/data_type pair."""
        start_time = time.perf_counter()
        index, refreshed_at = await asyncio.to_thread(
            self._scan_filesystem,
            data_type=data_type,
            symbol=symbol,
            read_counts=read_counts,
        )
        async with self._lock:
            if data_type is None:
                self._index = index
            else:
                symbol_map = index.get(data_type, {})
                if self._index.get(data_type) is None:
                    self._index[data_type] = {}
                if symbol is None:
                    self._index[data_type] = symbol_map
                else:
                    normalized_symbol = _normalise_symbol_directory(symbol)
                    self._index[data_type][normalized_symbol] = symbol_map.get(
                        normalized_symbol, []
                    )
            self._loaded = True
            self._last_refreshed = refreshed_at
        duration_ms = (time.perf_counter() - start_time) * 1000.0
        LOGGER.info(
            "Catalog refresh completed in %.1fms (data_type=%s symbol=%s read_counts=%s)",
            duration_ms,
            data_type,
            symbol,
            read_counts,
        )

    async def list_entries(
        self,
        *,
        data_type: str | None = None,
        symbol: str | None = None,
        refresh: bool = False,
    ) -> list[CatalogEntry]:
        """Return catalog entries filtered by the optional criteria."""

        if refresh or not self._loaded:
            await self.refresh_catalog()

        async with self._lock:
            index = self._index
            entries: list[CatalogEntry] = []

            if data_type is not None:
                symbol_map = index.get(data_type, {})
                if symbol is not None:
                    entries.extend(symbol_map.get(symbol, []))
                else:
                    for values in symbol_map.values():
                        entries.extend(values)
            else:
                for symbol_map in index.values():
                    if symbol is not None:
                        entries.extend(symbol_map.get(symbol, []))
                    else:
                        for values in symbol_map.values():
                            entries.extend(values)

        return list(entries)

    async def get_symbol_ranges(
        self, symbol: str, data_type: str, *, refresh: bool = False
    ) -> list[CatalogEntry]:
        """Return all catalog entries for a given symbol and data type."""

        return await self.list_entries(
            data_type=data_type,
            symbol=symbol,
            refresh=refresh,
        )

    async def delete_symbols(self, symbols: Sequence[str]) -> dict[str, Any]:
        """Delete cached market data directories for the requested symbols."""

        normalized_symbols = {
            _normalise_symbol_directory(symbol)
            for symbol in symbols
            if isinstance(symbol, str) and symbol.strip()
        }
        if not normalized_symbols:
            return {"symbols": [], "deleted_paths": []}

        base_path = self._base_path.resolve()

        def _delete() -> list[str]:
            removed: list[str] = []
            if not base_path.exists():
                return removed
            for data_type_dir in base_path.iterdir():
                if not data_type_dir.is_dir():
                    continue
                for symbol in normalized_symbols:
                    symbol_dir = (data_type_dir / symbol).resolve()
                    try:
                        symbol_dir.relative_to(base_path)
                    except ValueError:
                        continue
                    if symbol_dir.is_dir():
                        shutil.rmtree(symbol_dir)
                        removed.append(str(symbol_dir))
            return removed

        deleted_paths = await asyncio.to_thread(_delete)
        await self.refresh_catalog()
        async with self._lock:
            self._directory_snapshot = None
            self._directory_last_refreshed = None
        return {
            "symbols": sorted(normalized_symbols),
            "deleted_paths": deleted_paths,
        }

    def _scan_filesystem(
        self,
        *,
        data_type: str | None = None,
        symbol: str | None = None,
        read_counts: bool = True,
    ) -> tuple[dict[str, dict[str, list[CatalogEntry]]], datetime]:
        """Traverse the market data directory and build an index."""

        refreshed_at = datetime.now(timezone.utc)
        index: dict[str, dict[str, list[CatalogEntry]]] = {}
        base_path = self._base_path
        if not base_path.exists():
            return index, refreshed_at
        data_type_filter = data_type.strip() if isinstance(data_type, str) else None
        symbol_filter = _normalise_symbol_directory(symbol) if symbol else None
        data_type_dirs = [base_path / data_type_filter] if data_type_filter else base_path.iterdir()

        for data_type_dir in data_type_dirs:
            if not data_type_dir.is_dir():
                continue
            data_type = data_type_dir.name
            if data_type_filter and data_type.casefold() != data_type_filter.casefold():
                continue
            is_dom_type = data_type.casefold() in {"dom", "dom_metrics"}

            symbol_dirs = (
                [data_type_dir / symbol_filter]
                if symbol_filter
                else data_type_dir.iterdir()
            )

            for symbol_dir in symbol_dirs:
                if not symbol_dir.is_dir():
                    continue
                symbol = _normalise_symbol_directory(symbol_dir.name)
                if symbol_filter and symbol.casefold() != symbol_filter.casefold():
                    continue
                entries: list[CatalogEntry] = []

                file_paths = symbol_dir.rglob("*") if is_dom_type else symbol_dir.rglob("*.parquet")
                for file_path in file_paths:
                    if not file_path.is_file():
                        continue
                    start, end = _infer_time_range(file_path, base_path)

                    # If we can't infer from filename and we're in quick scan mode (read_counts=False),
                    # assume we can't get it without opening the file, so leave as None
                    # to prevent costly file reads.
                    # However, _infer_time_range currently doesn't have a flag to prevent fallback.
                    # We should probably trust _infer_time_range only if it parses filename.

                    stat = file_path.stat()
                    record_count = (
                        _read_parquet_record_count(file_path)
                        if read_counts and not is_dom_type
                        else None
                    )
                    entries.append(
                        CatalogEntry(
                            symbol=symbol,
                            data_type=data_type,
                            start=start,
                            end=end,
                            path=file_path,
                            size_bytes=stat.st_size,
                            updated_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                            record_count=record_count,
                        )
                    )

                if entries:
                    entries.sort(key=_catalog_sort_key)
                    symbol_map = index.setdefault(data_type, {})
                    if symbol in symbol_map:
                        merged = symbol_map[symbol] + entries
                        merged.sort(key=_catalog_sort_key)
                        symbol_map[symbol] = merged
                    else:
                        symbol_map[symbol] = entries

        return index, refreshed_at

    def _scan_directory_structure(self) -> tuple[dict[str, Any], datetime]:
        refreshed_at = datetime.now(timezone.utc)
        base_path = self._base_path
        data_types: dict[str, Any] = {
            "kline": {"intervals": []},
            "dom": False,
            "dom_metrics": False,
        }
        intervals: set[str] = set()
        symbols: set[str] = set()

        if base_path.exists():
            for data_type_dir in base_path.iterdir():
                if not data_type_dir.is_dir():
                    continue
                data_type_name = data_type_dir.name
                data_type_key = data_type_name.casefold()
                if data_type_key == "dom":
                    data_types["dom"] = True
                elif data_type_key == "dom_metrics":
                    data_types["dom_metrics"] = True
                else:
                    interval = _interval_from_data_type(data_type_name)
                    if interval:
                        intervals.add(interval)

                for symbol_dir in data_type_dir.iterdir():
                    if symbol_dir.is_dir():
                        symbols.add(_normalise_symbol_directory(symbol_dir.name))

        interval_list = sorted(intervals)
        data_types["kline"]["intervals"] = interval_list
        snapshot = {
            "data_types": data_types,
            "symbols": sorted(symbols),
            "intervals": interval_list,
        }
        return snapshot, refreshed_at


def _normalise_symbol_directory(name: str) -> str:
    trimmed = name.strip()
    if trimmed.startswith("symbol="):
        trimmed = trimmed.split("=", 1)[1]
    return trimmed


def _interval_from_data_type(name: str) -> str | None:
    cleaned = name.strip()
    if not cleaned:
        return None
    match = re.match(r"^(?:bar_|kline_)?(\d+)([smhdwMyY])$", cleaned)
    if not match:
        return None
    magnitude, unit = match.groups()
    if unit in {"y", "Y"}:
        normalized_unit = "y"
    elif unit == "M":
        normalized_unit = "M"
    else:
        normalized_unit = unit.lower()
    return f"{magnitude}{normalized_unit}"


def _catalog_sort_key(entry: CatalogEntry) -> tuple[datetime, datetime]:
    start = entry.start or datetime.min.replace(tzinfo=timezone.utc)
    return start, entry.updated_at


def _infer_time_range(
    file_path: Path, base_path: Path
) -> tuple[datetime | None, datetime | None]:
    """Infer the time range covered by ``file_path``.

    The function first attempts to parse timestamps from the relative path of the
    file.
    """

    try:
        relative = file_path.relative_to(base_path)
        relative_str = relative.as_posix()
    except ValueError:  # pragma: no cover - defensive fallback
        relative_str = file_path.name

    start, end = _parse_time_range(relative_str)
    if start is not None or end is not None:
        return start, end

    return None, None


def _parse_time_range(stem: str) -> tuple[datetime | None, datetime | None]:
    """Attempt to parse start/end timestamps from a filename stem."""

    date_match = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", stem)
    if date_match:
        try:
            parsed = datetime.strptime(date_match.group(0), "%Y-%m-%d")
        except ValueError:
            parsed = datetime.strptime("/".join(date_match.groups()), "%Y/%m/%d")
        parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed, parsed

    month_match = re.search(r"(?<!\d)(\d{4})(\d{2})(?!\d)", stem)
    if month_match:
        year = int(month_match.group(1))
        month = int(month_match.group(2))
        if 1 <= month <= 12:
            start = datetime(year, month, 1, tzinfo=timezone.utc)
            last_day = calendar.monthrange(year, month)[1]
            end = datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc)
            return start, end

    timestamps: list[datetime] = []
    for token in _tokenize(stem):
        parsed = _parse_timestamp(token)
        if parsed is not None:
            timestamps.append(parsed)
        if len(timestamps) == 2:
            break

    if not timestamps:
        return None, None
    if len(timestamps) == 1:
        return timestamps[0], timestamps[0]
    return timestamps[0], timestamps[1]


def _tokenize(value: str) -> Iterable[str]:
    token = []
    for char in value:
        if char.isalnum() or char in {":", "-"}:
            token.append(char)
        else:
            if token:
                yield "".join(token)
                token.clear()
    if token:
        yield "".join(token)


def _parse_timestamp(token: str) -> datetime | None:
    token = token.strip()
    if not token:
        return None

    candidates = [
        "%Y%m%d%H%M%S",
        "%Y%m%d%H%M",
        "%Y%m%d",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d_%H-%M-%S",
        "%Y-%m-%d",
    ]

    for fmt in candidates:
        try:
            parsed = datetime.strptime(token, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=timezone.utc)

    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_timestamp(value: Any, timestamp_type: Any | None = None) -> datetime | None:
    """Convert parquet statistics values into timezone-aware datetimes."""

    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    if timestamp_type is not None:
        try:  # pragma: no cover - optional dependency at runtime
            import pyarrow as pa  # type: ignore
        except Exception:  # pragma: no cover - pyarrow missing
            pa = None  # type: ignore[assignment]
        if pa is not None:
            try:
                scalar = pa.scalar(value, type=timestamp_type)
            except Exception:  # pragma: no cover - defensive
                scalar = None
            if scalar is not None:
                for attr in ("as_py", "to_pydatetime"):
                    converter = getattr(scalar, attr, None)
                    if callable(converter):
                        try:
                            result = converter()
                        except Exception:  # pragma: no cover - defensive
                            continue
                        if isinstance(result, datetime):
                            return (
                                result
                                if result.tzinfo
                                else result.replace(tzinfo=timezone.utc)
                            )

    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):
        try:
            result = to_pydatetime()
        except Exception:  # pragma: no cover - defensive
            result = None
        if isinstance(result, datetime):
            return result if result.tzinfo else result.replace(tzinfo=timezone.utc)

    as_py = getattr(value, "as_py", None)
    if callable(as_py):
        try:
            result = as_py()
        except Exception:  # pragma: no cover - defensive
            result = None
        if isinstance(result, datetime):
            return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
        if isinstance(result, str):
            return _parse_timestamp(result)

    if isinstance(value, str):
        return _parse_timestamp(value)

    return None


@dataclass(slots=True)
class BackfillJob:
    """Represents a market data backfill task."""

    id: str
    symbol: str
    data_type: str
    start: datetime
    end: datetime
    status: str = "pending"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    attempts: int = 0
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    max_logs: int = 200

    def to_dict(self) -> dict[str, Any]:
        """Serialize the job for API responses."""

        return {
            "id": self.id,
            "symbol": self.symbol,
            "data_type": self.data_type,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "status": self.status,
            "attempts": self.attempts,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "error": self.error,
            "metadata": dict(self.metadata),
            "logs": list(self.logs),
        }


class BackfillJobNotFound(KeyError):
    """Raised when a job lookup fails."""


class BackfillManager:
    """Coordinate market data backfill job scheduling and execution."""

    def __init__(
        self,
        queue: TaskQueue | None = None,
        *,
        catalog: MarketDataCatalog | None = None,
        websocket_hub: WebSocketHub | None = None,
        publisher: "PubSubChannelType | None" = None,
        retention_ttl_seconds: float | None = None,
        max_retained_jobs: int | None = None,
    ) -> None:
        self._queue: TaskQueue | None = queue
        self._catalog: MarketDataCatalog | None = catalog
        self._jobs: dict[str, BackfillJob] = {}
        self._lock = asyncio.Lock()
        self._websocket_hub: WebSocketHub | None = websocket_hub
        self._publisher: "PubSubChannelType | None" = publisher
        self._retention_ttl_seconds: float = float(retention_ttl_seconds or 86400.0)
        self._max_retained_jobs: int = int(max_retained_jobs or 2000)
        self._retry_backoff: dict[str, tuple[int, datetime | None]] = {}
        self._retry_failures: dict[str, int] = {}
        self._suppressed_until: dict[str, datetime | None] = {}
        self._max_empty_attempts: int = 5

    @property
    def has_queue(self) -> bool:
        """Return ``True`` when a task queue is configured."""

        return self._queue is not None

    def set_websocket_hub(self, hub: WebSocketHub | None) -> None:
        """Attach ``hub`` for broadcasting job lifecycle events."""

        self._websocket_hub = hub

    def set_publisher(self, publisher: "PubSubChannelType | None") -> None:
        """Attach ``publisher`` for emitting Redis backfill events."""

        self._publisher = publisher

    async def enqueue_backfill(
        self,
        symbol: str,
        data_type: str,
        start: datetime,
        end: datetime,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> BackfillJob:
        """Create a new job and place it onto the queue if configured."""

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        if end_utc < start_utc:
            raise ValueError("end must be greater than or equal to start")

        key = f"{symbol}::{data_type}"
        suppressed = key in self._suppressed_until
        if suppressed:
            raise ValueError(f"Backfill suppressed for {key}")

        job = BackfillJob(
            id=uuid4().hex,
            symbol=symbol,
            data_type=data_type,
            start=start_utc,
            end=end_utc,
            metadata=dict(metadata or {}),
        )

        async with self._lock:
            self._jobs[job.id] = job
            self._cleanup_jobs()

        await self._publish_backfill_event(
            job,
            progress={"status": "pending", "message": "Backfill job enqueued"},
        )

        if self._queue is not None:
            payload = {
                "job_id": job.id,
                "symbol": job.symbol,
                "data_type": job.data_type,
                "start": job.start.isoformat(),
                "end": job.end.isoformat(),
                "metadata": job.metadata,
            }
            await self._queue.enqueue(payload, message_id=job.id)

        return job

    async def list_jobs(self) -> list[BackfillJob]:
        """Return all tracked jobs sorted from newest to oldest."""

        async with self._lock:
            self._cleanup_jobs()
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda job: job.created_at, reverse=True)
        return jobs

    async def get_job(self, job_id: str) -> BackfillJob:
        """Return the job with ``job_id`` or raise :class:`BackfillJobNotFound`."""

        async with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise BackfillJobNotFound(job_id)
        return job

    async def find_job(
        self,
        symbol: str,
        data_type: str,
        start: datetime,
        end: datetime,
        *,
        statuses: Iterable[str] | None = None,
    ) -> BackfillJob | None:
        """Return an existing job matching the criteria when available."""

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        if end_utc < start_utc:
            raise ValueError("end must be greater than or equal to start")

        status_filter = set(statuses or {"pending", "running"})
        async with self._lock:
            for job in self._jobs.values():
                if job.symbol != symbol or job.data_type != data_type:
                    continue
                if job.start != start_utc or job.end != end_utc:
                    continue
                if status_filter and job.status not in status_filter:
                    continue
                return job
        return None

    async def run_backfill_job(
        self,
        job_id: str,
        *,
        runner: Callable[[BackfillJob], Awaitable[dict[str, Any] | None]] | None = None,
    ) -> BackfillJob:
        """Execute a job using ``runner`` and update its status."""

        job = await self.get_job(job_id)
        LOGGER.info(
            "Starting backfill job %s for %s %s from %s to %s",
            job.id,
            job.symbol,
            job.data_type,
            job.start.isoformat(),
            job.end.isoformat(),
        )
        await self._update_job(job, status="running", attempts=job.attempts + 1, error=None)

        try:
            result = None
            if runner is not None:
                result = await runner(job)
        except Exception as exc:
            await self._update_job(job, status="failed", error=str(exc))
            raise

        await self._update_job(job, status="completed", error=None, metadata=result)

        if self._catalog is not None:
            await self._catalog.refresh_catalog_for(
                job.symbol,
                job.data_type,
                read_counts=False,
            )

        return job

    async def run_backfill_job_with_service(
        self,
        job_id: str,
        *,
        client: "MarketDataServiceClient",
        storage: "HistoricalDataProviderType | None" = None,
    ) -> BackfillJob:
        """Execute ``job_id`` by fetching bars from the market data service."""

        catalog_base = (
            self._catalog.base_path if self._catalog is not None else Path("data/market-data")
        )

        provider = storage
        if provider is None:
            if _RuntimeHistoricalDataProvider is None:
                raise RuntimeError(
                    "pyarrow is required to persist backfill data; install it before enabling backfill"
                )
            try:
                provider = _RuntimeHistoricalDataProvider(catalog_base)
            except Exception as exc:  # pragma: no cover - requires pyarrow at runtime
                raise RuntimeError(
                    "pyarrow is required to persist backfill data; install it before enabling backfill"
                ) from exc

        async def _runner(job: BackfillJob) -> dict[str, Any]:
            # Use a key specific to the job range to avoid throttling subsequent chunks
            # when previous chunks return empty (e.g. during a sparse backfill).
            key = f"{job.symbol}::{job.data_type}::{job.start.isoformat()}::{job.end.isoformat()}"
            now = datetime.now(timezone.utc)
            state = self._retry_backoff.get(key)
            if state is not None:
                attempt, next_allowed = state
                if next_allowed is not None and now < next_allowed:
                    await self.append_log(job.id, "Historical fetch throttled due to cooldown")
                    return {
                        "file_path": None,
                        "record_count": 0,
                        "timeframe": job.data_type,
                        "source_start": job.start.isoformat(),
                        "source_end": job.end.isoformat(),
                        "throttled": True,
                        "attempt": attempt,
                        "next_allowed": next_allowed.isoformat(),
                    }
            LOGGER.info(
                "Issuing historical fetch for job %s (%s %s from %s to %s)",
                job.id,
                job.symbol,
                job.data_type,
                job.start.isoformat(),
                job.end.isoformat(),
            )
            await self.append_log(job.id, "Requesting historical bars from market data service")

            response = await client.fetch_historical(
                symbol=job.symbol,
                timeframe=job.data_type,
                start=job.start,
                end=job.end,
                source="ib",
            )

            bars = response.items
            record_count = len(bars)
            timeframe = response.timeframe or job.data_type
            bar_timestamps: list[datetime] = []
            for bar in bars:
                timestamp = getattr(bar, "timestamp", None)
                if isinstance(timestamp, datetime):
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=timezone.utc)
                    else:
                        timestamp = timestamp.astimezone(timezone.utc)
                    bar_timestamps.append(timestamp)
            if bar_timestamps:
                bar_timestamps.sort()
                source_start = bar_timestamps[0].isoformat()
                source_end = bar_timestamps[-1].isoformat()
            else:
                source_start = response.start.isoformat() if response.start else None
                source_end = response.end.isoformat() if response.end else None

            if not bars:
                prev_attempt = state[0] if state is not None else 0
                delay = min(600, 15 * (2 ** prev_attempt))
                self._retry_backoff[key] = (prev_attempt + 1, now + timedelta(seconds=delay))
                prev_failures = self._retry_failures.get(key, 0)
                next_failures = prev_failures + 1
                self._retry_failures[key] = next_failures
                await self.append_log(job.id, "Downstream service returned no bars")
                if next_failures >= self._max_empty_attempts:
                    self._suppressed_until[key] = None
                    await self.append_log(job.id, f"Backfill suppressed after {next_failures} empty attempts")
                    raise RuntimeError("Backfill suppressed due to repeated empty results")
                return {
                    "file_path": None,
                    "record_count": 0,
                    "timeframe": timeframe,
                    "source_start": source_start,
                    "source_end": source_end,
                    "attempt": prev_attempt + 1,
                    "next_allowed": (now + timedelta(seconds=delay)).isoformat(),
                }

            payload = [
                {
                    "symbol": job.symbol,
                    "timestamp": bar.timestamp,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                }
                for bar in bars
            ]

            file_path = await provider.cache_bars(job.symbol, payload, timeframe=job.data_type)
            await self.append_log(job.id, f"Persisted {record_count} bars to {file_path}")
            LOGGER.info(
                "Persisted %s bars for job %s to %s",
                record_count,
                job.id,
                file_path,
            )
            self._retry_backoff.pop(key, None)
            self._retry_failures.pop(key, None)
            self._suppressed_until.pop(key, None)
            return {
                "file_path": str(file_path),
                "record_count": record_count,
                "timeframe": timeframe,
                "source_start": source_start,
                "source_end": source_end,
            }

        return await self.run_backfill_job(job_id, runner=_runner)

    async def append_log(self, job_id: str, message: str) -> BackfillJob:
        """Append a log message to ``job_id``."""

        job = await self.get_job(job_id)
        async with self._lock:
            if job.max_logs > 0 and len(job.logs) >= job.max_logs:
                job.logs.pop(0)
            job.logs.append(message)
            job.updated_at = datetime.now(timezone.utc)
        await self._publish_backfill_event(
            job,
            progress={"status": "info", "message": message},
        )
        return job

    async def fail_job(self, job_id: str, message: str) -> BackfillJob:
        """Mark ``job_id`` as failed with ``message`` and log the reason."""

        job = await self.append_log(job_id, message)
        await self._update_job(job, status="failed", error=message)
        return job

    async def _update_job(
        self,
        job: BackfillJob,
        *,
        status: str | None = None,
        attempts: int | None = None,
        error: str | None | object = _SENTINEL,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        progress: Mapping[str, Any] | None = None
        async with self._lock:
            if status is not None:
                job.status = status
            if attempts is not None:
                job.attempts = attempts
            if error is not _SENTINEL:
                job.error = error  # type: ignore[assignment]
            if metadata:
                job.metadata.update(metadata)
            job.updated_at = datetime.now(timezone.utc)
            if status is not None:
                progress = self._progress_for_status(job)

        await self._publish_backfill_event(job, progress=progress)

    def _progress_for_status(self, job: BackfillJob) -> Mapping[str, Any]:
        if job.status == "running":
            return {"status": "running", "message": "Backfill job is running"}
        if job.status == "completed":
            return {"status": "completed", "message": "Backfill job completed"}
        if job.status == "failed":
            error = job.error or "Backfill job failed"
            return {"status": "failed", "message": f"Backfill job failed: {error}"}
        return {
            "status": job.status,
            "message": f"Backfill job status updated to {job.status}",
        }

    async def _publish_backfill_event(
        self,
        job: BackfillJob,
        *,
        progress: Mapping[str, Any] | None = None,
    ) -> None:
        hub = self._websocket_hub
        publisher = self._publisher
        if hub is None and publisher is None:
            return
        from .websocket import MARKET_DATA_BACKFILL_TOPIC_PREFIX

        job_payload = job.to_dict()
        job_payload["executed"] = job.status == "completed"
        if job.status == "failed" and job.error:
            job_payload["error"] = job.error
        if progress is not None:
            job_payload["progress"] = dict(progress)
        event_payload = {
            "job": job_payload,
            "progress": dict(progress) if progress is not None else None,
        }
        channel = f"{MARKET_DATA_BACKFILL_TOPIC_PREFIX}.{job.id}"
        tasks: list[Awaitable[Any]] = []
        if hub is not None:
            tasks.append(hub.broadcast(channel, event_payload))
        if publisher is not None:
            tasks.append(publisher.publish(channel, event_payload))
        if tasks:
            await asyncio.gather(*tasks)
        async with self._lock:
            self._cleanup_jobs()

    def _cleanup_jobs(self) -> None:
        ttl = max(0.0, float(self._retention_ttl_seconds))
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=ttl) if ttl > 0.0 else None
        keep_pending = {"pending", "running"}
        if not self._jobs:
            return
        items = list(self._jobs.values())
        items.sort(key=lambda j: j.updated_at)
        remove_ids: list[str] = []
        if cutoff is not None:
            for job in items:
                if job.status in keep_pending:
                    continue
                if job.updated_at < cutoff:
                    remove_ids.append(job.id)
        remaining = [j for j in items if j.id not in remove_ids]
        overflow = len(remaining) - max(1, int(self._max_retained_jobs))
        if overflow > 0:
            for job in remaining[:overflow]:
                if job.status in keep_pending:
                    continue
                remove_ids.append(job.id)
        for job_id in remove_ids:
            self._jobs.pop(job_id, None)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class MarketDataBarPayload(BaseModel):
    """Representation of a single market data bar returned by the service."""

    model_config = ConfigDict(extra="ignore")

    timestamp: datetime = Field(..., description="Timestamp of the bar in UTC")
    open: float = Field(..., description="Open price")
    high: float = Field(..., description="High price")
    low: float = Field(..., description="Low price")
    close: float = Field(..., description="Close price")
    volume: float | None = Field(None, description="Traded volume for the interval")


class MarketDataHistoricalBarPayload(MarketDataBarPayload):
    end: datetime | None = None
    is_closed: bool | None = None


class MarketDataRangeResponse(BaseModel):
    """Payload returned when querying raw historical bars."""

    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(..., description="Symbol identifier")
    timeframe: str = Field(..., description="Timeframe of the cached data")
    count: int = Field(..., ge=0, description="Number of bars returned")
    items: list[MarketDataHistoricalBarPayload] = Field(
        default_factory=list,
        description="Collection of bar entries from the downstream service",
    )
    start: datetime | None = Field(
        None, description="Inclusive start bound echoed by the downstream service"
    )
    end: datetime | None = Field(
        None, description="Inclusive end bound echoed by the downstream service"
    )


class MarketDataKlineResponse(BaseModel):
    """Payload returned for aggregated kline queries."""

    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(..., description="Symbol identifier")
    timeframe: str = Field(..., description="Source timeframe used for aggregation")
    interval_seconds: int = Field(..., gt=0, description="Aggregation interval")
    duration_seconds: int = Field(..., gt=0, description="Requested duration")
    count: int = Field(..., ge=0, description="Number of aggregated buckets")
    items: list[MarketDataBarPayload] = Field(
        default_factory=list,
        description="Collection of aggregated bar entries",
    )
    end: datetime | None = Field(
        None, description="End timestamp echoed by the downstream service"
    )


class MarketDataAvailability(BaseModel):
    """Availability metadata for cached historical data."""

    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(..., description="Symbol identifier")
    data_type: str = Field(..., description="Underlying data type (timeframe)")
    file_count: int = Field(..., ge=0, description="Number of files contributing")
    total_size: int = Field(..., ge=0, description="Total disk usage in bytes")
    start: datetime | None = Field(
        None, description="Earliest timestamp available for the symbol"
    )
    end: datetime | None = Field(
        None, description="Latest timestamp available for the symbol"
    )
    status: str = Field(
        "ready",
        description="State of the cached data (ready, missing, unknown)",
    )
    suggested_start: datetime | None = Field(
        None,
        description="Recommended backfill start when data is missing",
    )
    suggested_end: datetime | None = Field(
        None,
        description="Recommended backfill end when data is missing",
    )
    pending_backfill: bool = Field(
        False, description="Whether an automatic backfill job was enqueued"
    )
    backfill_job_id: str | None = Field(
        None, description="Identifier of the enqueued backfill job, if any"
    )


class MarketLatestBarResponse(BaseModel):
    """Latest bar snapshot returned from the streaming market data service."""

    model_config = ConfigDict(extra="allow")

    status: str = Field("ok", description="Snapshot status (ok, no_data, ...)" )
    reason: str | None = Field(None, description="Optional reason when status != ok")
    timestamp: datetime | None = Field(
        None, description="Timestamp of the bar in UTC"
    )
    open: float | None = Field(None, description="Open price")
    high: float | None = Field(None, description="High price")
    low: float | None = Field(None, description="Low price")
    close: float | None = Field(None, description="Close price")
    volume: float | None = Field(None, description="Volume for the interval")
    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the market data service"
    )


class MarketLatestDOMResponse(BaseModel):
    """Level 2 order book snapshot returned by the market data service."""

    model_config = ConfigDict(extra="allow")

    status: str = Field("ok", description="Snapshot status (ok, no_data, ...)")
    reason: str | None = Field(None, description="Optional reason when status != ok")
    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    timestamp: datetime | None = Field(
        None, description="Timestamp of the DOM snapshot in UTC"
    )
    bids: list[dict[str, Any]] = Field(default_factory=list)
    asks: list[dict[str, Any]] = Field(default_factory=list)
    depth: int = Field(..., description="Number of price levels included")
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the market data service"
    )


class MarketLatestTickerResponse(BaseModel):
    """Real-time ticker snapshot returned by the market data service."""

    model_config = ConfigDict(extra="allow")

    status: str = Field("ok", description="Snapshot status (ok, no_data, ...)")
    reason: str | None = Field(None, description="Optional reason when status != ok")
    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    timestamp: datetime | None = Field(
        None, description="Timestamp for the latest update"
    )
    bid: float | None = Field(None, description="Latest bid price")
    ask: float | None = Field(None, description="Latest ask price")
    last: float | None = Field(None, description="Most recent trade price")
    close: float | None = Field(None, description="Previous closing price")
    bid_size: float | None = Field(None, description="Bid size")
    ask_size: float | None = Field(None, description="Ask size")
    last_size: float | None = Field(None, description="Trade size at the last price")
    mid_price: float | None = Field(None, description="Computed mid price")
    spread: float | None = Field(None, description="Bid/ask spread")
    open: float | None = Field(None, description="Session open price")
    high: float | None = Field(None, description="Session high price")
    low: float | None = Field(None, description="Session low price")
    volume: float | None = Field(None, description="Session volume")
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the market data service"
    )


class MarketDataSubscriptionStartRequest(BaseModel):
    """Request payload for creating or updating a streaming subscription."""

    subscription_id: str | None = Field(
        None, min_length=1, description="Existing subscription identifier"
    )
    owner_id: str | None = Field(
        None, min_length=1, description="Logical owner of the subscription"
    )
    source: str = Field(..., min_length=1, description="Originator of the request")
    symbol: str = Field(..., min_length=1, description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    local_symbol: str | None = Field(None, description="Local symbol override")
    enable_dom: bool = Field(True, description="Whether to stream DOM updates")
    enable_ticker: bool = Field(True, description="Whether to stream tick updates")
    enable_latest_price: bool = Field(
        False, description="Whether to stream latest price updates"
    )
    enable_bars: bool = Field(False, description="Whether to stream bars")
    depth_rows: int | None = Field(None, ge=1, description="DOM depth to request")
    dom_channel: str | None = Field(None, description="Override Redis DOM channel")
    ticker_channel: str | None = Field(
        None, description="Override Redis ticker channel"
    )
    bar_channel: str | None = Field(
        None, description="Override Redis bar channel"
    )
    dom_throttle_seconds: float | None = Field(
        None, ge=0, description="Throttle interval for DOM updates"
    )
    ticker_throttle_seconds: float | None = Field(
        None, ge=0, description="Throttle interval for ticker updates"
    )
    bar_throttle_seconds: float | None = Field(
        None, ge=0, description="Throttle interval for bar updates"
    )
    ticker_snapshot: bool = Field(False, description="Request a snapshot tick")
    bar_size: str | None = Field(None, description="Bar size (e.g. 1 min)")
    bar_timeframe: str | None = Field(
        None, description="Bar timeframe (e.g. bar_1m)"
    )
    bar_duration: str | None = Field(None, description="Historical duration to load")
    bar_what_to_show: str | None = Field(
        None, description="IB whatToShow argument for bars"
    )
    bar_use_rth: bool | None = Field(None, description="Limit bars to regular trading")
    metadata: dict[str, Any] | None = Field(None, description="Arbitrary metadata")
    contract: dict[str, Any] | None = Field(
        None, description="Pre-resolved IB contract descriptor"
    )
    force_restart: bool = Field(
        False, description="Force restart existing matching streams instead of attaching"
    )

    @model_validator(mode="after")
    def _validate_bar_timeframe(self) -> "MarketDataSubscriptionStartRequest":
        if self.enable_bars and not str(self.bar_timeframe or "").strip():
            raise ValueError("bar_timeframe is required when enable_bars=True")
        return self

    def to_payload(self) -> dict[str, Any]:
        """Serialize the request for downstream HTTP transport."""

        allowed_fields = {
            "subscription_id",
            "owner_id",
            "source",
            "symbol",
            "sec_type",
            "exchange",
            "currency",
            "local_symbol",
            "enable_dom",
            "enable_ticker",
            "enable_latest_price",
            "enable_bars",
            "depth_rows",
            "dom_channel",
            "ticker_channel",
            "bar_channel",
            "dom_throttle_seconds",
            "ticker_throttle_seconds",
            "bar_throttle_seconds",
            "ticker_snapshot",
            "bar_size",
            "bar_timeframe",
            "bar_duration",
            "bar_what_to_show",
            "bar_use_rth",
            "metadata",
            "contract",
            "force_restart",
        }
        payload = self.model_dump(include=allowed_fields, exclude_none=True)

        return payload


class MarketDataSymbolState(BaseModel):
    """Metadata describing the resolved instrument identifiers."""

    model_config = ConfigDict(extra="allow")

    symbol: str = Field(..., description="Canonical instrument symbol")
    sec_type: str | None = Field(None, description="Resolved security type")
    exchange: str | None = Field(None, description="Resolved exchange code")
    currency: str | None = Field(None, description="Trading currency")
    local_symbol: str | None = Field(None, description="Broker specific local symbol")
    simplified: str | None = Field(
        None,
        description="Whitespace-free uppercase variant used for grouping and lookups",
    )


class MarketDataSnapshotEntry(BaseModel):
    """Normalized real-time snapshot entry returned by the market data service."""

    model_config = ConfigDict(extra="allow")

    stream: str | None = Field(
        None, description="Canonical stream identifier associated with the snapshot"
    )
    status: str | None = Field(None, description="Status reported by the downstream service")
    reason: str | None = Field(
        None, description="Optional reason supplied when ``status`` is not successful"
    )
    subscription_id: str | None = Field(
        None, description="Subscription identifier echoed by the downstream service"
    )
    symbol: str | None = Field(None, description="Symbol identifier resolved for the snapshot")
    timestamp: datetime | None = Field(
        None, description="Timestamp associated with the source payload"
    )
    received_at: datetime | None = Field(
        None, description="Timestamp when the service processed the snapshot"
    )
    owner_id: str | None = Field(None, description="Logical owner attributed to the snapshot")
    source: str | None = Field(None, description="Source component publishing the snapshot")
    payload: Any = Field(
        None, description="Latest payload published for the associated stream"
    )
    metadata: dict[str, Any] | None = Field(
        None,
        description="Additional metadata describing the snapshot payload",
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags advertised for the stream snapshot"
    )
    attachments: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Additional attachments associated with the snapshot entry",
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_payload(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive fast path
            return value
        if isinstance(value, Mapping):
            data = dict(value)

            metadata = data.get("metadata")
            if isinstance(metadata, Mapping):
                data["metadata"] = dict(metadata)

            features = data.get("features")
            if isinstance(features, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features.items()
                }

            attachments_value = data.get("attachments")
            attachments: list[dict[str, Any]] = []
            if isinstance(attachments_value, Mapping):
                attachments.append(dict(attachments_value))
            elif isinstance(attachments_value, Sequence) and not isinstance(
                attachments_value, (str, bytes, bytearray)
            ):
                for item in attachments_value:
                    if isinstance(item, Mapping):
                        attachments.append(dict(item))
                    elif item is not None:
                        attachments.append({"value": item})
            elif attachments_value is not None:
                attachments.append({"value": attachments_value})
            if attachments:
                data["attachments"] = attachments
            elif "attachments" in data:
                data.pop("attachments")

            payload = data.get("payload", _SENTINEL)
            if payload is not _SENTINEL:
                normalized_payload: Any = payload
                if isinstance(payload, Mapping):
                    normalized_payload = {
                        key: dict(val) if isinstance(val, Mapping) else val
                        for key, val in payload.items()
                    }
                elif isinstance(payload, Sequence) and not isinstance(
                    payload, (str, bytes, bytearray)
                ):
                    normalized_payload = [
                        dict(item) if isinstance(item, Mapping) else item for item in payload
                    ]
                data["payload"] = normalized_payload
            else:
                recognized = {
                    "stream",
                    "status",
                    "reason",
                    "subscription_id",
                    "subscription",
                    "subscription_state",
                    "symbol",
                    "timestamp",
                    "received_at",
                    "owner_id",
                    "source",
                    "features",
                    "attachments",
                    "metadata",
                    "capabilities",
                }
                payload_mapping: dict[str, Any] = {}
                for key in list(data.keys()):
                    if key in recognized:
                        continue
                    payload_mapping[key] = data.pop(key)
                if payload_mapping:
                    data["payload"] = {
                        key: dict(val) if isinstance(val, Mapping) else val
                        for key, val in payload_mapping.items()
                    }

            for field in ("timestamp", "received_at"):
                raw_value = data.get(field)
                if isinstance(raw_value, datetime):
                    if raw_value.tzinfo is None:
                        data[field] = raw_value.replace(tzinfo=timezone.utc)
                    continue
                if isinstance(raw_value, str):
                    parsed = _parse_timestamp(raw_value)
                    if parsed is not None:
                        data[field] = parsed
                    else:
                        data.pop(field, None)

            stream_value = data.get("stream")
            if isinstance(stream_value, str):
                stripped = stream_value.strip()
                data["stream"] = stripped or None

            status_value = data.get("status")
            if isinstance(status_value, str):
                data["status"] = status_value.strip() or None

            reason_value = data.get("reason")
            if isinstance(reason_value, str):
                data["reason"] = reason_value.strip() or None

            subscription_id = data.get("subscription_id")
            if isinstance(subscription_id, str):
                data["subscription_id"] = subscription_id.strip() or None

            symbol_value = data.get("symbol")
            if isinstance(symbol_value, str):
                data["symbol"] = symbol_value.strip() or None

            owner_value = data.get("owner_id")
            if isinstance(owner_value, str):
                data["owner_id"] = owner_value.strip() or None

            source_value = data.get("source")
            if isinstance(source_value, str):
                data["source"] = source_value.strip() or None

            return data
        if value is None:
            return {}
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return {"payload": [item for item in value]}
        return {"payload": value}


class MarketDataSnapshotHistoricalEntry(BaseModel):
    """Historical bootstrap payload returned alongside subscription snapshots."""

    model_config = ConfigDict(extra="allow")

    stream: str | None = Field(
        None, description="Canonical stream identifier associated with the snapshot"
    )
    status: str | None = Field(None, description="Status reported by the downstream service")
    reason: str | None = Field(
        None, description="Optional reason supplied when ``status`` is not successful"
    )
    subscription_id: str | None = Field(
        None, description="Subscription identifier echoed by the downstream service"
    )
    symbol: str | None = Field(None, description="Symbol identifier resolved for the snapshot")
    received_at: datetime | None = Field(
        None, description="Timestamp when the service processed the snapshot"
    )
    owner_id: str | None = Field(None, description="Logical owner attributed to the snapshot")
    source: str | None = Field(None, description="Source component publishing the snapshot")
    bars: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Historical bar snapshots returned during bootstrap",
    )
    metadata: dict[str, Any] | None = Field(
        None,
        description="Additional metadata describing the historical payload",
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags advertised for the historical snapshot"
    )
    attachments: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Additional attachments associated with the snapshot entry",
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_payload(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive fast path
            return value
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            bars: list[Any] = []
            for item in value:
                if isinstance(item, Mapping):
                    bars.append(dict(item))
                else:
                    bars.append(item)
            return {"bars": bars}
        if isinstance(value, Mapping):
            data = dict(value)
            metadata = data.get("metadata")
            if isinstance(metadata, Mapping):
                data["metadata"] = dict(metadata)

            features = data.get("features")
            if isinstance(features, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features.items()
                }

            attachments_value = data.get("attachments")
            attachments: list[dict[str, Any]] = []
            if isinstance(attachments_value, Mapping):
                attachments.append(dict(attachments_value))
            elif isinstance(attachments_value, Sequence) and not isinstance(
                attachments_value, (str, bytes, bytearray)
            ):
                for item in attachments_value:
                    if isinstance(item, Mapping):
                        attachments.append(dict(item))
                    elif item is not None:
                        attachments.append({"value": item})
            elif attachments_value is not None:
                attachments.append({"value": attachments_value})
            if attachments:
                data["attachments"] = attachments
            elif "attachments" in data:
                data.pop("attachments")

            payload = data.get("payload")
            if isinstance(payload, Sequence) and not isinstance(
                payload, (str, bytes, bytearray)
            ):
                payload_bars: list[Any] = []
                for item in payload:
                    if isinstance(item, Mapping):
                        payload_bars.append(dict(item))
                    else:
                        payload_bars.append(item)
                data.setdefault("bars", payload_bars)
                data.pop("payload", None)

            bars_obj = data.get("bars")
            if isinstance(bars_obj, Sequence) and not isinstance(
                bars_obj, (str, bytes, bytearray)
            ):
                data["bars"] = [
                    dict(item) if isinstance(item, Mapping) else item for item in bars_obj
                ]

            for field in ("received_at",):
                raw_value = data.get(field)
                if isinstance(raw_value, datetime):
                    if raw_value.tzinfo is None:
                        data[field] = raw_value.replace(tzinfo=timezone.utc)
                    continue
                if isinstance(raw_value, str):
                    parsed = _parse_timestamp(raw_value)
                    if parsed is not None:
                        data[field] = parsed
                    else:
                        data.pop(field, None)

            stream_value = data.get("stream")
            if isinstance(stream_value, str):
                stripped = stream_value.strip()
                data["stream"] = stripped or None

            status_value = data.get("status")
            if isinstance(status_value, str):
                data["status"] = status_value.strip() or None

            reason_value = data.get("reason")
            if isinstance(reason_value, str):
                data["reason"] = reason_value.strip() or None

            subscription_id = data.get("subscription_id")
            if isinstance(subscription_id, str):
                data["subscription_id"] = subscription_id.strip() or None

            symbol_value = data.get("symbol")
            if isinstance(symbol_value, str):
                data["symbol"] = symbol_value.strip() or None

            owner_value = data.get("owner_id")
            if isinstance(owner_value, str):
                data["owner_id"] = owner_value.strip() or None

            source_value = data.get("source")
            if isinstance(source_value, str):
                data["source"] = source_value.strip() or None

            return data
        return value


class MarketDataSubscriptionSubscriber(BaseModel):
    """Represents a subscriber attached to a market data stream."""

    model_config = ConfigDict(extra="allow")

    owner_id: str = Field(..., description="Logical owner of the subscription")
    source: str | None = Field(None, description="Originator of the subscription")
    stream: str | None = Field(None, description="Stream identifier the subscriber is attached to")
    subscribed_at: datetime | str | int | float | None = Field(
        None, description="Timestamp when the subscription started"
    )
    pushed_at: datetime | str | int | float | None = Field(
        None, description="Timestamp of the last push to this subscriber"
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Arbitrary metadata associated with the subscriber"
    )


class MarketDataSubscriptionResponse(BaseModel):
    """Response payload returned by the subscription start endpoint."""

    model_config = ConfigDict(extra="allow")

    status: str = Field(
        ..., description="Indicates whether the stream was created or reused"
    )
    symbol: str | None = Field(
        None, description="Canonical symbol associated with the subscription"
    )
    symbol_state: MarketDataSymbolState | None = Field(
        None, description="Resolved symbol metadata including simplified variants"
    )
    enable_dom: bool | None = Field(
        None, description="Indicates whether DOM streaming is currently enabled"
    )
    enable_ticker: bool | None = Field(
        None, description="Indicates whether ticker streaming is currently enabled"
    )
    enable_latest_price: bool | None = Field(
        None,
        description="Indicates whether latest price streaming is currently enabled",
    )
    enable_bars: bool | None = Field(
        None, description="Indicates whether bar streaming is currently enabled"
    )
    streams: dict[str, Any] | None = Field(
        None,
        description="Normalized stream metadata keyed by canonical stream identifiers",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Top level metadata describing the subscription",
    )
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the subscription",
    )
    dom_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the DOM stream",
    )
    ticker_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the ticker stream",
    )
    latest_price_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the latest price stream",
    )
    bar_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the bar stream",
    )
    stop_allowed: bool = Field(
        True, description="Whether the downstream service will accept stop requests"
    )

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionResponse":
        if isinstance(obj, Mapping):
            data = dict(obj)

            snapshots_value = data.pop("snapshots", None)
            if snapshots_value is not None and "streams" not in data:
                data["streams"] = snapshots_value

            def _normalize_stream_key(value: Any) -> str | None:
                if not isinstance(value, str):
                    return None
                token = value.strip().lower()
                if not token:
                    return None
                mapping = {
                    "latest_price": "latest_price",
                    "latest-price": "latest_price",
                    "market.price.latest": "latest_price",
                    "market_price_latest": "latest_price",
                    "latest_ticker": "ticker",
                    "ticker": "ticker",
                    "tickers": "ticker",
                    "market.ticker": "ticker",
                    "market_ticker": "ticker",
                    "latest_dom": "dom",
                    "dom": "dom",
                    "orderbook": "dom",
                    "market.dom": "dom",
                    "market_dom": "dom",
                    "book": "dom",
                    "latest_bar": "bars",
                    "bar": "bars",
                    "bars": "bars",
                    "market.bar": "bars",
                    "market.bars": "bars",
                }
                return mapping.get(token, token)

            streams_value = data.get("streams")
            if isinstance(streams_value, Mapping):
                data["streams"] = {
                    _normalize_stream_key(key) or key: (
                        dict(val) if isinstance(val, Mapping) else val
                    )
                    for key, val in streams_value.items()
                }
            elif isinstance(streams_value, Sequence) and not isinstance(
                streams_value, (str, bytes, bytearray)
            ):
                normalized_streams: dict[str, Any] = {}
                for entry in streams_value:
                    if isinstance(entry, Mapping):
                        stream_id = (
                            entry.get("stream")
                            or entry.get("stream_id")
                            or entry.get("stream_key")
                            or entry.get("stream_type")
                            or entry.get("id")
                            or entry.get("name")
                        )
                        normalized_key = _normalize_stream_key(stream_id)
                        if not normalized_key:
                            continue
                        normalized_streams[normalized_key] = dict(entry)
                data["streams"] = normalized_streams or None
            elif streams_value is not None:
                data["streams"] = {"value": streams_value}

            metadata_value = data.get("metadata")
            if isinstance(metadata_value, Mapping):
                data["metadata"] = dict(metadata_value)
            elif metadata_value is None:
                data["metadata"] = {}

            def _normalize_subscriber_collection(value: Any) -> list[Any]:
                if isinstance(value, (MarketDataSubscriptionSubscriber, MarketDataSubscriptionSubscriberView)):
                    return [value.model_dump()]
                if isinstance(value, Mapping):
                    flattened: list[Any] = []
                    for _, entries in value.items():
                        if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes, bytearray)):
                            for item in entries:
                                if isinstance(item, MarketDataSubscriptionSubscriber):
                                    flattened.append(item.model_dump())
                                elif isinstance(item, Mapping):
                                    flattened.append(dict(item))
                                else:
                                    flattened.append(item)
                        elif entries is not None:
                            if isinstance(entries, MarketDataSubscriptionSubscriber):
                                flattened.append(entries.model_dump())
                            elif isinstance(entries, Mapping):
                                flattened.append(dict(entries))
                            else:
                                flattened.append(entries)
                    return flattened
                if isinstance(value, Sequence) and not isinstance(
                    value, (str, bytes, bytearray)
                ):
                    normalized: list[Any] = []
                    for item in value:
                        if isinstance(item, (MarketDataSubscriptionSubscriber, MarketDataSubscriptionSubscriberView)):
                            normalized.append(item.model_dump())
                        elif isinstance(item, Mapping):
                            normalized.append(dict(item))
                        else:
                            normalized.append(item)
                    return normalized
                if value is None:
                    return []
                return [value]

            subscribers_value = _normalize_subscriber_collection(data.get("subscribers"))
            data["subscribers"] = subscribers_value

            dom_subscribers = _normalize_subscriber_collection(data.get("dom_subscribers"))
            ticker_subscribers = _normalize_subscriber_collection(
                data.get("ticker_subscribers")
            )
            latest_price_subscribers = _normalize_subscriber_collection(
                data.get("latest_price_subscribers")
            )
            bar_subscribers = _normalize_subscriber_collection(data.get("bar_subscribers"))

            def _filter_by_stream(
                items: Sequence[Any], stream: str
            ) -> list[dict[str, Any]]:
                filtered: list[dict[str, Any]] = []
                for entry in items:
                    source: Mapping[str, Any] | None = None
                    if isinstance(entry, Mapping):
                        source = entry
                    elif isinstance(entry, MarketDataSubscriptionSubscriber):
                        source = entry.model_dump()
                    if source is None:
                        continue
                    stream_value = source.get("stream")
                    normalized = _normalize_stream_key(stream_value)
                    if normalized is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(f".{stream}"):
                            normalized = stream
                    if normalized == stream:
                        filtered.append(dict(source))
                return filtered

            def _finalize_subscribers(
                items: Sequence[Any], default_stream: str | None
            ) -> list[dict[str, Any]]:
                finalized: list[dict[str, Any]] = []
                for entry in items:
                    if isinstance(entry, (MarketDataSubscriptionSubscriber, MarketDataSubscriptionSubscriberView)):
                        payload = entry.model_dump(mode="python", exclude_unset=True)
                    elif isinstance(entry, Mapping):
                        payload = dict(entry)
                    else:
                        continue

                    stream_value = payload.get("stream")
                    normalized_stream = _normalize_stream_key(stream_value)
                    if normalized_stream is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(".dom"):
                            normalized_stream = "dom"
                        elif token.endswith(".ticker"):
                            normalized_stream = "ticker"
                        elif token.endswith(".bars") or token.endswith(".bar"):
                            normalized_stream = "bars"
                    if normalized_stream:
                        payload["stream"] = normalized_stream
                    elif default_stream:
                        payload["stream"] = default_stream
                    elif "stream" in payload and payload["stream"] is None:
                        payload.pop("stream", None)

                    owner_value = payload.get("owner_id")
                    if isinstance(owner_value, str):
                        owner_token = owner_value.strip()
                        payload["owner_id"] = owner_token or owner_value
                    source_value = payload.get("source")
                    if isinstance(source_value, str):
                        source_token = source_value.strip()
                        payload["source"] = source_token or source_value

                    finalized.append(payload)
                return finalized

            if not dom_subscribers and subscribers_value:
                dom_subscribers = _filter_by_stream(subscribers_value, "dom")
            if not ticker_subscribers and subscribers_value:
                ticker_subscribers = _filter_by_stream(subscribers_value, "ticker")
            if not latest_price_subscribers and subscribers_value:
                latest_price_subscribers = _filter_by_stream(
                    subscribers_value, "latest_price"
                )
            if not bar_subscribers and subscribers_value:
                bar_subscribers = _filter_by_stream(subscribers_value, "bars")

            dom_subscribers = _finalize_subscribers(dom_subscribers, "dom")
            ticker_subscribers = _finalize_subscribers(ticker_subscribers, "ticker")
            latest_price_subscribers = _finalize_subscribers(
                latest_price_subscribers, "latest_price"
            )
            bar_subscribers = _finalize_subscribers(bar_subscribers, "bars")

            if not subscribers_value:
                combined_subscribers = (
                    list(dom_subscribers)
                    + list(ticker_subscribers)
                    + list(latest_price_subscribers)
                    + list(bar_subscribers)
                )
                data["subscribers"] = combined_subscribers
            else:
                data["subscribers"] = _finalize_subscribers(
                    subscribers_value, default_stream=None
                )

            data["dom_subscribers"] = dom_subscribers
            data["ticker_subscribers"] = ticker_subscribers
            data["latest_price_subscribers"] = latest_price_subscribers
            data["bar_subscribers"] = bar_subscribers

            if not isinstance(data.get("stop_allowed"), bool):
                data["stop_allowed"] = True

            obj = data
        return super().model_validate(obj, *args, **kwargs)


class MarketDataSubscriptionStopRequest(BaseModel):
    """Request payload for cancelling or reconfiguring a subscription."""

    subscription_id: str | None = Field(
        None, min_length=1, description="Subscription identifier"
    )
    symbol: str = Field(
        ...,
        min_length=1,
        description="Canonical symbol selector when stopping by instrument",
    )
    bar_timeframe: str | None = Field(
        None,
        description="Bar timeframe selector used to disambiguate bar subscriptions",
    )
    sec_type: str | None = Field(None, description="Security type override")
    exchange: str | None = Field(None, description="Exchange override")
    currency: str | None = Field(None, description="Currency override")
    local_symbol: str | None = Field(None, description="Local symbol override")
    owner_id: str = Field(
        ...,
        min_length=1,
        description="Logical owner releasing the subscription",
    )
    source: str = Field(..., min_length=1, description="Originator of the request")
    enable_dom: bool | None = Field(
        None,
        description="Set to ``False`` to disable DOM streaming, ``True`` to keep it active",
    )
    enable_ticker: bool | None = Field(
        None,
        description="Set to ``False`` to disable ticker streaming, ``True`` to keep it active",
    )
    enable_latest_price: bool | None = Field(
        None,
        description="Set to ``False`` to disable latest price streaming, ``True`` to keep it active",
    )
    enable_bars: bool | None = Field(
        None,
        description="Set to ``False`` to disable bar streaming, ``True`` to keep it active",
    )

    @model_validator(mode="after")
    def _validate_payload(
        self,
    ) -> "MarketDataSubscriptionStopRequest":
        if not any(
            flag is False
            for flag in (
                self.enable_dom,
                self.enable_ticker,
                self.enable_latest_price,
                self.enable_bars,
            )
        ):
            raise ValueError(
                "At least one enable_* flag must be set to False in stop requests"
            )
        return self

    def to_payload(self) -> dict[str, Any]:
        allowed_fields = {
            "subscription_id",
            "symbol",
            "bar_timeframe",
            "sec_type",
            "exchange",
            "currency",
            "local_symbol",
            "owner_id",
            "source",
            "enable_dom",
            "enable_ticker",
            "enable_latest_price",
            "enable_bars",
        }
        return self.model_dump(include=allowed_fields, exclude_none=True)


class MarketDataSubscriptionStatusSubscriber(BaseModel):
    """Simplified subscriber representation returned in stop responses."""

    model_config = ConfigDict(extra="allow")

    owner_id: str = Field(..., description="Subscriber owner identifier")
    source: str = Field(..., description="Resolved subscriber source identifier")
    timeframe: str | None = Field(
        None, description="Subscribed timeframe (bars stream only)"
    )


class MarketDataSubscriptionStatus(BaseModel):
    """Status payload shared by subscription status APIs."""

    model_config = ConfigDict(extra="allow")

    subscription_id: str | None = Field(
        None, description="Subscription identifier acknowledged by the service"
    )
    symbol: str | None = Field(
        None, description="Canonical symbol associated with the subscription"
    )
    status: str | None = Field(
        None, description="Provisioning status associated with the subscription"
    )
    enable_dom: bool = Field(
        False, description="Whether DOM streaming remains enabled"
    )
    enable_ticker: bool = Field(
        False, description="Whether ticker streaming remains enabled"
    )
    enable_latest_price: bool = Field(
        False, description="Whether latest price streaming remains enabled"
    )
    enable_bars: bool = Field(
        False, description="Whether bar streaming remains enabled"
    )
    subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(
        default_factory=list,
        description="All subscribers currently attached to the subscription",
    )
    dom_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the DOM stream",
    )
    ticker_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the ticker stream",
    )
    latest_price_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the latest price stream",
    )
    bar_subscribers: list[MarketDataSubscriptionStatusSubscriber] = Field(
        default_factory=list,
        description="Subscribers attached to the bar stream",
    )
    historical_bars: list[dict[str, Any]] | None = Field(
        default=None,
        description="Historical bar snapshots associated with the subscription",
    )

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionStatus":
        if isinstance(obj, Mapping):
            data = dict(obj)
            for key in (
                "enable_dom",
                "enable_ticker",
                "enable_latest_price",
                "enable_bars",
            ):
                value = data.get(key)
                if isinstance(value, bool):
                    continue
                if value is None:
                    data[key] = False
                elif isinstance(value, (int, float)):
                    data[key] = bool(value)
                elif isinstance(value, str):
                    token = value.strip().lower()
                    data[key] = token in {"1", "true", "yes", "enabled"}
            obj = data
        return super().model_validate(obj, *args, **kwargs)

    @model_validator(mode="after")
    def _validate_response(self) -> "MarketDataSubscriptionStatus":
        if not self.subscription_id and not self.symbol:
            raise ValueError(
                "Subscription status responses must include either a subscription_id or symbol"
            )
        return self


class MarketDataSubscriptionStopResponse(BaseModel):
    """Response returned when cancelling or reconfiguring a subscription."""

    model_config = ConfigDict(extra="allow")

    subscription: MarketDataSubscriptionStatus = Field(
        ..., description="Normalized subscription status"
    )

    @model_validator(mode="before")
    def _wrap_subscription(
        cls, data: Any
    ) -> Mapping[str, Any] | Any:  # pragma: no cover - exercised indirectly
        if isinstance(data, Mapping):
            if "subscription" not in data:
                return {"subscription": data}
        return data

    @property
    def subscription_id(self) -> str | None:
        return self.subscription.subscription_id

    @property
    def symbol(self) -> str | None:
        return self.subscription.symbol

    @property
    def status(self) -> str | None:
        return self.subscription.status

    @property
    def enable_dom(self) -> bool:
        return self.subscription.enable_dom

    @property
    def enable_ticker(self) -> bool:
        return self.subscription.enable_ticker

    @property
    def enable_latest_price(self) -> bool:
        return self.subscription.enable_latest_price

    @property
    def enable_bars(self) -> bool:
        return self.subscription.enable_bars

    @property
    def subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.subscribers

    @property
    def dom_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.dom_subscribers

    @property
    def ticker_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.ticker_subscribers

    @property
    def latest_price_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.latest_price_subscribers

    @property
    def bar_subscribers(self) -> list[MarketDataSubscriptionStatusSubscriber]:
        return self.subscription.bar_subscribers

    @property
    def historical_bars(self) -> list[dict[str, Any]] | None:
        return self.subscription.historical_bars

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = super().model_dump(*args, **kwargs)
        if isinstance(payload, Mapping) and set(payload.keys()) == {"subscription"}:
            subscription_block = payload["subscription"]
            if isinstance(subscription_block, Mapping):
                return dict(subscription_block)
        return payload  # type: ignore[return-value]

    def model_dump_json(self, *args: Any, **kwargs: Any) -> str:
        return self.subscription.model_dump_json(*args, **kwargs)


class MarketDataSubscriptionSubscriberView(BaseModel):
    """Simplified subscriber representation returned by the service."""

    model_config = ConfigDict(extra="allow")

    stream: str | None = Field(
        None, description="Stream identifier this subscriber is attached to"
    )
    owner_id: str = Field(..., description="Subscriber owner identifier")
    source: str = Field(..., description="Resolved subscriber source identifier")
    timeframe: str | None = Field(
        None, description="Subscribed timeframe (bars stream only)"
    )
    reference_count: int | None = Field(
        None,
        ge=0,
        description="Number of active references held by the subscriber",
        exclude=True,
    )
    name: str | None = Field(None, description="Human friendly subscriber name")
    subscribed_at: datetime | None = Field(
        None, description="Timestamp when the subscriber was attached"
    )
    pushed_at: datetime | None = Field(
        None, description="Timestamp when data was last pushed to the subscriber"
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags enabled for the subscriber",
        exclude=True,
    )
    attachments: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Additional attachments associated with the subscriber",
        exclude=True,
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Merged metadata collected for the subscriber",
        exclude=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_payload(cls, value: Any) -> Any:
        if isinstance(value, cls):  # pragma: no cover - defensive fast path
            return value
        if isinstance(value, Mapping):
            data = dict(value)
            metadata = data.get("metadata")
            if isinstance(metadata, Mapping):
                data["metadata"] = dict(metadata)
            features = data.get("features")
            if isinstance(features, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features.items()
                }
            attachments_value = data.get("attachments")
            attachments: list[dict[str, Any]] = []
            if isinstance(attachments_value, Mapping):
                attachments.append(dict(attachments_value))
            elif isinstance(attachments_value, Sequence) and not isinstance(
                attachments_value, (str, bytes, bytearray)
            ):
                for item in attachments_value:
                    if isinstance(item, Mapping):
                        attachments.append(dict(item))
                    elif item is not None:
                        attachments.append({"value": item})
            elif attachments_value is not None:
                attachments.append({"value": attachments_value})
            if attachments:
                data["attachments"] = attachments
            elif "attachments" in data:
                data.pop("attachments")

            subscribed_at_value = data.get("subscribed_at")
            epoch_subscribed: datetime | None = None
            if isinstance(subscribed_at_value, (int, float)):
                numeric = float(subscribed_at_value)
                if math.isfinite(numeric):
                    if abs(numeric) > 1_000_000_000_000:
                        numeric /= 1000.0
                    try:
                        epoch_subscribed = datetime.fromtimestamp(
                            numeric, tz=timezone.utc
                        )
                    except (OverflowError, OSError, ValueError):
                        epoch_subscribed = None
            if epoch_subscribed is not None:
                data["subscribed_at"] = epoch_subscribed
            elif isinstance(subscribed_at_value, datetime):
                if subscribed_at_value.tzinfo is None:
                    data["subscribed_at"] = subscribed_at_value.replace(
                        tzinfo=timezone.utc
                    )
            elif isinstance(subscribed_at_value, str):
                parsed = _parse_timestamp(subscribed_at_value)
                if parsed is not None:
                    data["subscribed_at"] = parsed
                else:
                    data.pop("subscribed_at", None)

            pushed_at_value = data.get("pushed_at")
            epoch_pushed: datetime | None = None
            if isinstance(pushed_at_value, (int, float)):
                numeric = float(pushed_at_value)
                if math.isfinite(numeric):
                    if abs(numeric) > 1_000_000_000_000:
                        numeric /= 1000.0
                    try:
                        epoch_pushed = datetime.fromtimestamp(
                            numeric, tz=timezone.utc
                        )
                    except (OverflowError, OSError, ValueError):
                        epoch_pushed = None
            if epoch_pushed is not None:
                data["pushed_at"] = epoch_pushed
            elif isinstance(pushed_at_value, datetime):
                if pushed_at_value.tzinfo is None:
                    data["pushed_at"] = pushed_at_value.replace(
                        tzinfo=timezone.utc
                    )
            elif isinstance(pushed_at_value, str):
                parsed = _parse_timestamp(pushed_at_value)
                if parsed is not None:
                    data["pushed_at"] = parsed
                else:
                    data.pop("pushed_at", None)

            for key in ("stream", "owner_id", "source", "name", "timeframe"):
                value_obj = data.get(key)
                if isinstance(value_obj, str):
                    stripped = value_obj.strip()
                    data[key] = stripped or None

            return data
        return value


class MarketDataSubscriptionConfig(BaseModel):
    """Configuration metadata returned when listing subscriptions."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    symbol: str = Field(..., description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    local_symbol: str | None = Field(None, description="Local symbol override")
    timeframe: str | None = Field(None, description="Preferred timeframe hint")
    enable_dom: bool = Field(False, description="Whether DOM is enabled")
    enable_ticker: bool = Field(False, description="Whether tickers are enabled")
    enable_latest_price: bool = Field(
        False, description="Whether latest prices are enabled"
    )
    enable_bars: bool = Field(False, description="Whether bars are enabled")
    symbol_state: MarketDataSymbolState | None = Field(
        None,
        validation_alias=AliasChoices("symbol_state", "symbol_metadata"),
        serialization_alias="symbol_metadata",
        description="Resolved symbol metadata including simplified variants",
    )
    stop_allowed: bool = Field(
        True, description="Whether the downstream service will accept stop requests"
    )
    subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the subscription",
        exclude=True,
    )
    dom_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the DOM stream",
    )
    ticker_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the ticker stream",
    )
    latest_price_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the latest price stream",
    )
    bar_subscribers: list[MarketDataSubscriptionSubscriber] = Field(
        default_factory=list,
        description="Subscribers currently attached to the bar stream",
    )
    streams: dict[str, Any] | None = Field(
        None,
        description="Stream descriptors advertised by the downstream service",
    )
    features: dict[str, Any] | None = Field(
        None, description="Feature flags enabled for the subscription"
    )
    metadata: dict[str, Any] | None = Field(None, description="Custom metadata")

    @classmethod
    def model_validate(
        cls, obj: Any, *args: Any, **kwargs: Any
    ) -> "MarketDataSubscriptionConfig":
        if isinstance(obj, Mapping):
            data = dict(obj)

            enable_block = data.get("enable")
            if isinstance(enable_block, Mapping):
                for key, field_name in (
                    ("dom", "enable_dom"),
                    ("ticker", "enable_ticker"),
                    ("latest_price", "enable_latest_price"),
                    ("bars", "enable_bars"),
                ):
                    if field_name in data:
                        continue
                    toggle = enable_block.get(key)
                    if isinstance(toggle, bool):
                        data[field_name] = toggle
                    elif toggle is not None:
                        data[field_name] = bool(toggle)

            metadata_value = data.get("metadata")
            if isinstance(metadata_value, Mapping):
                data["metadata"] = dict(metadata_value)

            features_value = data.get("features")
            if isinstance(features_value, Mapping):
                data["features"] = {
                    key: dict(val) if isinstance(val, Mapping) else val
                    for key, val in features_value.items()
                }
            elif features_value is None:
                data["features"] = None

            streams_value = data.get("streams")

            def _normalize_stream_key(value: Any) -> str | None:
                if not isinstance(value, str):
                    return None
                token = value.strip().lower()
                if not token:
                    return None
                mapping = {
                    "latest_price": "latest_price",
                    "latest-price": "latest_price",
                    "market.price.latest": "latest_price",
                    "market_price_latest": "latest_price",
                    "latest_ticker": "ticker",
                    "ticker": "ticker",
                    "tickers": "ticker",
                    "market.ticker": "ticker",
                    "market_ticker": "ticker",
                    "latest_dom": "dom",
                    "dom": "dom",
                    "orderbook": "dom",
                    "market.dom": "dom",
                    "market_dom": "dom",
                    "book": "dom",
                    "latest_bar": "bars",
                    "bar": "bars",
                    "bars": "bars",
                    "market.bar": "bars",
                    "market.bars": "bars",
                    "historical": "historical",
                    "historical_bars": "historical",
                    "history": "historical",
                }
                return mapping.get(token, token)

            if isinstance(streams_value, Mapping):
                data["streams"] = {
                    _normalize_stream_key(key) or key: (
                        dict(val) if isinstance(val, Mapping) else val
                    )
                    for key, val in streams_value.items()
                }
            elif isinstance(streams_value, Sequence) and not isinstance(
                streams_value, (str, bytes, bytearray)
            ):
                normalized_streams: dict[str, Any] = {}
                for entry in streams_value:
                    if not isinstance(entry, Mapping):
                        continue
                    stream_id = (
                        entry.get("stream")
                        or entry.get("stream_key")
                        or entry.get("stream_type")
                    )
                    normalized_key = _normalize_stream_key(stream_id)
                    if not normalized_key:
                        continue
                    normalized_streams[normalized_key] = dict(entry)
                data["streams"] = normalized_streams or None
            elif streams_value is not None:
                data["streams"] = {"value": streams_value}

            def _normalize_subscriber_collection(value: Any) -> list[Any]:
                if isinstance(value, MarketDataSubscriptionSubscriber):
                    return [value]
                if isinstance(value, Mapping):
                    return [dict(value)]
                if isinstance(value, Sequence) and not isinstance(
                    value, (str, bytes, bytearray)
                ):
                    normalized: list[Any] = []
                    for item in value:
                        if isinstance(item, MarketDataSubscriptionSubscriber):
                            normalized.append(item)
                        elif isinstance(item, Mapping):
                            normalized.append(dict(item))
                        else:
                            normalized.append(item)
                    return normalized
                if value is None:
                    return []
                return [value]

            subscriber_map: dict[str, list[Any]] = {}
            subscribers_value = data.get("subscribers")
            combined_subscribers: list[Any] = []

            if isinstance(subscribers_value, Mapping):
                for key, value in subscribers_value.items():
                    normalized_key = _normalize_stream_key(key) or key
                    normalized_collection = _normalize_subscriber_collection(value)
                    if normalized_key in {"dom", "ticker", "latest_price", "bars"}:
                        subscriber_map[normalized_key] = normalized_collection
                    else:
                        combined_subscribers.extend(normalized_collection)
                data["subscribers"] = combined_subscribers
            else:
                combined_subscribers = _normalize_subscriber_collection(
                    subscribers_value
                )
                data["subscribers"] = combined_subscribers

            dom_subscribers = _normalize_subscriber_collection(data.get("dom_subscribers"))
            ticker_subscribers = _normalize_subscriber_collection(
                data.get("ticker_subscribers")
            )
            latest_price_subscribers = _normalize_subscriber_collection(
                data.get("latest_price_subscribers")
            )
            bar_subscribers = _normalize_subscriber_collection(data.get("bar_subscribers"))

            def _filter_by_stream(items: Sequence[Any], stream: str) -> list[dict[str, Any]]:
                filtered: list[dict[str, Any]] = []
                for entry in items:
                    if isinstance(entry, (MarketDataSubscriptionSubscriber, MarketDataSubscriptionSubscriberView)):
                        source = entry.model_dump(mode="python", exclude_none=True)
                    elif isinstance(entry, Mapping):
                        source = entry
                    else:
                        continue
                    stream_value = source.get("stream")
                    normalized = _normalize_stream_key(stream_value)
                    if normalized is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(f".{stream}"):
                            normalized = stream
                    if normalized == stream:
                        filtered.append(dict(source))
                return filtered

            def _finalize_subscribers(
                items: Sequence[Any], default_stream: str | None
            ) -> list[dict[str, Any]]:
                finalized: list[dict[str, Any]] = []
                for entry in items:
                    if isinstance(entry, MarketDataSubscriptionSubscriber):
                        payload = entry.model_dump(mode="python", exclude_unset=True)
                    elif isinstance(entry, Mapping):
                        payload = dict(entry)
                    else:
                        continue

                    stream_value = payload.get("stream")
                    normalized_stream = _normalize_stream_key(stream_value)
                    if normalized_stream is None and isinstance(stream_value, str):
                        token = stream_value.strip().lower()
                        if token.endswith(".dom"):
                            normalized_stream = "dom"
                        elif token.endswith(".ticker"):
                            normalized_stream = "ticker"
                        elif token.endswith(".bars") or token.endswith(".bar"):
                            normalized_stream = "bars"
                    if normalized_stream:
                        payload["stream"] = normalized_stream
                    elif default_stream:
                        payload["stream"] = default_stream
                    elif "stream" in payload and payload["stream"] is None:
                        payload.pop("stream", None)

                    owner_value = payload.get("owner_id")
                    if isinstance(owner_value, str):
                        owner_token = owner_value.strip()
                        payload["owner_id"] = owner_token or owner_value
                    source_value = payload.get("source")
                    if isinstance(source_value, str):
                        source_token = source_value.strip()
                        payload["source"] = source_token or source_value

                    finalized.append(payload)
                return finalized

            if not dom_subscribers:
                dom_subscribers = subscriber_map.get("dom", [])
            if not ticker_subscribers:
                ticker_subscribers = subscriber_map.get("ticker", [])
            if not latest_price_subscribers:
                latest_price_subscribers = subscriber_map.get("latest_price", [])
            if not bar_subscribers:
                bar_subscribers = subscriber_map.get("bars", [])

            if not dom_subscribers and combined_subscribers:
                dom_subscribers = _filter_by_stream(combined_subscribers, "dom")
            if not ticker_subscribers and combined_subscribers:
                ticker_subscribers = _filter_by_stream(combined_subscribers, "ticker")
            if not latest_price_subscribers and combined_subscribers:
                latest_price_subscribers = _filter_by_stream(
                    combined_subscribers, "latest_price"
                )
            if not bar_subscribers and combined_subscribers:
                bar_subscribers = _filter_by_stream(combined_subscribers, "bars")

            dom_subscribers = _finalize_subscribers(dom_subscribers, "dom")
            ticker_subscribers = _finalize_subscribers(ticker_subscribers, "ticker")
            latest_price_subscribers = _finalize_subscribers(
                latest_price_subscribers, "latest_price"
            )
            bar_subscribers = _finalize_subscribers(bar_subscribers, "bars")

            if not combined_subscribers:
                combined_subscribers = (
                    list(dom_subscribers)
                    + list(ticker_subscribers)
                    + list(latest_price_subscribers)
                    + list(bar_subscribers)
                )
                data["subscribers"] = combined_subscribers
            else:
                data["subscribers"] = _finalize_subscribers(
                    combined_subscribers, default_stream=None
                )

            data["dom_subscribers"] = dom_subscribers
            data["ticker_subscribers"] = ticker_subscribers
            data["latest_price_subscribers"] = latest_price_subscribers
            data["bar_subscribers"] = bar_subscribers

            if not data.get("timeframe"):
                timeframe_candidate: str | None = None
                metadata_block = data.get("metadata")
                if isinstance(metadata_block, Mapping):
                    raw_timeframe = metadata_block.get("timeframe") or metadata_block.get(
                        "bar_timeframe"
                    )
                    if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                        timeframe_candidate = raw_timeframe.strip()
                if timeframe_candidate is None:
                    streams_block = data.get("streams")
                    if isinstance(streams_block, Mapping):
                        bars_block = streams_block.get("bars")
                        if isinstance(bars_block, Mapping):
                            raw_timeframe = bars_block.get("timeframe") or bars_block.get(
                                "bar_timeframe"
                            )
                            if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                                timeframe_candidate = raw_timeframe.strip()
                if timeframe_candidate is None:
                    for subscriber in bar_subscribers:
                        raw_timeframe = subscriber.get("timeframe")
                        if isinstance(raw_timeframe, str) and raw_timeframe.strip():
                            timeframe_candidate = raw_timeframe.strip()
                            break
                if timeframe_candidate is not None:
                    data["timeframe"] = timeframe_candidate

            symbol_state = data.get("symbol_state")
            state_mapping: Mapping[str, Any] | None = None
            if isinstance(symbol_state, MarketDataSymbolState):
                state_mapping = symbol_state.model_dump(mode="python", exclude_none=True)
            elif isinstance(symbol_state, Mapping):
                state_mapping = symbol_state
            if state_mapping is not None:
                if not data.get("symbol"):
                    symbol_value = state_mapping.get("symbol")
                    if isinstance(symbol_value, str) and symbol_value.strip():
                        data["symbol"] = symbol_value
                for field_name in ("sec_type", "exchange", "currency", "local_symbol"):
                    if data.get(field_name):
                        continue
                    candidate = state_mapping.get(field_name)
                    if isinstance(candidate, str) and candidate.strip():
                        data[field_name] = candidate

            obj = data
        return super().model_validate(obj, *args, **kwargs)


class MarketDataPriceResponse(BaseModel):
    """Latest price response returned by the market data feed."""

    price: float | None = Field(None, description="Latest price for the instrument")
    reason: Literal["market_closed"] | None = Field(
        None, description="Market closure confirmed while no quote is available"
    )
    price_source: str | None = Field(
        None, description="Source used to derive the latest price"
    )
    timestamp: datetime | None = Field(
        None, description="Source market timestamp for the price"
    )
    observed_at: datetime | None = Field(
        None, description="Time the market-data service observed the payload"
    )


class MarketDataSubscribedPriceResponse(MarketDataPriceResponse):
    """Latest price with identity returned by the native subscription."""

    subscription_id: str | None = None
    symbol: str | None = None
    contract_id: int | None = None
    local_symbol: str | None = None
    status: str | None = None


class MarketDataServiceError(RuntimeError):
    """Base exception raised for market data proxy errors."""


@dataclass(slots=True)
class MarketDataServiceResponseError(MarketDataServiceError):
    """Raised when the downstream service returns an error response."""

    status_code: int
    detail: str | None = None
    method: str | None = None
    path: str | None = None
    params: Mapping[str, Any] | None = None
    json: Mapping[str, Any] | None = None
    context: Mapping[str, Any] | None = None
    retry_after: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial formatting helper
        message = self.detail or "Market data service returned an error"
        return f"{message} (status={self.status_code})"


class MarketDataServiceUnavailable(MarketDataServiceError):
    """Raised when the downstream market data service cannot be reached."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class _RetryableMarketDataRequestError(RuntimeError):
    pass


_LATEST_BAR_REQUEST_TIMEOUT_SECONDS = 12.0


class MarketDataServiceClient:
    """HTTP client wrapper for the downstream Market Data service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url) or ""
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._subscription_cache: dict[str, dict[str, Any]] = {}
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._request_id_manager = ContextRequestIdManager()
        self._retry_attempts = max(0, int(retry_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    @property
    def base_url(self) -> str:
        """Return the normalized base URL currently configured for requests."""

        return self._base_url

    async def get_builtin_indicator_snapshot(
        self,
        *,
        symbol: str,
        timeframe: str,
    ) -> dict[str, Any]:
        return dict(
            await self._request(
                "GET",
                "/market/indicators/snapshot",
                params={"symbol": symbol, "timeframe": timeframe},
            )
        )

    async def get_chart_news(self, *, symbol: str, limit: int, include_context: bool = False) -> dict[str, Any]:
        return dict(await self._request(
            "GET", "/market/news", params={
                "symbol": symbol, "limit": limit,
                **({"include_context": "true"} if include_context else {}),
            },
        ))

    async def get_chart_news_article(self, article_id: str) -> dict[str, Any]:
        return dict(await self._request("GET", f"/market/news/articles/{article_id}"))

    async def get_recent_news(self, *, symbol: str, limit: int) -> dict[str, Any]:
        return dict(await self._request(
            "GET", "/market/news/historical", params={"symbol": symbol, "limit": limit},
        ))

    @property
    def has_base_url_resolver(self) -> bool:
        """Whether this client can resolve its endpoint on demand."""

        return self._base_url_resolver is not None

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Assign a coroutine used to refresh the upstream base URL."""

        self._base_url_resolver = resolver

    def set_base_url(self, base_url: str | None) -> bool:
        """Update the client's base URL and recycle the underlying HTTP client.

        The provided URL is normalized using :meth:`_normalize_base_url`. When
        the value differs from the current configuration the cached
        ``httpx.AsyncClient`` is closed on the loop it was created on and will
        be recreated on demand during the next request.

        Parameters
        ----------
        base_url:
            The new base URL to use for downstream market data requests.

        Returns
        -------
        bool
            ``True`` when the base URL changed, ``False`` otherwise.
        """

        normalized = self._normalize_base_url(base_url) or ""
        if normalized == self._base_url:
            return False

        self._base_url = normalized
        client = self._client
        client_loop = self._client_loop
        self._client = None
        self._client_loop = None

        if client is None:
            return True

        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()

        if client_loop is not None and not client_loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is client_loop:
                coro = _close()
                try:
                    running_loop.create_task(coro)
                except Exception:
                    try:
                        coro.close()
                    except Exception:
                        pass
            elif client_loop.is_running():
                try:
                    coro = _close()
                    future = asyncio.run_coroutine_threadsafe(coro, client_loop)
                    future.result(timeout=5.0)
                except FutureTimeoutError:
                    future.cancel()
                    LOGGER.debug("Timed out closing market data client on background loop")
                except Exception:
                    try:
                        coro.close()
                    except Exception:
                        pass
                    LOGGER.debug("Failed to close market data client on background loop", exc_info=True)
            else:  # pragma: no cover - loop is not running, fallback to blocking close
                try:
                    asyncio.run(_close())
                except RuntimeError:
                    # As a last resort, schedule the close on any running loop in
                    # this thread to avoid leaking connections.
                    try:
                        running_loop = asyncio.get_running_loop()
                    except RuntimeError:
                        running_loop = None
                    if running_loop is not None:
                        coro = _close()
                        try:
                            running_loop.create_task(coro)
                        except Exception:
                            try:
                                coro.close()
                            except Exception:
                                pass
        else:
            try:
                asyncio.run(_close())
            except RuntimeError:
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is not None:
                    running_loop.create_task(_close())

        return True

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""
        client = self._client
        if client is None:
            return

        client_loop = self._client_loop
        self._client = None
        self._client_loop = None

        async def _close() -> None:
            with suppress(Exception):
                await client.aclose()

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if client_loop is not None and not client_loop.is_closed():
            if running_loop is client_loop:
                try:
                    await _close()
                except Exception:
                    LOGGER.debug("Failed to close market data client on current loop", exc_info=True)
            elif client_loop.is_running():
                try:
                    future = asyncio.run_coroutine_threadsafe(_close(), client_loop)
                    future.result(timeout=5.0)
                except FutureTimeoutError:
                    future.cancel()
                    LOGGER.debug("Timed out closing market data client on background loop")
                except Exception:
                    LOGGER.debug("Failed to close market data client on background loop", exc_info=True)
            else:
                try:
                    await _close()
                except Exception:
                    LOGGER.debug("Fallback close failed", exc_info=True)
        else:
            try:
                await _close()
            except Exception:
                LOGGER.debug("Failed to close market data client", exc_info=True)

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        source: str | None = None,
        force_ib: bool | None = None,
        schedule_backfill: bool | None = None,
        wait_for_backfill: bool = False,
    ) -> MarketDataRangeResponse:
        params: dict[str, Any] = {"symbol": symbol}
        if timeframe:
            params["timeframe"] = timeframe
        if start:
            params["start"] = _ensure_utc(start).isoformat()
        if end:
            params["end"] = _ensure_utc(end).isoformat()
        source_value = source
        if source_value is None and force_ib:
            source_value = "ib"
        if source_value:
            params["source"] = source_value
        if schedule_backfill is not None:
            params["schedule_backfill"] = "true" if schedule_backfill else "false"
        if wait_for_backfill:
            params["wait_for_backfill"] = "true"

        payload = await self._request("GET", "/market/historical", params=params)
        try:
            return MarketDataRangeResponse.model_validate(payload)
        except ValidationError as exc:
            # Convert model validation issues into a response error with details
            detail = "Invalid historical payload"
            try:
                first_error = exc.errors()[0]
                loc = ",".join(str(x) for x in first_error.get("loc", []))
                msg = first_error.get("msg", "validation error")
                detail = f"{detail}: {msg} at {loc}" if loc else f"{detail}: {msg}"
            except Exception:
                pass
            raise MarketDataServiceResponseError(400, detail)

    async def fetch_verified_history(
        self, *, symbol: str, timeframe: str, start: datetime, end: datetime,
    ) -> Mapping[str, Any]:
        return await self._request('GET', '/market/historical/verified', params=dict(
            symbol=symbol, timeframe=timeframe, start=start.isoformat(), end=end.isoformat(),
        ))

    async def fetch_kline(
        self,
        *,
        symbol: str,
        interval_seconds: int,
        duration_seconds: int,
        timeframe: str | None = None,
        end: datetime | None = None,
    ) -> MarketDataKlineResponse:
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval_seconds": interval_seconds,
            "duration_seconds": duration_seconds,
        }
        if timeframe:
            params["timeframe"] = timeframe
        if end:
            params["end"] = _ensure_utc(end).isoformat()

        payload = await self._request("GET", "/market/kline", params=params)
        return MarketDataKlineResponse.model_validate(payload)

    async def fetch_availability(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        refresh: bool = False,
    ) -> MarketDataAvailability:
        params: dict[str, Any] = {"symbol": symbol}
        if timeframe:
            params["timeframe"] = timeframe
        if refresh:
            params["refresh"] = "true"

        payload = await self._request("GET", "/market/availability", params=params)
        return MarketDataAvailability.model_validate(payload)

    async def get_scanner_parameters(self) -> str:
        return await self._request("GET", "/market/scanner/parameters")

    async def run_scanner(
        self,
        subscription: Mapping[str, Any],
        filter_options: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        payload = {"subscription": subscription}
        if filter_options:
            payload["filter_options"] = filter_options
        result = await self._request(
            "POST", "/market/scanner/run", json=payload, expect_mapping=False
        )
        if isinstance(result, list):
            return result
        if isinstance(result, Mapping):
            items = result.get("items") or result.get("results")
            if isinstance(items, list):
                return items
        if result is None:
            return []
        raise MarketDataServiceResponseError(
            200,
            "Market data service returned an unexpected scanner payload",
        )

    async def start_subscription(
        self, payload: MarketDataSubscriptionStartRequest | Mapping[str, Any]
    ) -> MarketDataSubscriptionResponse:
        body = (
            payload.to_payload()
            if isinstance(payload, MarketDataSubscriptionStartRequest)
            else dict(payload)
        )
        response = await self._request(
            "POST", "/market/subscription/start", json=body
        )
        normalized = self._normalize_subscription_response(response, request=body)
        result = MarketDataSubscriptionResponse.model_validate(normalized)

        request_mapping = dict(body) if isinstance(body, Mapping) else {}
        symbol_key = self._select_first_non_empty(
            [result.symbol, request_mapping.get("symbol")]
        )

        if symbol_key:
            fallback_enable = {
                "enable_dom": request_mapping.get("enable_dom"),
                "enable_ticker": request_mapping.get("enable_ticker"),
                "enable_latest_price": request_mapping.get("enable_latest_price"),
                "enable_bars": request_mapping.get("enable_bars"),
            }
            fallback_symbol = request_mapping.get("symbol")
            fallback_sec_type = request_mapping.get("sec_type")
            entry = self._update_subscription_cache_entry(
                symbol_key,
                symbol=result.symbol,
                symbol_state=result.symbol_state,
                fallback_symbol=fallback_symbol,
                fallback_sec_type=fallback_sec_type,
                enable_dom=result.enable_dom,
                enable_ticker=result.enable_ticker,
                enable_latest_price=result.enable_latest_price,
                enable_bars=result.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=result.subscribers,
                dom_subscribers=result.dom_subscribers,
                ticker_subscribers=result.ticker_subscribers,
                latest_price_subscribers=result.latest_price_subscribers,
                bar_subscribers=result.bar_subscribers,
                stop_allowed=result.stop_allowed,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
        return result

    async def healthz(self) -> Mapping[str, Any]:
        """Return the upstream market data service health payload."""
        payload = await self._request("GET", "/healthz")
        return payload if isinstance(payload, Mapping) else {}

    async def stop_subscription(
        self,
        subscription: MarketDataSubscriptionStopRequest | str,
        *,
        owner_id: str | None = None,
        source: str | None = None,
        symbol: str | None = None,
        disable_streams: bool = True,
    ) -> MarketDataSubscriptionStopResponse:
        if isinstance(subscription, MarketDataSubscriptionStopRequest):
            request_model = subscription
            if owner_id is not None:
                if (
                    subscription.owner_id is not None
                    and subscription.owner_id != owner_id
                ):
                    raise ValueError(
                        "Conflicting owner_id provided for stop subscription request"
                    )
                if subscription.owner_id is None:
                    request_model = subscription.model_copy(
                        update={"owner_id": owner_id}
                    )
            if source is not None and subscription.source != source:
                raise ValueError(
                    "Conflicting source provided for stop subscription request"
                )
        else:
            effective_owner = owner_id
            if not effective_owner:
                raise ValueError(
                    "owner_id is required when stopping subscriptions by identifier"
                )
            effective_source = source or effective_owner
            effective_symbol = symbol
            if not effective_symbol:
                raise ValueError(
                    "symbol is required when stopping subscriptions by identifier"
                )
            payload: dict[str, Any] = {
                "subscription_id": subscription,
                "symbol": effective_symbol,
                "owner_id": effective_owner,
                "source": effective_source,
            }
            if disable_streams:
                payload.update(
                    enable_dom=False,
                    enable_ticker=False,
                    enable_bars=False,
                )
            request_model = MarketDataSubscriptionStopRequest(**payload)
        body = request_model.to_payload()
        response = await self._request(
            "POST",
            "/market/subscription/stop",
            json=body,
        )
        result = MarketDataSubscriptionStopResponse.model_validate(response)
        status_payload = result.subscription

        subscription_id = self._select_first_non_empty(
            [
                status_payload.subscription_id,
                request_model.subscription_id,
            ]
        )

        fallback_enable = {
            "enable_dom": request_model.enable_dom,
            "enable_ticker": request_model.enable_ticker,
            "enable_latest_price": request_model.enable_latest_price,
            "enable_bars": request_model.enable_bars,
        }
        fallback_symbol = status_payload.symbol or request_model.symbol
        fallback_sec_type = request_model.sec_type

        def _apply(subscription_key: str) -> None:
            entry = self._update_subscription_cache_entry(
                subscription_key,
                symbol=status_payload.symbol,
                fallback_symbol=fallback_symbol,
                fallback_sec_type=fallback_sec_type,
                enable_dom=status_payload.enable_dom,
                enable_ticker=status_payload.enable_ticker,
                enable_latest_price=status_payload.enable_latest_price,
                enable_bars=status_payload.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=status_payload.subscribers,
                dom_subscribers=status_payload.dom_subscribers,
                ticker_subscribers=status_payload.ticker_subscribers,
                latest_price_subscribers=status_payload.latest_price_subscribers,
                bar_subscribers=status_payload.bar_subscribers,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
            if not self._should_retain_subscription_entry(entry):
                self._subscription_cache.pop(subscription_key, None)

        if subscription_id:
            _apply(subscription_id)
        else:
            lookup_symbol = self._select_first_non_empty([fallback_symbol])
            if lookup_symbol:
                matching_keys = [
                    cache_key
                    for cache_key, entry in self._subscription_cache.items()
                    if self._select_first_non_empty([entry.get("symbol")])
                    == lookup_symbol
                ]
                for cache_key in matching_keys:
                    _apply(cache_key)
        return result

    async def list_subscriptions(
        self, *, include_historical: bool = True
    ) -> list[MarketDataSubscriptionConfig]:
        params = None
        if not include_historical:
            params = {"include_historical": "false"}
        response = await self._request(
            "GET",
            "/market/subscription",
            params=params,
            expect_mapping=False,
        )
        if not isinstance(response, Sequence):
            raise MarketDataServiceResponseError(
                500, "Market data service returned an invalid subscription list"
            )
        configs = [
            MarketDataSubscriptionConfig.model_validate(item)
            for item in response
            if isinstance(item, Mapping)
        ]
        rebuilt_cache: dict[str, dict[str, Any]] = {}
        for config in configs:
            entry: dict[str, Any] = {}
            fallback_enable = {
                "enable_dom": config.enable_dom,
                "enable_ticker": config.enable_ticker,
                "enable_latest_price": config.enable_latest_price,
                "enable_bars": config.enable_bars,
            }
            self._populate_subscription_entry(
                entry,
                symbol=config.symbol,
                sec_type=config.sec_type,
                symbol_state=config.symbol_state,
                fallback_symbol=config.symbol,
                fallback_sec_type=config.sec_type,
                enable_dom=config.enable_dom,
                enable_ticker=config.enable_ticker,
                enable_latest_price=config.enable_latest_price,
                enable_bars=config.enable_bars,
                fallback_enable=fallback_enable,
                subscribers=config.subscribers,
                dom_subscribers=config.dom_subscribers,
                ticker_subscribers=config.ticker_subscribers,
                latest_price_subscribers=config.latest_price_subscribers,
                bar_subscribers=config.bar_subscribers,
                stop_allowed=config.stop_allowed,
            )
            entry.pop("streams", None)
            entry.pop("features", None)
            entry.pop("active_streams", None)
            config_subscription_id = self._select_first_non_empty(
                [
                    getattr(config, "subscription_id", None),
                    getattr(config, "subscriptionId", None),
                    config.symbol,
                ]
            )
            rebuilt_cache[config_subscription_id or config.symbol] = entry
        self._subscription_cache = rebuilt_cache
        return configs

    async def resubscribe_all(self) -> dict[str, Any]:
        response = await self._request(
            "POST", "/market/subscription/resubscribe"
        )
        if not isinstance(response, Mapping):
            raise MarketDataServiceResponseError(
                500, "Market data service returned an invalid resubscribe response"
            )
        return dict(response)

    async def list_history_cache_status(self) -> list[Mapping[str, Any]]:
        response = await self._request(
            "GET",
            "/market/history-cache/status",
            expect_mapping=False,
        )
        if isinstance(response, Sequence) and not isinstance(response, (str, bytes, bytearray)):
            return [dict(item) for item in response if isinstance(item, Mapping)]
        raise MarketDataServiceResponseError(
            500,
            "Market data service returned an invalid history cache status list",
        )

    def _update_subscription_cache_entry(
        self,
        subscription_id: str,
        *,
        symbol: str | None = None,
        sec_type: str | None = None,
        symbol_state: MarketDataSymbolState | Mapping[str, Any] | None = None,
        fallback_symbol: str | None = None,
        fallback_sec_type: str | None = None,
        enable_dom: bool | None = None,
        enable_ticker: bool | None = None,
        enable_latest_price: bool | None = None,
        enable_bars: bool | None = None,
        fallback_enable: Mapping[str, Any] | None = None,
        subscribers: Sequence[Any] | None = None,
        dom_subscribers: Sequence[Any] | None = None,
        ticker_subscribers: Sequence[Any] | None = None,
        latest_price_subscribers: Sequence[Any] | None = None,
        bar_subscribers: Sequence[Any] | None = None,
        stop_allowed: bool | None = None,
    ) -> dict[str, Any]:
        entry = self._subscription_cache.setdefault(subscription_id, {})
        self._populate_subscription_entry(
            entry,
            symbol=symbol,
            sec_type=sec_type,
            symbol_state=symbol_state,
            fallback_symbol=fallback_symbol,
            fallback_sec_type=fallback_sec_type,
            enable_dom=enable_dom,
            enable_ticker=enable_ticker,
            enable_latest_price=enable_latest_price,
            enable_bars=enable_bars,
            fallback_enable=fallback_enable,
            subscribers=subscribers,
            dom_subscribers=dom_subscribers,
            ticker_subscribers=ticker_subscribers,
            latest_price_subscribers=latest_price_subscribers,
            bar_subscribers=bar_subscribers,
            stop_allowed=stop_allowed,
        )
        return entry

    def _populate_subscription_entry(
        self,
        entry: dict[str, Any],
        *,
        symbol: str | None = None,
        sec_type: str | None = None,
        symbol_state: MarketDataSymbolState | Mapping[str, Any] | None = None,
        fallback_symbol: str | None = None,
        fallback_sec_type: str | None = None,
        enable_dom: bool | None = None,
        enable_ticker: bool | None = None,
        enable_latest_price: bool | None = None,
        enable_bars: bool | None = None,
        fallback_enable: Mapping[str, Any] | None = None,
        subscribers: Sequence[Any] | None = None,
        dom_subscribers: Sequence[Any] | None = None,
        ticker_subscribers: Sequence[Any] | None = None,
        latest_price_subscribers: Sequence[Any] | None = None,
        bar_subscribers: Sequence[Any] | None = None,
        stop_allowed: bool | None = None,
    ) -> None:
        entry.pop("streams", None)
        entry.pop("features", None)
        entry.pop("active_streams", None)

        state_mapping = self._clone_symbol_state(symbol_state)
        if state_mapping is not None:
            entry["symbol_state"] = state_mapping

        symbol_candidate = self._select_first_non_empty(
            [
                symbol,
                state_mapping.get("symbol") if isinstance(state_mapping, Mapping) else None,
                fallback_symbol,
                entry.get("symbol"),
            ]
        )
        if symbol_candidate:
            entry["symbol"] = symbol_candidate

        sec_type_candidate = self._select_first_non_empty(
            [
                sec_type,
                state_mapping.get("sec_type") if isinstance(state_mapping, Mapping) else None,
                fallback_sec_type,
                entry.get("sec_type"),
            ]
        )
        if sec_type_candidate:
            entry["sec_type"] = sec_type_candidate

        fallback_enable = fallback_enable or {}

        def _apply_flag(name: str, value: bool | None) -> None:
            if isinstance(value, bool):
                entry[name] = value
                return
            fallback_value = fallback_enable.get(name)
            if isinstance(fallback_value, bool) and name not in entry:
                entry[name] = fallback_value

        _apply_flag("enable_dom", enable_dom)
        _apply_flag("enable_ticker", enable_ticker)
        _apply_flag("enable_latest_price", enable_latest_price)
        _apply_flag("enable_bars", enable_bars)

        if subscribers is not None:
            entry["subscribers"] = self._clone_subscribers_collection(subscribers)
        elif "subscribers" not in entry:
            entry["subscribers"] = []

        if dom_subscribers is not None:
            entry["dom_subscribers"] = self._clone_subscribers_collection(dom_subscribers)
        elif "dom_subscribers" not in entry:
            entry["dom_subscribers"] = []

        if ticker_subscribers is not None:
            entry["ticker_subscribers"] = self._clone_subscribers_collection(
                ticker_subscribers
            )
        elif "ticker_subscribers" not in entry:
            entry["ticker_subscribers"] = []

        if latest_price_subscribers is not None:
            entry["latest_price_subscribers"] = self._clone_subscribers_collection(
                latest_price_subscribers
            )
        elif "latest_price_subscribers" not in entry:
            entry["latest_price_subscribers"] = []

        if bar_subscribers is not None:
            entry["bar_subscribers"] = self._clone_subscribers_collection(bar_subscribers)
        elif "bar_subscribers" not in entry:
            entry["bar_subscribers"] = []

        if isinstance(stop_allowed, bool):
            entry["stop_allowed"] = stop_allowed

    @staticmethod
    def _clone_subscribers_collection(collection: Sequence[Any] | None) -> list[dict[str, Any]]:
        if not collection:
            return []
        cloned: list[dict[str, Any]] = []
        for item in collection:
            if isinstance(
                item,
                (MarketDataSubscriptionSubscriber, MarketDataSubscriptionStatusSubscriber, MarketDataSubscriptionSubscriberView),
            ):
                payload = item.model_dump(
                    mode="python",
                    exclude_none=True,
                    exclude_unset=True,
                    include={
                        "stream",
                        "owner_id",
                        "source",
                        "timeframe",
                        "name",
                        "subscribed_at",
                        "pushed_at",
                        "features",
                        "attachments",
                        "metadata",
                    },
                )
                try:
                    ref = getattr(item, "reference_count", None)
                except Exception:
                    ref = None
                if isinstance(ref, int):
                    payload["reference_count"] = ref
                cloned.append(payload)
            elif isinstance(item, Mapping):
                cloned.append({k: v for k, v in item.items()})
            else:
                cloned.append({"value": item})
        return cloned

    @staticmethod
    def _clone_symbol_state(
        state: MarketDataSymbolState | Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if isinstance(state, MarketDataSymbolState):
            return state.model_dump(mode="python", exclude_none=True, exclude_unset=True)
        if isinstance(state, Mapping):
            return {k: v for k, v in state.items()}
        return None

    @staticmethod
    def _select_first_non_empty(values: Sequence[Any] | Iterable[Any]) -> str | None:
        for value in values:
            if isinstance(value, str):
                candidate = value.strip()
                if candidate:
                    return candidate
        return None

    @staticmethod
    def _should_retain_subscription_entry(entry: Mapping[str, Any]) -> bool:
        for flag_name in ("enable_dom", "enable_ticker", "enable_latest_price", "enable_bars"):
            if entry.get(flag_name) is True:
                return True
        for key in (
            "dom_subscribers",
            "ticker_subscribers",
            "latest_price_subscribers",
            "bar_subscribers",
            "subscribers",
        ):
            value = entry.get(key)
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                if value:
                    return True
        return False

    async def fetch_latest_bar(
        self,
        symbol: str,
        *,
        force_refresh: bool = False,
        subscription_id: str | None = None,
        timeframe: str | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        forming: bool = False,
    ) -> MarketLatestBarResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
            if timeframe is not None:
                params["timeframe"] = str(timeframe).strip()
            if sec_type is not None:
                params["sec_type"] = str(sec_type).strip()
            if exchange is not None:
                params["exchange"] = str(exchange).strip()
            if currency is not None:
                params["currency"] = str(currency).strip()
            if local_symbol is not None:
                params["local_symbol"] = str(local_symbol).strip()
        # False must be explicit: downstream defaults may differ between
        # independently deployed service versions.
        params["force_refresh"] = "true" if force_refresh else "false"
        if forming:
            params["forming"] = "true"
        try:
            payload = await asyncio.wait_for(
                self._request("GET", "/market/bar/latest", params=params),
                timeout=_LATEST_BAR_REQUEST_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise MarketDataServiceUnavailable(
                "Latest bar request timed out; retry when market data is available",
                retryable=True,
            ) from exc
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="bar",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        return MarketLatestBarResponse.model_validate(normalized)

    async def fetch_latest_dom(
        self,
        symbol: str,
        *,
        ensure_snapshot: bool = True,
        subscription_id: str | None = None,
    ) -> MarketLatestDOMResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        request_params: dict[str, Any] = {
            "ensure_snapshot": "true" if ensure_snapshot else "false",
        }
        if subscription_id is not None:
            request_params["subscription_id"] = normalized_identifier
        else:
            request_params["symbol"] = normalized_identifier
        payload = await self._request(
            "GET",
            "/market/dom/latest",
            params=request_params,
        )
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="dom",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        return MarketLatestDOMResponse.model_validate(normalized)

    async def fetch_latest_ticker(
        self,
        symbol: str,
        *,
        subscription_id: str | None = None,
        include_session: bool = False,
    ) -> MarketLatestTickerResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
        if include_session:
            params["include_session"] = "true"
        payload = await self._request(
            "GET",
            "/market/ticker/latest",
            params=params,
        )
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="ticker",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
        try:
            return MarketLatestTickerResponse.model_validate(normalized)
        except ValidationError as exc:
            LOGGER.warning("Market data returned an invalid ticker snapshot (%s errors)", exc.error_count())
            raise MarketDataServiceResponseError(502, "Market data returned an invalid ticker snapshot") from exc

    async def fetch_latest_price(
        self,
        symbol: str,
        *,
        subscription_id: str | None = None,
        snapshot: bool = True,
        force_refresh: bool = False,
        include_identity: bool = False,
    ) -> MarketDataPriceResponse:
        normalized_identifier = str(subscription_id or symbol).strip()
        params: dict[str, Any] = {}
        if subscription_id is not None:
            params["subscription_id"] = normalized_identifier
        else:
            params["symbol"] = normalized_identifier
        params["snapshot"] = "true" if snapshot else "false"
        params["force_refresh"] = "true" if force_refresh else "false"
        if include_identity:
            params["include_identity"] = "true"
        payload = await self._request(
            "GET",
            "/market/price/latest",
            params=params,
        )
        if include_identity:
            # Do not infer or backfill the identity of an exact subscription read.
            return MarketDataSubscribedPriceResponse.model_validate(payload)
        hints = self._subscription_cache.get(normalized_identifier, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            normalized_identifier,
            kind="ticker",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(normalized_identifier, {})
            symbol_value = normalized.get("symbol")
            if isinstance(symbol_value, str):
                cache["symbol"] = symbol_value
            sec_type_value = normalized.get("sec_type")
            if isinstance(sec_type_value, str):
                cache["sec_type"] = sec_type_value
        return MarketDataPriceResponse.model_validate(normalized)

    async def _ensure_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()

        client = self._client
        if client is not None:
            client_loop = self._client_loop
            recreate_client = False
            if client_loop is None:
                recreate_client = True
            else:
                if client_loop is not loop:
                    recreate_client = True
                elif client_loop.is_closed():
                    recreate_client = True
            if recreate_client:
                await self.aclose()

        if self._client is None:
            # Guard against an empty or missing base URL. When no base URL is
            # configured (and no resolver has provided one), constructing the
            # HTTP client would result in invalid requests. Raise a clear,
            # non-retryable error instead so callers can surface a meaningful
            # message and avoid httpx.InvalidURL.
            if not self._base_url:
                LOGGER.error("Market data client base URL is not configured")
                raise MarketDataServiceUnavailable(
                    "Market data client base URL is not configured",
                    retryable=False,
                )
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
            self._client_loop = loop
        return self._client

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str | None:
        if base_url is None:
            return None
        text = base_url.strip()
        if not text:
            return None
        normalized = text
        if "://" not in normalized:
            stripped = normalized.lstrip("/")
            if not stripped:
                return None
            normalized = f"http://{stripped}"
        parsed = urlsplit(normalized)
        path = parsed.path or ""
        if path.rstrip("/").lower() == "/api":
            parsed = parsed._replace(path="")
            normalized = urlunsplit(parsed)
        cleaned = normalized.rstrip("/") + "/"
        return cleaned

    async def _maybe_refresh_base_url(self) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            try:
                resolved = await resolver()
            except Exception:  # pragma: no cover - resolver failures are logged
                LOGGER.exception("Market data base URL resolver failed")
                return
            normalized = self._normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                changed = self.set_base_url(normalized)
                if changed:
                    LOGGER.info("Market data client base URL updated to %s", normalized)

    def _normalize_snapshot_payload(
        self,
        payload: Any,
        subscription_id: str | None,
        *,
        kind: str,
        symbol_hint: str | None = None,
        sec_type_hint: str | None = None,
    ) -> Any:
        if not isinstance(payload, Mapping):
            return payload

        data = dict(payload)
        normalized_subscription_id: str | None = None
        if isinstance(subscription_id, str):
            normalized_subscription_id = subscription_id.strip() or None

        if kind != "historical" and normalized_subscription_id:
            data.setdefault("subscription_id", normalized_subscription_id)

        normalized_symbol_hint: str | None
        if isinstance(symbol_hint, str):
            normalized_symbol_hint = symbol_hint.strip() or None
        else:
            normalized_symbol_hint = None

        normalized_sec_type_hint: str | None
        if isinstance(sec_type_hint, str):
            normalized_sec_type_hint = sec_type_hint.strip() or None
        else:
            normalized_sec_type_hint = None

        symbol = data.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            fallback_symbol = (
                self._infer_symbol_from_subscription(normalized_subscription_id)
                if normalized_subscription_id
                else None
            )
            symbol = normalized_symbol_hint or fallback_symbol
            if symbol:
                data["symbol"] = symbol
        else:
            symbol = symbol.strip()
            if normalized_symbol_hint and symbol != normalized_symbol_hint:
                symbol = normalized_symbol_hint
                data["symbol"] = symbol

        sec_type = data.get("sec_type")
        if not isinstance(sec_type, str) or not sec_type.strip():
            if normalized_sec_type_hint:
                data["sec_type"] = normalized_sec_type_hint
            sec_type = normalized_sec_type_hint
        else:
            sec_type = sec_type.strip()
            if normalized_sec_type_hint and sec_type != normalized_sec_type_hint:
                sec_type = normalized_sec_type_hint
                data["sec_type"] = sec_type

        metadata_obj = data.get("metadata")
        if isinstance(metadata_obj, Mapping):
            metadata: dict[str, Any] = dict(metadata_obj)
        else:
            metadata = {}
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)
        if metadata:
            data["metadata"] = metadata
        elif "metadata" in data:
            data.pop("metadata")

        data.pop("price_scale", None)
        data.pop("price_scale_source", None)
        data.pop("legacy_price_payload", None)

        return data

    def _normalize_symbol_state(
        self,
        payload: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
        request_mapping: Mapping[str, Any],
        latest_payloads: Sequence[Mapping[str, Any]] | None,
    ) -> dict[str, Any] | None:
        state: dict[str, Any]
        if isinstance(payload, MarketDataSymbolState):
            state = payload.model_dump()
        elif isinstance(payload, Mapping):
            state = dict(payload)
        else:
            state = {}

        def _clean(value: Any) -> str | None:
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
            return None

        symbol_candidates: list[str] = []
        existing_symbol = _clean(state.get("symbol"))
        if existing_symbol:
            symbol_candidates.append(existing_symbol)
        hint_symbol = _clean(symbol_hint)
        if hint_symbol:
            symbol_candidates.append(hint_symbol)
        request_symbol = _clean(request_mapping.get("symbol"))
        if request_symbol:
            symbol_candidates.append(request_symbol)

        if latest_payloads:
            for payload_entry in latest_payloads:
                if not isinstance(payload_entry, Mapping):
                    continue
                candidate = _clean(payload_entry.get("symbol"))
                if candidate:
                    symbol_candidates.append(candidate)

        if subscription_id:
            inferred_symbol = self._infer_symbol_from_subscription(subscription_id)
            if inferred_symbol:
                symbol_candidates.append(inferred_symbol)

        symbol_value = next((item for item in symbol_candidates if item), None)
        if symbol_value:
            state["symbol"] = symbol_value

        sec_type_candidates: list[str] = []
        existing_sec_type = _clean(state.get("sec_type"))
        if existing_sec_type:
            sec_type_candidates.append(existing_sec_type)
        hint_sec_type = _clean(sec_type_hint)
        if hint_sec_type:
            sec_type_candidates.append(hint_sec_type)
        request_sec_type = _clean(request_mapping.get("sec_type"))
        if request_sec_type:
            sec_type_candidates.append(request_sec_type)
        if latest_payloads:
            for payload_entry in latest_payloads:
                if not isinstance(payload_entry, Mapping):
                    continue
                candidate = _clean(payload_entry.get("sec_type"))
                if candidate:
                    sec_type_candidates.append(candidate)

        sec_type_value = next((item for item in sec_type_candidates if item), None)
        if sec_type_value:
            state["sec_type"] = sec_type_value

        for key in ("exchange", "currency", "local_symbol"):
            if _clean(state.get(key)):
                continue
            hint = _clean(request_mapping.get(key))
            if hint:
                state[key] = hint

        simplified = _clean(state.get("simplified"))
        if not simplified and symbol_value:
            simplified_symbol = self._simplify_identifier(symbol_value)
            if simplified_symbol:
                state["simplified"] = simplified_symbol

        state.pop("subscription_id", None)

        return state or None

    @staticmethod
    def _normalize_stream_key(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        token = value.strip().lower()
        if not token:
            return None
        mapping = {
            "latest_ticker": "ticker",
            "ticker": "ticker",
            "tickers": "ticker",
            "market.ticker": "ticker",
            "market_ticker": "ticker",
            "latest_dom": "dom",
            "dom": "dom",
            "orderbook": "dom",
            "market.dom": "dom",
            "market_dom": "dom",
            "book": "dom",
            "latest_bar": "bars",
            "bar": "bars",
            "bars": "bars",
            "market.bar": "bars",
            "market.bars": "bars",
            "historical": "historical",
            "historical_bars": "historical",
            "history": "historical",
        }
        return mapping.get(token, token)

    @staticmethod
    def _serialize_subscribers(value: Any) -> tuple[list[Any], set[str]]:
        if isinstance(value, MarketDataSubscriptionSubscriber):  # pragma: no cover - fast path
            serialized = value.model_dump()
            stream = serialized.get("stream")
            streams = {stream} if isinstance(stream, str) and stream else set()
            return [serialized], streams

        if isinstance(value, Mapping):
            flattened: list[Any] = []
            for _, entries in value.items():
                if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes, bytearray)):
                    flattened.extend(entries)
                elif entries is not None:
                    flattened.append(entries)
            iterable = flattened
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            iterable = value
        elif value is None:
            return [], set()
        else:
            iterable = [value]

        serialized: list[Any] = []
        streams: set[str] = set()
        for item in iterable:
            if item is None:
                continue
            payload: Mapping[str, Any] | None = None
            if hasattr(item, "model_dump"):
                try:
                    raw_dump = item.model_dump()
                except Exception:  # pragma: no cover - defensive
                    raw_dump = None
                if isinstance(raw_dump, Mapping):
                    payload = dict(raw_dump)
            if payload is None and isinstance(item, Mapping):
                payload = dict(item)

            if payload is not None:
                stream_name = payload.get("stream")
                if isinstance(stream_name, str) and stream_name:
                    streams.add(stream_name)
                serialized.append(payload)
            else:
                serialized.append(item)

        return serialized, streams

    def _normalize_subscribers(self, value: Any) -> list[dict[str, Any]]:
        serialized, _ = self._serialize_subscribers(value)
        normalized: list[dict[str, Any]] = []
        for item in serialized:
            if isinstance(item, Mapping):
                normalized.append(dict(item))
            elif hasattr(item, "model_dump"):
                try:
                    raw_dump = item.model_dump()
                except Exception:  # pragma: no cover - defensive
                    normalized.append({"value": item})
                else:
                    if isinstance(raw_dump, Mapping):
                        normalized.append(dict(raw_dump))
                    else:
                        normalized.append({"value": raw_dump})
            else:
                normalized.append({"value": item})
        return normalized

    @staticmethod
    def _interpret_feature_flag(value: Any) -> bool | None:
        if isinstance(value, Mapping):
            for key in ("enabled", "active"):
                flag = value.get(key)
                if isinstance(flag, bool):
                    return flag
        elif isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _is_stream_marked_active(entry: Any) -> bool | None:
        if not isinstance(entry, Mapping):
            return None

        for key in ("active", "enabled", "subscribed"):
            flag = entry.get(key)
            if isinstance(flag, bool):
                return flag

        status = entry.get("status")
        if isinstance(status, Mapping):
            for key in ("active", "enabled"):
                flag = status.get(key)
                if isinstance(flag, bool):
                    return flag
            state = status.get("state")
            if isinstance(state, str):
                normalized_state = state.strip().lower()
                if normalized_state in {"active", "enabled", "running"}:
                    return True
                if normalized_state in {"inactive", "disabled", "stopped"}:
                    return False

        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            for key in ("active", "enabled"):
                flag = metadata.get(key)
                if isinstance(flag, bool):
                    return flag

        subscribers = entry.get("subscribers")
        if isinstance(subscribers, Sequence) and not isinstance(
            subscribers, (str, bytes, bytearray)
        ):
            return len(subscribers) > 0

        return None

    @staticmethod
    def _derive_active_streams(
        streams_payload: Mapping[str, Any] | None,
        *,
        subscriber_streams: Iterable[str] | None = None,
        feature_payload: Mapping[str, Any] | None = None,
    ) -> set[str]:
        active: set[str] = set()
        if subscriber_streams:
            for stream_name in subscriber_streams:
                if isinstance(stream_name, str) and stream_name:
                    active.add(stream_name)

        if isinstance(streams_payload, Mapping):
            for stream_name, entry in streams_payload.items():
                flag = MarketDataServiceClient._is_stream_marked_active(entry)
                if flag is True and isinstance(stream_name, str) and stream_name:
                    active.add(stream_name)
                elif flag is False and stream_name in active:
                    active.discard(stream_name)

        if isinstance(feature_payload, Mapping):
            for stream_name, value in feature_payload.items():
                if not isinstance(stream_name, str) or not stream_name:
                    continue
                flag = MarketDataServiceClient._interpret_feature_flag(value)
                if flag is True:
                    active.add(stream_name)
                elif flag is False and stream_name in active:
                    active.discard(stream_name)

        return {name for name in active if isinstance(name, str) and name}

    def _normalize_streams_payload(
        self,
        payload: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
    ) -> dict[str, Any]:
        """Return a normalized mapping of stream entries keyed by canonical names."""

        if payload is None:
            return {}

        streams: dict[str, Any] = {}

        if isinstance(payload, Mapping):
            entries = list(payload.items())
        elif isinstance(payload, Sequence) and not isinstance(
            payload, (str, bytes, bytearray)
        ):
            entries = []
            for entry in payload:
                if not isinstance(entry, Mapping):
                    continue
                stream_identifier = (
                    entry.get("stream")
                    or entry.get("stream_id")
                    or entry.get("stream_key")
                    or entry.get("stream_type")
                    or entry.get("id")
                    or entry.get("name")
                )
                normalized_key = self._normalize_stream_key(stream_identifier)
                if not normalized_key:
                    continue
                entries.append((normalized_key, entry))
        else:
            # Treat scalar payloads as ticker snapshots for backward compatibility.
            normalized = self._normalize_stream_entry(
                "ticker",
                payload,
                subscription_id=subscription_id,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            return {"ticker": normalized} if normalized else {}

        for key, value in entries:
            normalized_key = self._normalize_stream_key(key) or key
            normalized_entry = self._normalize_stream_entry(
                normalized_key,
                value,
                subscription_id=subscription_id,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if normalized_entry is not None:
                streams[normalized_key] = normalized_entry

        return streams

    def _normalize_stream_entry(
        self,
        stream_key: str,
        entry: Any,
        *,
        subscription_id: str | None,
        symbol_hint: str | None,
        sec_type_hint: str | None,
    ) -> dict[str, Any] | None:
        """Normalize an individual stream entry."""

        payload_kind = "bar" if stream_key == "bars" else stream_key

        if isinstance(entry, Mapping):
            data = deepcopy(dict(entry))
        else:
            normalized_payload = self._normalize_snapshot_payload(
                entry,
                subscription_id,
                kind="historical" if stream_key == "historical" else payload_kind,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if isinstance(normalized_payload, Mapping):
                entry_payload: Any = dict(normalized_payload)
            else:
                entry_payload = normalized_payload
            result: dict[str, Any] = {"stream": stream_key}
            if entry_payload is not None:
                if stream_key == "historical" and isinstance(entry_payload, Sequence) and not isinstance(
                    entry_payload, (str, bytes, bytearray)
                ):
                    bars: list[Any] = []
                    for item in entry_payload:
                        normalized_bar = self._normalize_snapshot_payload(
                            item,
                            subscription_id,
                            kind="historical",
                            symbol_hint=symbol_hint,
                            sec_type_hint=sec_type_hint,
                        )
                        if isinstance(normalized_bar, Mapping):
                            cleaned_bar = dict(normalized_bar)
                            cleaned_bar.pop("subscription_id", None)
                            bars.append(cleaned_bar)
                        elif normalized_bar is not None:
                            bars.append(normalized_bar)
                    result["bars"] = bars
                else:
                    result["payload"] = entry_payload
            return result

        stream_value = data.get("stream")
        if isinstance(stream_value, str):
            normalized_stream = self._normalize_stream_key(stream_value)
            if normalized_stream:
                data["stream"] = normalized_stream
            else:
                stripped = stream_value.strip()
                data["stream"] = stripped or stream_value
        else:
            data["stream"] = stream_key

        payload_value = data.get("payload", _SENTINEL)
        bars_value = data.get("bars", _SENTINEL)

        if stream_key == "historical":
            bars_source: Any = _SENTINEL
            if payload_value is not _SENTINEL and isinstance(
                payload_value, Sequence
            ) and not isinstance(payload_value, (str, bytes, bytearray)):
                bars_source = payload_value
            elif bars_value is not _SENTINEL:
                bars_source = bars_value

            if bars_source is not _SENTINEL:
                bars: list[Any] = []
                if isinstance(bars_source, Sequence) and not isinstance(
                    bars_source, (str, bytes, bytearray)
                ):
                    for item in bars_source:
                        normalized_bar = self._normalize_snapshot_payload(
                            item,
                            subscription_id,
                            kind="historical",
                            symbol_hint=symbol_hint,
                            sec_type_hint=sec_type_hint,
                        )
                        if isinstance(normalized_bar, Mapping):
                            cleaned_bar = dict(normalized_bar)
                            cleaned_bar.pop("subscription_id", None)
                            bars.append(cleaned_bar)
                        elif normalized_bar is not None:
                            bars.append(normalized_bar)
                elif bars_source is not None:
                    normalized_bar = self._normalize_snapshot_payload(
                        bars_source,
                        subscription_id,
                        kind="historical",
                        symbol_hint=symbol_hint,
                        sec_type_hint=sec_type_hint,
                    )
                    if isinstance(normalized_bar, Mapping):
                        cleaned_bar = dict(normalized_bar)
                        cleaned_bar.pop("subscription_id", None)
                        bars.append(cleaned_bar)
                    elif normalized_bar is not None:
                        bars.append(normalized_bar)
                data["bars"] = bars
            if payload_value is not _SENTINEL and not isinstance(
                payload_value, Sequence
            ):
                normalized_payload = self._normalize_snapshot_payload(
                    payload_value,
                    subscription_id,
                    kind="historical",
                    symbol_hint=symbol_hint,
                    sec_type_hint=sec_type_hint,
                )
                if isinstance(normalized_payload, Mapping):
                    data["payload"] = dict(normalized_payload)
                elif normalized_payload is not None:
                    data["payload"] = normalized_payload
                else:
                    data.pop("payload", None)
            else:
                data.pop("payload", None)
        elif payload_value is not _SENTINEL:
            normalized_payload = self._normalize_snapshot_payload(
                payload_value,
                subscription_id,
                kind=payload_kind,
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
            )
            if isinstance(normalized_payload, Mapping):
                data["payload"] = dict(normalized_payload)
            elif normalized_payload is not None:
                data["payload"] = normalized_payload
            else:
                data.pop("payload", None)
        else:
            data.pop("payload", None)

        subscribers_value = data.get("subscribers")
        if isinstance(subscribers_value, Sequence) and not isinstance(
            subscribers_value, (str, bytes, bytearray)
        ):
            normalized_subscribers: list[Any] = []
            for subscriber in subscribers_value:
                if isinstance(subscriber, Mapping):
                    subscriber_data = dict(subscriber)
                    metadata = subscriber_data.get("metadata")
                    metadata_payload = (
                        dict(metadata) if isinstance(metadata, Mapping) else {}
                    )
                    if symbol_hint:
                        metadata_payload["symbol"] = symbol_hint
                    if sec_type_hint:
                        metadata_payload["sec_type"] = sec_type_hint
                    subscriber_data["metadata"] = metadata_payload
                    normalized_subscribers.append(subscriber_data)
                else:
                    normalized_subscribers.append(subscriber)
            data["subscribers"] = normalized_subscribers

        data.pop("stream_key", None)
        data.pop("stream_type", None)

        return data
    @staticmethod
    def _normalize_stream_key(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        token = value.strip().lower()
        if not token:
            return None
        mapping = {
            "latest_ticker": "ticker",
            "ticker": "ticker",
            "tickers": "ticker",
            "market.ticker": "ticker",
            "market_ticker": "ticker",
            "latest_dom": "dom",
            "dom": "dom",
            "orderbook": "dom",
            "market.dom": "dom",
            "market_dom": "dom",
            "book": "dom",
            "latest_bar": "bars",
            "bar": "bars",
            "bars": "bars",
            "market.bar": "bars",
            "market.bars": "bars",
            "historical": "historical",
            "historical_bars": "historical",
            "history": "historical",
        }
        return mapping.get(token, token)

    @staticmethod
    def _extract_metadata_value(payload: Mapping[str, Any], *keys: str) -> str | None:
        metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
        if not isinstance(metadata, Mapping):
            return None
        for key in keys:
            value = metadata.get(key)
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped
        return None

    @staticmethod
    def _simplify_identifier(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        simplified = re.sub(r"\s+", "", value).upper()
        return simplified or None

    @staticmethod
    def _infer_symbol_from_subscription(subscription_id: str) -> str | None:
        token = subscription_id.strip()
        if not token:
            return None
        if "|" in token:
            # Gracefully degrade when encountering a legacy composite identifier
            token = token.split("|", 1)[0].strip()
        return token.upper()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        expect_mapping: bool = True,
    ) -> Any:
        await self._maybe_refresh_base_url()
        # A degraded health response does not mean cached/read-only endpoints
        # are unavailable. Do not add the full readiness wait to a request when
        # a concrete endpoint is already known.
        if not self._base_url:
            await self._wait_until_ready()
        target_path = path.strip()
        if target_path.startswith("/"):
            target_path = target_path.lstrip("/")
        request_headers: dict[str, str] = {}
        request_id = self._request_id_manager.get_request_id()
        if request_id:
            request_headers["X-Request-ID"] = request_id

        normalized_method = method.upper().strip()
        retries = self._retry_attempts if normalized_method in {"GET", "HEAD", "OPTIONS"} else 0

        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request_with_recovery(
                    method=method,
                    path=path,
                    target_path=target_path,
                    params=params,
                    json=json,
                    headers=request_headers or None,
                ),
                refresh_base_url=self._maybe_refresh_base_url,
                retry_attempts=retries,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
                retryable=(_RetryableMarketDataRequestError,),
            )
        except _RetryableMarketDataRequestError as exc:
            message = str(exc).strip() or "Market data service request failed"
            raise MarketDataServiceUnavailable(message, retryable=True) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            cleaned_params = self._clean_request_metadata(params)
            cleaned_json = self._clean_request_metadata(json)
            context: dict[str, Any] | None = None
            subscription_id = None
            if isinstance(json, Mapping):
                raw_subscription = json.get("subscription_id")
                if isinstance(raw_subscription, str) and raw_subscription.strip():
                    subscription_id = raw_subscription.strip()
            if subscription_id:
                hints = self._subscription_cache.get(subscription_id, {})
                context = {"subscription_id": subscription_id}
                symbol_hint = hints.get("symbol")
                if isinstance(symbol_hint, str):
                    context["symbol"] = symbol_hint
                sec_type_hint = hints.get("sec_type")
                if isinstance(sec_type_hint, str):
                    context["sec_type"] = sec_type_hint
            retry_after = response.headers.get("Retry-After", "")
            retry_after = (retry_after if response.status_code == 503 and retry_after.isascii()
                           and retry_after.isdecimal() and len(retry_after) <= 4 else None)
            raise MarketDataServiceResponseError(
                response.status_code,
                detail,
                method=method.upper(),
                path=path,
                params=cleaned_params,
                json=cleaned_json,
                context=context,
                retry_after=retry_after,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise MarketDataServiceResponseError(
                502,
                "Market data service returned invalid JSON",
            ) from exc

        if expect_mapping and not isinstance(data, Mapping):
            raise MarketDataServiceResponseError(
                502,
                "Market data service returned an unexpected payload",
            )

        return data

    async def _send_request_with_recovery(
        self,
        *,
        method: str,
        path: str,
        target_path: str,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        request_timeout: float | httpx.Timeout = self._timeout
        if target_path.rstrip("/").endswith("market/historical"):
            # Leave time to reread the cache after the 120-second backfill wait.
            request_timeout = 130.0 if params and params.get("wait_for_backfill") == "true" else 15.0
        try:
            return await client.request(
                method,
                target_path,
                params=params,
                json=json,
                headers=headers,
                timeout=request_timeout,
            )
        except RuntimeError as exc:
            text = str(exc)
            try:
                await self.aclose()
                await self._maybe_refresh_base_url()
            except Exception:
                pass
            if "Event loop is closed" in text:
                await asyncio.sleep(0.05)
                client = await self._ensure_client()
                try:
                    return await client.request(
                        method,
                        target_path,
                        params=params,
                        json=json,
                        headers=headers,
                        timeout=request_timeout,
                    )
                except Exception:
                    try:
                        self.set_base_url(self._base_url or None)
                    except Exception:
                        pass
                    await asyncio.sleep(0.05)
                    client = await self._ensure_client()
                    try:
                        return await client.request(
                            method,
                            target_path,
                            params=params,
                            json=json,
                            headers=headers,
                            timeout=request_timeout,
                        )
                    except Exception as retry_exc:
                        raise _RetryableMarketDataRequestError("Event loop is closed") from retry_exc
            raise _RetryableMarketDataRequestError("Market data service request failed") from exc
        except httpx.TimeoutException as exc:
            raise _RetryableMarketDataRequestError("Market data service request failed") from exc
        except httpx.InvalidURL as exc:
            LOGGER.error(
                "Market data request failed due to invalid URL for %s %s: %s",
                method.upper(),
                path,
                exc,
            )
            raise MarketDataServiceUnavailable(
                "Market data service request failed",
                retryable=False,
            ) from exc
        except httpx.RequestError as exc:
            retryable = isinstance(
                exc,
                (
                    httpx.ConnectError,
                    httpx.RemoteProtocolError,
                    httpx.NetworkError,
                    httpx.TransportError,
                ),
            )
            log = LOGGER.warning if retryable else LOGGER.error
            log("Market data request error for %s %s: %s", method.upper(), path, exc)
            if retryable:
                raise _RetryableMarketDataRequestError("Market data service request failed") from exc
            raise MarketDataServiceUnavailable(
                "Market data service request failed",
                retryable=False,
            ) from exc

    async def is_ready(self) -> bool:
        try:
            await self._maybe_refresh_base_url()
            return await self._probe_ready()
        except Exception:
            return False

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=self._maybe_refresh_base_url,
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: MarketDataServiceUnavailable("Market data service is not ready"),
        )

    async def stream_subscription_snapshots(self, subscription_id):
        await self._maybe_refresh_base_url()
        client = await self._ensure_client()
        async with client.stream('GET','market/subscription/events',params={'subscription_id':subscription_id},
                timeout=httpx.Timeout(self._timeout,read=None)) as response:
            if response.status_code >= 400:
                raise MarketDataServiceResponseError(response.status_code,'Market subscription event source is unavailable')
            async for line in response.aiter_lines():
                if not line.startswith('data:'):
                    continue
                if len(line) > 8*1024*1024:
                    raise MarketDataServiceError('Market event exceeds payload limit')
                packet = json.loads(line[5:])
                if not isinstance(packet,Mapping) or packet.get('subscription_id') != subscription_id or not isinstance(packet.get('snapshots'),Mapping):
                    raise MarketDataServiceError('Market event changed subscription scope')
                yield packet
                if packet.get('status') == 'closed':
                    return
            raise httpx.ReadError('Market subscription event transport ended')

    async def _probe_ready(self) -> bool:
        if not self._base_url:
            return False
        timeout_value = self._readiness_timeout
        timeout = httpx.Timeout(
            connect=timeout_value,
            read=timeout_value,
            write=timeout_value,
            pool=timeout_value,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout,
                transport=self._transport,
            ) as probe:
                response = await probe.get("healthz")
        except Exception:
            return False
        if response.status_code >= 400:
            return False
        try:
            payload = response.json()
        except ValueError:
            return True
        if not isinstance(payload, Mapping):
            return True
        status = str(payload.get("status") or "").strip().lower()
        if not status:
            return True
        if status in {"ok", "ready", "healthy", "up", "degraded", "online"}:
            return True
        if status in {"down", "error", "unavailable", "failed", "critical"}:
            return False
        return True

    @staticmethod
    def _clean_request_metadata(
        payload: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not payload:
            return None
        cleaned: dict[str, Any] = {}
        for key, value in payload.items():
            if value is None:
                continue
            normalized_key = key.replace("_", "").replace("-", "").lower()
            if normalized_key in {
                "accesstoken",
                "apikey",
                "apitoken",
                "credential",
                "password",
                "secret",
                "token",
            }:
                cleaned[key] = "***"
                continue
            if isinstance(value, (str, int, float, bool)):
                cleaned[key] = value
            elif isinstance(value, (list, tuple)):
                filtered = [
                    item
                    for item in value
                    if isinstance(item, (str, int, float, bool)) or item is None
                ]
                if filtered:
                    cleaned[key] = filtered
            else:
                cleaned[key] = str(value)
        return cleaned or None

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        """Return a human-friendly error string, preserving reason and hint when present.

        The downstream service often returns a JSON payload with a "detail" field
        that can be either a string or a mapping. When it's a mapping, we look for
        "message", "reason", and "hint" keys to construct a concise message so
        callers can surface actionable context (e.g., invalid timeframe).
        """
        try:
            payload = response.json()
        except ValueError:
            return response.text or None

        def _compose(detail_obj: Mapping[str, Any]) -> str | None:
            base = detail_obj.get("message")
            base_text = base if isinstance(base, str) and base.strip() else None
            reason = detail_obj.get("reason")
            hint = detail_obj.get("hint")
            extras: list[str] = []
            if isinstance(reason, str) and reason.strip():
                extras.append(f"reason={reason.strip()}")
            if hint is not None:
                # Render hint compactly for readability; avoid introducing heavy parsing.
                hint_text = hint if isinstance(hint, str) else str(hint)
                hint_text = hint_text.strip() if isinstance(hint_text, str) else hint_text
                if hint_text:
                    extras.append(f"hint={hint_text}")
            if base_text and extras:
                return f"{base_text} ({'; '.join(extras)})"
            if base_text:
                return base_text
            # Fall back to any extras if no base message was provided
            if extras:
                return "; ".join(extras)
            return None

        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
            if isinstance(detail, Mapping):
                composed = _compose(detail)
                if composed:
                    return composed
            # Some services may place message/reason/hint at the top level
            composed = _compose(payload)
            if composed:
                return composed
            return response.text or None

        return response.text or None

    def _normalize_subscription_response(
        self,
        payload: Any,
        *,
        request: Mapping[str, Any] | None = None,
    ) -> Any:
        if not isinstance(payload, Mapping):
            return payload

        data = dict(payload)
        subscription_block = data.get("subscription")
        if isinstance(subscription_block, Mapping):
            merged = dict(subscription_block)
            identifier = merged.get("subscription_id") or merged.get("id")
            if (
                isinstance(identifier, str)
                and identifier.strip()
                and "subscription_id" not in data
            ):
                data["subscription_id"] = identifier
            for key in (
                "subscription_id",
                "symbol",
                "sec_type",
                "exchange",
                "currency",
                "local_symbol",
                "symbol_state",
                "symbol_metadata",
                "stop_allowed",
            ):
                if key not in data and key in merged:
                    data[key] = merged[key]

            # Propagate status from nested subscription block if present
            if "status" not in data and "status" in merged:
                data["status"] = merged["status"]

            block_streams = merged.get("streams")
            if block_streams is not None and "streams" not in data:
                data["streams"] = block_streams
            elif "streams" not in data:
                legacy_snapshots = merged.get("snapshots")
                if legacy_snapshots is not None:
                    data["streams"] = legacy_snapshots

            block_subscribers = merged.get("subscribers")
            if block_subscribers is not None and "subscribers" not in data:
                data["subscribers"] = block_subscribers

            for key in (
                "dom_subscribers",
                "ticker_subscribers",
                "latest_price_subscribers",
                "bar_subscribers",
            ):
                if key not in data and key in merged:
                    data[key] = merged[key]

            block_features = merged.get("features")
            if isinstance(block_features, Mapping):
                data["features"] = deepcopy(block_features)

            block_enable = merged.get("enable")
            if isinstance(block_enable, Mapping) and "enable" not in data:
                data["enable"] = dict(block_enable)
            for key, field_name in (
                ("enable_dom", "enable_dom"),
                ("enable_ticker", "enable_ticker"),
                ("enable_latest_price", "enable_latest_price"),
                ("enable_bars", "enable_bars"),
            ):
                if field_name in data:
                    continue
                toggle_value = merged.get(key)
                if isinstance(toggle_value, bool):
                    data[field_name] = toggle_value

            data.pop("subscription", None)

        request_mapping = dict(request) if isinstance(request, Mapping) else {}
        subscription_id = data.get("subscription_id")
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            subscription_id = request_mapping.get("subscription_id")
        symbol_hint = request_mapping.get("symbol")
        sec_type_hint = request_mapping.get("sec_type")

        if isinstance(symbol_hint, str) and symbol_hint.strip():
            data.setdefault("symbol", symbol_hint.strip())
        if isinstance(sec_type_hint, str) and sec_type_hint.strip():
            data.setdefault("sec_type", sec_type_hint.strip())

        normalized_subscription_id: str | None = None
        if isinstance(subscription_id, str):
            normalized_subscription_id = subscription_id.strip() or None

        enable_block = data.get("enable")
        if isinstance(enable_block, Mapping):
            for key, field_name in (
                ("dom", "enable_dom"),
                ("ticker", "enable_ticker"),
                ("bars", "enable_bars"),
            ):
                if field_name in data:
                    continue
                toggle = enable_block.get(key)
                if isinstance(toggle, bool):
                    data[field_name] = toggle
                elif toggle is not None:
                    data[field_name] = bool(toggle)

        stream_payload = data.get("streams")
        legacy_payload = data.pop("snapshots", None)
        if stream_payload is None and legacy_payload is not None:
            stream_payload = legacy_payload

        streams = self._normalize_streams_payload(
            stream_payload,
            subscription_id=normalized_subscription_id,
            symbol_hint=symbol_hint,
            sec_type_hint=sec_type_hint,
        )
        if streams:
            data["streams"] = streams
        elif stream_payload is not None:
            data["streams"] = {}
        else:
            data.pop("streams", None)
        data.pop("snapshot", None)

        latest_payloads: list[Any] = []
        for entry_key, entry_value in streams.items():
            if not isinstance(entry_value, Mapping):
                continue
            if entry_key in {"ticker", "bars", "dom"}:
                payload_obj = entry_value.get("payload")
                if isinstance(payload_obj, Mapping):
                    latest_payloads.append(payload_obj)

        symbol_state = self._normalize_symbol_state(
            data.get("symbol_state") or data.get("symbol_metadata"),
            subscription_id=normalized_subscription_id,
            symbol_hint=symbol_hint,
            sec_type_hint=sec_type_hint,
            request_mapping=request_mapping,
            latest_payloads=latest_payloads,
        )
        if symbol_state:
            data["symbol_state"] = symbol_state

        raw_subscribers = data.pop("subscribers", None)
        normalized_subscribers = self._normalize_subscribers(raw_subscribers)
        if normalized_subscribers:
            data["subscribers"] = normalized_subscribers
        elif raw_subscribers is not None:
            data["subscribers"] = []

        features_payload = data.get("features")
        if isinstance(features_payload, Mapping):
            data["features"] = deepcopy(features_payload)
        elif features_payload is not None:
            data["features"] = {}

        if not isinstance(data.get("stop_allowed"), bool):
            data["stop_allowed"] = True

        # Ensure status is present and normalized. If missing, infer from request.
        status_value = data.get("status")
        if isinstance(status_value, str):
            stripped = status_value.strip()
            data["status"] = stripped or None
        if not isinstance(data.get("status"), str) or not data["status"]:
            req_sub_id = request_mapping.get("subscription_id")
            if isinstance(req_sub_id, str) and req_sub_id.strip():
                data["status"] = "attached"
            else:
                data["status"] = "created"

        return data
