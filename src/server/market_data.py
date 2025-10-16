"""Market data catalog indexing and backfill management utilities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence, TYPE_CHECKING
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .pricing import PriceNormalizer

if find_spec("queue_manager") is not None:
    from queue_manager.queue import TaskQueue
else:  # pragma: no cover - fallback when executed as part of the src package
    from src.queue_manager.queue import TaskQueue

if TYPE_CHECKING:  # pragma: no cover - used for type hints only
    from src.market_data.storage import HistoricalDataProvider as HistoricalDataProviderType
else:  # pragma: no cover - avoid importing heavy dependency eagerly
    HistoricalDataProviderType = Any

try:  # pragma: no cover - optional dependency at runtime
    from market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider
except Exception:  # pragma: no cover - fallback or missing dependency
    try:
        from src.market_data.storage import HistoricalDataProvider as _RuntimeHistoricalDataProvider  # type: ignore
    except Exception:  # pragma: no cover - pyarrow missing or incompatible
        _RuntimeHistoricalDataProvider = None  # type: ignore[assignment]

_SENTINEL = object()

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
    "MarketDataSubscriptionResponse",
    "MarketDataSubscriptionStartRequest",
    "MarketDataSubscriptionStopRequest",
    "MarketDataSubscriptionStopResponse",
    "MarketLatestBarResponse",
    "MarketLatestDOMResponse",
    "MarketLatestTickerResponse",
]


_TICKER_PRICE_FIELDS = (
    "bid",
    "ask",
    "last",
    "close",
    "open",
    "high",
    "low",
    "mid_price",
    "mark_price",
    "previous_close",
    "settlement",
)

_BAR_PRICE_FIELDS = ("open", "high", "low", "close")


def _coerce_scale_value(value: Any) -> float | None:
    """Attempt to convert a potential scale value to ``float``."""

    if value is None:
        return None
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return None
    if scale <= 0.0:
        return None
    return scale


def _coerce_source(value: Any) -> str | None:
    """Normalize a textual price scale source."""

    if not isinstance(value, str):
        return None
    token = value.strip()
    return token or None


def _scale_numeric(value: Any, scale: float) -> float | Any:
    """Scale a numeric value by the provided factor when possible."""

    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return value
    return numeric * scale


def _scale_order_book_levels(levels: Any, scale: float) -> Any:
    """Return a scaled copy of the provided DOM levels."""

    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)):
        return levels
    scaled: list[Any] = []
    for level in levels:
        if isinstance(level, Mapping):
            entry = dict(level)
            if "price" in entry:
                entry["price"] = _scale_numeric(entry.get("price"), scale)
            scaled.append(entry)
        else:
            scaled.append(level)
    return scaled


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
        }


class MarketDataCatalog:
    """Index available market data files grouped by symbol and data type."""

    def __init__(self, base_path: str | Path = Path("data/market-data")) -> None:
        self._base_path = Path(base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, dict[str, list[CatalogEntry]]] = {}
        self._lock = asyncio.Lock()
        self._loaded = False
        self._last_refreshed: datetime | None = None

    @property
    def base_path(self) -> Path:
        return self._base_path

    @property
    def last_refreshed(self) -> datetime | None:
        return self._last_refreshed

    async def refresh_catalog(self) -> None:
        """Rebuild the catalog by scanning the market data directory."""

        index, refreshed_at = await asyncio.to_thread(self._scan_filesystem)
        async with self._lock:
            self._index = index
            self._loaded = True
            self._last_refreshed = refreshed_at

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

    def _scan_filesystem(self) -> tuple[dict[str, dict[str, list[CatalogEntry]]], datetime]:
        """Traverse the market data directory and build an index."""

        refreshed_at = datetime.now(timezone.utc)
        index: dict[str, dict[str, list[CatalogEntry]]] = {}
        base_path = self._base_path
        if not base_path.exists():
            return index, refreshed_at

        for data_type_dir in base_path.iterdir():
            if not data_type_dir.is_dir():
                continue
            data_type = data_type_dir.name

            for symbol_dir in data_type_dir.iterdir():
                if not symbol_dir.is_dir():
                    continue
                symbol = symbol_dir.name
                entries: list[CatalogEntry] = []

                for file_path in symbol_dir.glob("**/*"):
                    if not file_path.is_file():
                        continue
                    start, end = _parse_time_range(file_path.stem)
                    stat = file_path.stat()
                    entries.append(
                        CatalogEntry(
                            symbol=symbol,
                            data_type=data_type,
                            start=start,
                            end=end,
                            path=file_path,
                            size_bytes=stat.st_size,
                            updated_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                        )
                    )

                if entries:
                    entries.sort(key=_catalog_sort_key)
                    index.setdefault(data_type, {})[symbol] = entries

        return index, refreshed_at


def _catalog_sort_key(entry: CatalogEntry) -> tuple[datetime, datetime]:
    start = entry.start or datetime.min.replace(tzinfo=timezone.utc)
    return start, entry.updated_at


def _parse_time_range(stem: str) -> tuple[datetime | None, datetime | None]:
    """Attempt to parse start/end timestamps from a filename stem."""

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
    ) -> None:
        self._queue: TaskQueue | None = queue
        self._catalog: MarketDataCatalog | None = catalog
        self._jobs: dict[str, BackfillJob] = {}
        self._lock = asyncio.Lock()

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
            await self._catalog.refresh_catalog()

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
            await self.append_log(job.id, "Requesting historical bars from market data service")

            response = await client.fetch_historical(
                symbol=job.symbol,
                timeframe=job.data_type,
                start=job.start,
                end=job.end,
            )

            bars = response.items
            record_count = len(bars)
            timeframe = response.timeframe or job.data_type
            source_start = response.start.isoformat() if response.start else None
            source_end = response.end.isoformat() if response.end else None

            if not bars:
                await self.append_log(job.id, "Downstream service returned no bars")
                return {
                    "file_path": None,
                    "record_count": 0,
                    "timeframe": timeframe,
                    "source_start": source_start,
                    "source_end": source_end,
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

            if source_start is None and payload:
                source_start = payload[0]["timestamp"].isoformat()
            if source_end is None and payload:
                source_end = payload[-1]["timestamp"].isoformat()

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
            job.logs.append(message)
            job.updated_at = datetime.now(timezone.utc)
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


class MarketDataRangeResponse(BaseModel):
    """Payload returned when querying raw historical bars."""

    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(..., description="Symbol identifier")
    timeframe: str = Field(..., description="Timeframe of the cached data")
    count: int = Field(..., ge=0, description="Number of bars returned")
    items: list[MarketDataBarPayload] = Field(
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

    timestamp: datetime = Field(..., description="Timestamp of the bar in UTC")
    open: float = Field(..., description="Open price")
    high: float = Field(..., description="High price")
    low: float = Field(..., description="Low price")
    close: float = Field(..., description="Close price")
    volume: float | None = Field(None, description="Volume for the interval")
    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the market data service"
    )
    price_scale: float = Field(
        1.0, description="Normalization scale applied to price fields"
    )
    price_scale_source: str | None = Field(
        None, description="Source used to determine the price scale"
    )


class MarketLatestDOMResponse(BaseModel):
    """Level 2 order book snapshot returned by the market data service."""

    model_config = ConfigDict(extra="allow")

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
    price_scale: float = Field(
        1.0, description="Normalization scale applied to DOM price levels"
    )
    price_scale_source: str | None = Field(
        None, description="Source used to determine the price scale"
    )


class MarketLatestTickerResponse(BaseModel):
    """Real-time ticker snapshot returned by the market data service."""

    model_config = ConfigDict(extra="allow")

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
    price_scale: float = Field(
        1.0, description="Normalization scale applied to price fields"
    )
    price_scale_source: str | None = Field(
        None, description="Source used to determine the price scale"
    )


class MarketDataSubscriptionStartRequest(BaseModel):
    """Request payload for creating or updating a streaming subscription."""

    subscription_id: str | None = Field(
        None, min_length=1, description="Existing subscription identifier"
    )
    owner_id: str | None = Field(
        None, min_length=1, description="Logical owner of the subscription"
    )
    symbol: str = Field(..., min_length=1, description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    local_symbol: str | None = Field(None, description="Local symbol override")
    enable_dom: bool = Field(True, description="Whether to stream DOM updates")
    enable_ticker: bool = Field(True, description="Whether to stream tick updates")
    enable_bars: bool = Field(True, description="Whether to stream bars")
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
    bar_duration: str | None = Field(None, description="Historical duration to load")
    bar_what_to_show: str | None = Field(
        None, description="IB whatToShow argument for bars"
    )
    bar_use_rth: bool | None = Field(None, description="Limit bars to regular trading")
    keep_up_to_date: bool = Field(True, description="Keep the subscription active")
    auto_restart: bool | None = Field(
        None, description="Automatically restart on transient failures"
    )
    restart_delay_seconds: float | None = Field(
        None, ge=0, description="Delay before attempting restarts"
    )
    metadata: dict[str, Any] | None = Field(None, description="Arbitrary metadata")

    def to_payload(self) -> dict[str, Any]:
        """Serialize the request for downstream HTTP transport."""

        return self.model_dump(exclude_none=True)


class MarketDataSubscriptionResponse(BaseModel):
    """Response payload returned by the subscription start endpoint."""

    model_config = ConfigDict(extra="allow")

    subscription_id: str = Field(..., description="Assigned subscription identifier")
    historical_bars: list[dict[str, Any]] = Field(
        default_factory=list, description="Historical bars returned during bootstrap"
    )
    latest_bar: dict[str, Any] | None = Field(
        None, description="Most recent bar snapshot if available"
    )
    latest_dom: dict[str, Any] | None = Field(
        None, description="Most recent DOM snapshot if available"
    )
    latest_ticker: dict[str, Any] | None = Field(
        None, description="Most recent ticker snapshot if available"
    )


class MarketDataSubscriptionStopRequest(BaseModel):
    """Request payload for cancelling a streaming subscription."""

    subscription_id: str = Field(..., min_length=1, description="Subscription id")
    owner_id: str | None = Field(
        None, min_length=1, description="Logical owner releasing the subscription"
    )

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class MarketDataSubscriptionStopResponse(BaseModel):
    """Response returned when cancelling a subscription."""

    subscription_id: str = Field(..., description="Cancelled subscription identifier")


class MarketDataSubscriptionConfig(BaseModel):
    """Configuration metadata returned when listing subscriptions."""

    model_config = ConfigDict(extra="allow")

    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    sec_type: str | None = Field(None, description="Security type")
    exchange: str | None = Field(None, description="Exchange code")
    currency: str | None = Field(None, description="Currency code")
    enable_dom: bool | None = Field(None, description="Whether DOM is enabled")
    enable_ticker: bool | None = Field(None, description="Whether tickers are enabled")
    enable_bars: bool | None = Field(None, description="Whether bars are enabled")
    metadata: dict[str, Any] | None = Field(None, description="Custom metadata")


class MarketDataPriceResponse(BaseModel):
    """Simplified price response derived from the latest ticker snapshot."""

    subscription_id: str = Field(..., description="Subscription identifier")
    symbol: str = Field(..., description="Instrument symbol")
    price: float | None = Field(None, description="Derived price for the instrument")
    price_source: str | None = Field(
        None, description="Source field used when deriving the price"
    )
    timestamp: datetime | None = Field(
        None, description="Timestamp associated with the derived price"
    )
    bid: float | None = Field(None, description="Last known bid price")
    ask: float | None = Field(None, description="Last known ask price")
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the market data service"
    )
    price_scale: float = Field(
        1.0, description="Normalization scale applied to price fields"
    )
    price_scale_source: str | None = Field(
        None, description="Source used to determine the price scale"
    )

    @classmethod
    def from_ticker(cls, ticker: MarketLatestTickerResponse) -> "MarketDataPriceResponse":
        price, source = _derive_price_from_ticker(ticker)
        metadata: dict[str, Any] | None = None
        if ticker.metadata:
            metadata = dict(ticker.metadata)
        else:
            metadata = {}
        if ticker.price_scale is not None:
            metadata.setdefault("price_scale", ticker.price_scale)
        if ticker.price_scale_source:
            metadata.setdefault("price_scale_source", ticker.price_scale_source)
        return cls(
            subscription_id=ticker.subscription_id,
            symbol=ticker.symbol,
            price=price,
            price_source=source,
            timestamp=ticker.timestamp,
            bid=ticker.bid,
            ask=ticker.ask,
            metadata=metadata,
            price_scale=ticker.price_scale,
            price_scale_source=ticker.price_scale_source,
        )


def _derive_price_from_ticker(
    ticker: MarketLatestTickerResponse,
) -> tuple[float | None, str | None]:
    candidates: list[tuple[float | None, str]] = [
        (ticker.last, "last"),
        (ticker.mid_price, "mid"),
        (ticker.close, "close"),
    ]
    for value, source in candidates:
        if value is not None:
            return float(value), source
    if ticker.bid is not None and ticker.ask is not None:
        return (float(ticker.bid) + float(ticker.ask)) / 2.0, "average"
    if ticker.bid is not None:
        return float(ticker.bid), "bid"
    if ticker.ask is not None:
        return float(ticker.ask), "ask"
    return None, None


class MarketDataServiceError(RuntimeError):
    """Base exception raised for market data proxy errors."""


@dataclass(slots=True)
class MarketDataServiceResponseError(MarketDataServiceError):
    """Raised when the downstream service returns an error response."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial formatting helper
        message = self.detail or "Market data service returned an error"
        return f"{message} (status={self.status_code})"


class MarketDataServiceUnavailable(MarketDataServiceError):
    """Raised when the downstream market data service cannot be reached."""


class MarketDataServiceClient:
    """HTTP client wrapper for the downstream Market Data service."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        price_normalizer: PriceNormalizer | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._normalizer = price_normalizer or PriceNormalizer()
        self._subscription_cache: dict[str, dict[str, Any]] = {}

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> MarketDataRangeResponse:
        params: dict[str, Any] = {"symbol": symbol}
        if timeframe:
            params["timeframe"] = timeframe
        if start:
            params["start"] = _ensure_utc(start).isoformat()
        if end:
            params["end"] = _ensure_utc(end).isoformat()

        payload = await self._request("GET", "/market/historical", params=params)
        return MarketDataRangeResponse.model_validate(payload)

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
        subscription_id = None
        if isinstance(normalized, Mapping):
            raw_id = normalized.get("subscription_id")
            if isinstance(raw_id, str):
                subscription_id = raw_id
        if subscription_id:
            symbol_hint = body.get("symbol") if isinstance(body, Mapping) else None
            sec_type_hint = body.get("sec_type") if isinstance(body, Mapping) else None
            entry = self._subscription_cache.setdefault(subscription_id, {})
            if symbol_hint:
                entry["symbol"] = symbol_hint
            if sec_type_hint:
                entry["sec_type"] = sec_type_hint
            scale_candidate = None
            source_candidate = None
            if isinstance(normalized, Mapping):
                for key in ("latest_ticker", "latest_bar", "latest_dom"):
                    snapshot = normalized.get(key)
                    if not isinstance(snapshot, Mapping):
                        continue
                    if scale_candidate is None:
                        scale_candidate = _coerce_scale_value(snapshot.get("price_scale"))
                    if source_candidate is None:
                        source_candidate = _coerce_source(
                            snapshot.get("price_scale_source")
                        )
                    if scale_candidate is not None and source_candidate:
                        break
                if scale_candidate is None or not source_candidate:
                    historical = normalized.get("historical_bars")
                    if isinstance(historical, Sequence):
                        for item in historical:
                            if not isinstance(item, Mapping):
                                continue
                            if scale_candidate is None:
                                scale_candidate = _coerce_scale_value(
                                    item.get("price_scale")
                                )
                            if source_candidate is None:
                                source_candidate = _coerce_source(
                                    item.get("price_scale_source")
                                )
                            if scale_candidate is not None and source_candidate:
                                break
            if scale_candidate is not None:
                entry["price_scale"] = scale_candidate
            if source_candidate:
                entry["price_scale_source"] = source_candidate
        return MarketDataSubscriptionResponse.model_validate(normalized)

    async def stop_subscription(
        self,
        subscription: MarketDataSubscriptionStopRequest | str,
        *,
        owner_id: str | None = None,
    ) -> MarketDataSubscriptionStopResponse:
        if isinstance(subscription, MarketDataSubscriptionStopRequest):
            body = subscription.to_payload()
        else:
            body = {"subscription_id": subscription}
            if owner_id is not None:
                body["owner_id"] = owner_id
        response = await self._request(
            "POST",
            "/market/subscription/stop",
            json=body,
        )
        result = MarketDataSubscriptionStopResponse.model_validate(response)
        self._subscription_cache.pop(result.subscription_id, None)
        return result

    async def list_subscriptions(self) -> list[MarketDataSubscriptionConfig]:
        response = await self._request(
            "GET", "/market/subscription", expect_mapping=False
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
        for config in configs:
            self._subscription_cache[config.subscription_id] = {
                "symbol": config.symbol,
                "sec_type": config.sec_type,
            }
        return configs

    async def fetch_latest_bar(self, subscription_id: str) -> MarketLatestBarResponse:
        payload = await self._request(
            "GET",
            "/market/bar/latest",
            params={"subscription_id": subscription_id},
        )
        hints = self._subscription_cache.get(subscription_id, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            subscription_id,
            kind="bar",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
            scale_hint=_coerce_scale_value(hints.get("price_scale")),
            source_hint=_coerce_source(hints.get("price_scale_source")),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(subscription_id, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
            scale_value = _coerce_scale_value(normalized.get("price_scale"))
            if scale_value is not None:
                cache["price_scale"] = scale_value
            source_value = _coerce_source(normalized.get("price_scale_source"))
            if source_value:
                cache["price_scale_source"] = source_value
        return MarketLatestBarResponse.model_validate(normalized)

    async def fetch_latest_dom(self, subscription_id: str) -> MarketLatestDOMResponse:
        payload = await self._request(
            "GET",
            "/market/dom/latest",
            params={"subscription_id": subscription_id},
        )
        hints = self._subscription_cache.get(subscription_id, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            subscription_id,
            kind="dom",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
            scale_hint=_coerce_scale_value(hints.get("price_scale")),
            source_hint=_coerce_source(hints.get("price_scale_source")),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(subscription_id, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
            scale_value = _coerce_scale_value(normalized.get("price_scale"))
            if scale_value is not None:
                cache["price_scale"] = scale_value
            source_value = _coerce_source(normalized.get("price_scale_source"))
            if source_value:
                cache["price_scale_source"] = source_value
        return MarketLatestDOMResponse.model_validate(normalized)

    async def fetch_latest_ticker(
        self, subscription_id: str
    ) -> MarketLatestTickerResponse:
        payload = await self._request(
            "GET",
            "/market/ticker/latest",
            params={"subscription_id": subscription_id},
        )
        hints = self._subscription_cache.get(subscription_id, {})
        normalized = self._normalize_snapshot_payload(
            payload,
            subscription_id,
            kind="ticker",
            symbol_hint=hints.get("symbol"),
            sec_type_hint=hints.get("sec_type"),
            scale_hint=_coerce_scale_value(hints.get("price_scale")),
            source_hint=_coerce_source(hints.get("price_scale_source")),
        )
        if isinstance(normalized, Mapping):
            cache = self._subscription_cache.setdefault(subscription_id, {})
            symbol = normalized.get("symbol")
            if isinstance(symbol, str):
                cache["symbol"] = symbol
            sec_type = normalized.get("sec_type")
            if isinstance(sec_type, str):
                cache["sec_type"] = sec_type
            scale_value = _coerce_scale_value(normalized.get("price_scale"))
            if scale_value is not None:
                cache["price_scale"] = scale_value
            source_value = _coerce_source(normalized.get("price_scale_source"))
            if source_value:
                cache["price_scale_source"] = source_value
        return MarketLatestTickerResponse.model_validate(normalized)

    async def fetch_latest_price(
        self, subscription_id: str
    ) -> MarketDataPriceResponse:
        ticker = await self.fetch_latest_ticker(subscription_id)
        return MarketDataPriceResponse.from_ticker(ticker)

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    def _normalize_snapshot_payload(
        self,
        payload: Any,
        subscription_id: str,
        *,
        kind: str,
        symbol_hint: str | None = None,
        sec_type_hint: str | None = None,
        scale_hint: float | None = None,
        source_hint: str | None = None,
    ) -> Any:
        if not isinstance(payload, Mapping):
            return payload

        data = dict(payload)
        if kind != "historical":
            data.setdefault("subscription_id", subscription_id)

        symbol = data.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            symbol = symbol_hint or self._infer_symbol_from_subscription(subscription_id)
            if symbol:
                data["symbol"] = symbol
        else:
            symbol = symbol.strip()

        sec_type = data.get("sec_type")
        if not isinstance(sec_type, str) or not sec_type.strip():
            if sec_type_hint:
                data["sec_type"] = sec_type_hint
            sec_type = sec_type_hint
        else:
            sec_type = sec_type.strip()

        metadata_obj = data.get("metadata")
        if isinstance(metadata_obj, Mapping):
            metadata: dict[str, Any] = dict(metadata_obj)
        else:
            metadata = {}
        data["metadata"] = metadata

        context = self._normalizer.resolve(symbol, sec_type, metadata)

        payload_scale = _coerce_scale_value(data.get("price_scale"))
        metadata_scale = _coerce_scale_value(metadata.get("price_scale"))
        has_explicit_scale = payload_scale is not None or metadata_scale is not None

        if payload_scale is not None:
            scale = payload_scale
        elif metadata_scale is not None:
            scale = metadata_scale
        elif scale_hint is not None:
            scale = scale_hint
        else:
            scale = context.scale or 1.0
        metadata["price_scale"] = scale

        source = _coerce_source(data.get("price_scale_source"))
        metadata_source = _coerce_source(metadata.get("price_scale_source"))
        if metadata_source:
            source = metadata_source if source is None else source
        if source is None:
            if source_hint:
                source = source_hint
            else:
                derived = context.source or "default"
                source = "fallback.default" if derived == "default" else derived
        metadata["price_scale_source"] = source

        data["price_scale"] = scale
        data["price_scale_source"] = source

        legacy_payload = not has_explicit_scale

        if legacy_payload:
            if kind == "ticker":
                for field in _TICKER_PRICE_FIELDS:
                    if field in data:
                        data[field] = _scale_numeric(data.get(field), scale)
            elif kind == "bar":
                for field in _BAR_PRICE_FIELDS:
                    if field in data:
                        data[field] = _scale_numeric(data.get(field), scale)
            elif kind == "dom":
                data["bids"] = _scale_order_book_levels(data.get("bids"), scale)
                data["asks"] = _scale_order_book_levels(data.get("asks"), scale)

        return data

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
        client = await self._ensure_client()
        try:
            response = await client.request(method, path, params=params, json=json)
        except httpx.RequestError as exc:
            raise MarketDataServiceUnavailable(
                "Market data service request failed"
            ) from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise MarketDataServiceResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            raise MarketDataServiceResponseError(
                response.status_code,
                "Market data service returned invalid JSON",
            ) from exc

        if expect_mapping and not isinstance(data, Mapping):
            raise MarketDataServiceResponseError(
                response.status_code,
                "Market data service returned an unexpected payload",
            )

        return data

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
            if isinstance(detail, Mapping):
                message = detail.get("message")
                if isinstance(message, str):
                    return message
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
        request_mapping = dict(request) if isinstance(request, Mapping) else {}
        subscription_id = data.get("subscription_id")
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            subscription_id = request_mapping.get("subscription_id")
        symbol_hint = request_mapping.get("symbol")
        sec_type_hint = request_mapping.get("sec_type")
        scale_hint = None
        source_hint = None
        if subscription_id:
            cache_hints = self._subscription_cache.get(subscription_id)
            if isinstance(cache_hints, Mapping):
                scale_hint = _coerce_scale_value(cache_hints.get("price_scale"))
                source_hint = _coerce_source(cache_hints.get("price_scale_source"))

        latest_ticker = data.get("latest_ticker")
        if isinstance(latest_ticker, Mapping) and subscription_id:
            normalized_ticker = self._normalize_snapshot_payload(
                latest_ticker,
                subscription_id,
                kind="ticker",
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
                scale_hint=scale_hint,
                source_hint=source_hint,
            )
            data["latest_ticker"] = normalized_ticker
            if isinstance(normalized_ticker, Mapping):
                resolved_scale = _coerce_scale_value(normalized_ticker.get("price_scale"))
                if resolved_scale is not None:
                    scale_hint = resolved_scale
                resolved_source = _coerce_source(
                    normalized_ticker.get("price_scale_source")
                )
                if resolved_source:
                    source_hint = resolved_source

        latest_dom = data.get("latest_dom")
        if isinstance(latest_dom, Mapping) and subscription_id:
            data["latest_dom"] = self._normalize_snapshot_payload(
                latest_dom,
                subscription_id,
                kind="dom",
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
                scale_hint=scale_hint,
                source_hint=source_hint,
            )

        latest_bar = data.get("latest_bar")
        if isinstance(latest_bar, Mapping) and subscription_id:
            normalized_bar = self._normalize_snapshot_payload(
                latest_bar,
                subscription_id,
                kind="bar",
                symbol_hint=symbol_hint,
                sec_type_hint=sec_type_hint,
                scale_hint=scale_hint,
                source_hint=source_hint,
            )
            data["latest_bar"] = normalized_bar
            if isinstance(normalized_bar, Mapping):
                resolved_scale = _coerce_scale_value(normalized_bar.get("price_scale"))
                if resolved_scale is not None:
                    scale_hint = resolved_scale
                resolved_source = _coerce_source(
                    normalized_bar.get("price_scale_source")
                )
                if resolved_source:
                    source_hint = resolved_source

        historical = data.get("historical_bars")
        if isinstance(historical, Sequence) and subscription_id:
            scaled_bars: list[Any] = []
            for item in historical:
                if isinstance(item, Mapping):
                    scaled = self._normalize_snapshot_payload(
                        item,
                        subscription_id,
                        kind="bar",
                        symbol_hint=symbol_hint,
                        sec_type_hint=sec_type_hint,
                        scale_hint=scale_hint,
                        source_hint=source_hint,
                    )
                    if isinstance(scaled, Mapping):
                        scaled = dict(scaled)
                        scaled.pop("subscription_id", None)
                    scaled_bars.append(scaled)
                else:
                    scaled_bars.append(item)
            data["historical_bars"] = scaled_bars

        return data
