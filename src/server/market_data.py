"""Market data catalog indexing and backfill management utilities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

if find_spec("queue_manager") is not None:
    from queue_manager.queue import TaskQueue
else:  # pragma: no cover - fallback when executed as part of the src package
    from src.queue_manager.queue import TaskQueue

_SENTINEL = object()

__all__ = [
    "BackfillJob",
    "BackfillJobNotFound",
    "BackfillManager",
    "CatalogEntry",
    "MarketDataCatalog",
    "MarketDataAvailability",
    "MarketDataKlineResponse",
    "MarketDataRangeResponse",
    "MarketDataServiceClient",
    "MarketDataServiceError",
    "MarketDataServiceResponseError",
    "MarketDataServiceUnavailable",
]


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

    def __init__(self, base_path: str | Path = Path("data/market_data")) -> None:
        self._base_path = Path(base_path)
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
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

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

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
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

        if not isinstance(data, Mapping):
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
        return response.text or None

