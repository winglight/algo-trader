"""Market data catalog and backfill routes."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timezone
from pathlib import Path
import re
from typing import Any, Awaitable

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from fastapi.responses import Response

from src.server.market_data import (
    MarketDataCatalog,
)
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/data/market", tags=["market-data"])


_ENTITLEMENT_SAFE_ROOTS = ("MNQ", "MES", "M2K", "MYM", "ES", "NQ")
_INDEX_FUTURE_ROOTS = ("ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K")

# 指数期货根符号集合（包含微型与常规合约），用于有效期起始日期对齐
MARKET_CACHE_COVERAGE_TOPIC = "market_data.cache_coverage"
MARKET_CACHE_SCAN_TOPIC = "market_data.cache_scan"

try:  # pragma: no cover - optional dependency
    import pyarrow.parquet as _pyarrow_parquet
except Exception:  # pragma: no cover
    _pyarrow_parquet = None  # type: ignore[assignment]

_DAILY_COUNT_CACHE: dict[str, tuple[int, int, dict[str, int]]] = {}


class CatalogScanRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    data_type: str = Field(..., min_length=1, description="Market data type")
    refresh: bool = Field(
        False,
        description="Force a catalog refresh for the requested symbol and data type",
    )


class QuickCatalogScanRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    data_type: str = Field(..., min_length=1, description="Market data type")
    refresh: bool = Field(
        False,
        description="Force a catalog refresh for the requested symbol and data type",
    )
    page: int = Field(1, ge=1, description="Page number")
    page_size: int = Field(50, ge=1, le=1000, description="Items per page")


class CacheDeleteRequest(BaseModel):
    symbols: list[str] = Field(
        ...,
        min_length=1,
        description="Symbols whose cached market data directories should be deleted",
    )


class CacheCompletenessRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="Symbol identifier")
    timeframe: str = Field(..., min_length=1, description="Bar timeframe, e.g. 5m")
    year: int = Field(..., ge=1970, le=2200, description="Visible calendar year")


class CacheScanRequest(BaseModel):
    refresh: bool = Field(
        False,
        description="Force a catalog refresh before starting the pushed cache scan",
    )
    symbol: str | None = Field(
        None,
        description="Optional symbol for lazy timeframe or day scanning",
    )
    timeframe: str | None = Field(
        None,
        description="Optional timeframe for lazy day scanning",
    )
    year: int | None = Field(
        None,
        ge=1970,
        le=2200,
        description="Optional visible calendar year to scan first",
    )


def _normalise_bar_timeframe(data_type: str) -> str | None:
    cleaned = data_type.strip()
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


def _bar_data_type_from_timeframe(timeframe: str) -> str | None:
    normalized = _normalise_bar_timeframe(timeframe)
    if not normalized:
        return None
    return f"bar_{normalized}"


def _coerce_date_key(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    as_py = getattr(value, "as_py", None)
    if callable(as_py):
        try:
            return _coerce_date_key(as_py())
        except Exception:
            return None
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC).date().isoformat()
    return None


def _is_weekday_key(value: str) -> bool:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed.weekday() < 5


def _read_daily_counts(path: Path) -> dict[str, int]:
    if _pyarrow_parquet is None:
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    cache_key = str(path)
    cached = _DAILY_COUNT_CACHE.get(cache_key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return dict(cached[2])
    try:
        table = _pyarrow_parquet.read_table(path, columns=["timestamp"])
    except Exception:
        return {}
    counts: dict[str, int] = {}
    try:
        values = table.column("timestamp").to_pylist()
    except Exception:
        return {}
    for value in values:
        try:
            date_key = _coerce_date_key(value)
        except Exception:
            date_key = None
        if date_key and _is_weekday_key(date_key):
            counts[date_key] = counts.get(date_key, 0) + 1
    _DAILY_COUNT_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, dict(counts))
    return counts


def _entry_daily_counts(entry: Any) -> dict[str, int]:
    path = getattr(entry, "path", None)
    if not isinstance(path, Path):
        path = Path(str(path))
    return _read_daily_counts(path)


def _status_from_daily_counts(daily_counts: dict[str, int], *, year: int | None = None) -> list[dict[str, str]]:
    filtered = {
        day: count
        for day, count in daily_counts.items()
        if count > 0 and (year is None or day.startswith(f"{year:04d}-"))
    }
    if not filtered:
        return []
    positive_counts = sorted(filtered.values())
    median = positive_counts[len(positive_counts) // 2]
    complete_threshold = max(1, int(median * 0.8))
    return [
        {
            "date": day,
            "status": "complete" if count >= complete_threshold else "partial",
        }
        for day, count in sorted(filtered.items())
    ]


def _summarise_cache_entries(entries: list[Any]) -> dict[str, Any]:
    symbol_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        timeframe = _normalise_bar_timeframe(str(entry.data_type))
        if not timeframe:
            continue
        symbol = str(entry.symbol).strip()
        if not symbol:
            continue
        # IndexedFile.start/end may be inferred from a monthly filename, not from
        # the rows in that file. Calendar coverage must therefore use timestamps
        # read from the parquet rows, never an inferred month-wide range.
        daily_counts = _entry_daily_counts(entry)
        if not daily_counts:
            continue
        symbol_payload = symbol_map.setdefault(
            symbol,
            {
                "symbol": symbol,
                "timeframes": {},
                "file_count": 0,
                "total_size": 0,
            },
        )
        symbol_payload["file_count"] += 1
        symbol_payload["total_size"] += int(entry.size_bytes or 0)
        timeframe_payload = symbol_payload["timeframes"].setdefault(
            timeframe,
            {
                "timeframe": timeframe,
                "years": {},
                "file_count": 0,
                "total_size": 0,
            },
        )
        timeframe_payload["file_count"] += 1
        timeframe_payload["total_size"] += int(entry.size_bytes or 0)

        for day_key, count in sorted(daily_counts.items()):
            if count <= 0:
                continue
            year_key = day_key[:4]
            year = int(year_key)
            year_payload = timeframe_payload["years"].setdefault(
                year_key,
                {"year": year, "days": {}},
            )
            year_payload["days"][day_key] = "complete"

    symbols: list[dict[str, Any]] = []
    for symbol_payload in symbol_map.values():
        timeframes: list[dict[str, Any]] = []
        for timeframe_payload in symbol_payload["timeframes"].values():
            years = [
                {
                    "year": year_payload["year"],
                    "days": [
                        {"date": date_value, "status": status_value}
                        for date_value, status_value in sorted(
                            year_payload["days"].items()
                        )
                    ],
                }
                for year_payload in timeframe_payload["years"].values()
                if year_payload["days"]
            ]
            years.sort(key=lambda item: item["year"], reverse=True)
            if not years:
                continue
            timeframes.append(
                {
                    "timeframe": timeframe_payload["timeframe"],
                    "years": years,
                    "file_count": timeframe_payload["file_count"],
                    "total_size": timeframe_payload["total_size"],
                }
            )
        timeframes.sort(
            key=lambda item: (item["timeframe"] != "5m", item["timeframe"])
        )
        if timeframes:
            symbols.append(
                {
                    "symbol": symbol_payload["symbol"],
                    "timeframes": timeframes,
                    "file_count": symbol_payload["file_count"],
                    "total_size": symbol_payload["total_size"],
                }
            )
    symbols.sort(key=lambda item: item["symbol"])
    return {"symbols": symbols}


_TIMEFRAME_ORDER = {
    "1s": 10,
    "5s": 20,
    "10s": 30,
    "15s": 40,
    "30s": 50,
    "1m": 100,
    "2m": 110,
    "3m": 120,
    "5m": 130,
    "10m": 140,
    "15m": 150,
    "30m": 160,
    "1h": 200,
    "2h": 210,
    "4h": 220,
    "1d": 300,
    "1w": 400,
    "1M": 500,
    "1y": 600,
}


def _timeframe_sort_key(timeframe: str) -> tuple[int, str]:
    return (_TIMEFRAME_ORDER.get(timeframe, 10_000), timeframe)


def _empty_cache_scan_symbol(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframes": [],
        "file_count": 0,
        "total_size": 0,
    }


def _cache_scan_timeframe_payload(
    *,
    symbol: str,
    timeframe: str,
    file_count: int = 0,
    total_size: int = 0,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "years": [],
        "file_count": file_count,
        "total_size": total_size,
    }


def _cache_scan_days_payload(
    *,
    symbol: str,
    timeframe: str,
    year: int,
    days: list[dict[str, str]],
    file_count: int,
    total_size: int,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "year": year,
        "days": days,
        "file_count": file_count,
        "total_size": total_size,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _list_cached_bar_symbols(catalog: MarketDataCatalog) -> list[str]:
    symbols: set[str] = set()
    base_path = catalog.base_path
    if not base_path.exists():
        return []
    for data_type_dir in base_path.iterdir():
        if not data_type_dir.is_dir():
            continue
        if not _normalise_bar_timeframe(data_type_dir.name):
            continue
        for symbol_dir in data_type_dir.iterdir():
            if symbol_dir.is_dir() and symbol_dir.name.strip():
                name = symbol_dir.name.strip()
                if name.startswith("symbol="):
                    name = name.split("=", 1)[1]
                if name:
                    symbols.add(name)
    return sorted(symbols)


async def _broadcast_cache_scan(
    request: Request,
    phase: str,
    payload: dict[str, Any] | None = None,
) -> None:
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is None:
        return
    await hub.broadcast(
        MARKET_CACHE_SCAN_TOPIC,
        {
            "phase": phase,
            **(payload or {}),
        },
    )


async def _run_cache_scan_job(
    request: Request,
    *,
    refresh: bool,
    symbol: str | None = None,
    timeframe: str | None = None,
    year: int | None = None,
) -> None:
    catalog = _get_catalog(request)
    normalized_symbol = symbol.strip() if isinstance(symbol, str) else None
    normalized_symbol = normalized_symbol or None
    normalized_timeframe = (
        _normalise_bar_timeframe(timeframe)
        if isinstance(timeframe, str) and timeframe.strip()
        else None
    )
    try:
        await _broadcast_cache_scan(
            request,
            "started",
            {
                "symbol": normalized_symbol,
                "timeframe": normalized_timeframe,
                "year": year,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )

        if normalized_symbol is None:
            symbols = await asyncio.to_thread(_list_cached_bar_symbols, catalog)
            for item in symbols:
                await _broadcast_cache_scan(
                    request,
                    "symbol",
                    _empty_cache_scan_symbol(item),
                )
            await _broadcast_cache_scan(
                request,
                "complete",
                {
                    "scope": "symbols",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            return

        if normalized_timeframe is None:
            await catalog.refresh_catalog_for(
                symbol=normalized_symbol,
                read_counts=False,
            )
            entries = await catalog.list_entries(symbol=normalized_symbol, refresh=False)
            by_timeframe: dict[str, dict[str, int]] = {}
            for entry in entries:
                entry_timeframe = _normalise_bar_timeframe(str(getattr(entry, "data_type", "")))
                if not entry_timeframe:
                    continue
                totals = by_timeframe.setdefault(
                    entry_timeframe,
                    {"file_count": 0, "total_size": 0},
                )
                totals["file_count"] += 1
                totals["total_size"] += int(getattr(entry, "size_bytes", 0) or 0)
            for entry_timeframe in sorted(by_timeframe, key=_timeframe_sort_key):
                totals = by_timeframe[entry_timeframe]
                await _broadcast_cache_scan(
                    request,
                    "timeframe",
                    _cache_scan_timeframe_payload(
                        symbol=normalized_symbol,
                        timeframe=entry_timeframe,
                        file_count=totals["file_count"],
                        total_size=totals["total_size"],
                    ),
                )
            refreshed_at = catalog.last_refreshed
            await _broadcast_cache_scan(
                request,
                "complete",
                {
                    "scope": "timeframes",
                    "symbol": normalized_symbol,
                    "last_refreshed": refreshed_at.isoformat() if refreshed_at else None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            return

        data_type = _bar_data_type_from_timeframe(normalized_timeframe)
        if not data_type:
            raise ValueError("timeframe must be a valid bar timeframe")
        await catalog.refresh_catalog_for(
            symbol=normalized_symbol,
            data_type=data_type,
            read_counts=False,
        )
        entries = await catalog.list_entries(
            data_type=data_type,
            symbol=normalized_symbol,
            refresh=False,
        )
        totals = {"file_count": 0, "total_size": 0}
        for entry in sorted(entries, key=lambda item: str(getattr(item, "path", ""))):
            totals["file_count"] += 1
            totals["total_size"] += int(getattr(entry, "size_bytes", 0) or 0)
        counted_by_year: dict[int, dict[str, int]] = {}
        for entry in sorted(
            entries,
            key=lambda item: (
                0
                if year is not None
                and isinstance(getattr(item, "start", None), datetime)
                and getattr(item, "start").astimezone(UTC).year == year
                else 1,
                str(getattr(item, "path", "")),
            ),
        ):
            daily_counts = await asyncio.to_thread(_entry_daily_counts, entry)
            touched_years: set[int] = set()
            for day_key, count in daily_counts.items():
                try:
                    item_year = int(day_key[:4])
                except ValueError:
                    continue
                year_counts = counted_by_year.setdefault(item_year, {})
                year_counts[day_key] = year_counts.get(day_key, 0) + count
                touched_years.add(item_year)
            for item_year in sorted(touched_years, key=lambda value: (value != year, -value)):
                await _broadcast_cache_scan(
                    request,
                    "days",
                    _cache_scan_days_payload(
                        symbol=normalized_symbol,
                        timeframe=normalized_timeframe,
                        year=item_year,
                        days=_status_from_daily_counts(
                            counted_by_year.get(item_year, {}),
                            year=item_year,
                        ),
                        file_count=totals["file_count"],
                        total_size=totals["total_size"],
                    ),
                )

        refreshed_at = catalog.last_refreshed
        await _broadcast_cache_scan(
            request,
            "complete",
            {
                "scope": "days",
                "symbol": normalized_symbol,
                "timeframe": normalized_timeframe,
                "year": year,
                "last_refreshed": refreshed_at.isoformat() if refreshed_at else None,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return
    except Exception as exc:
        await _broadcast_cache_scan(
            request,
            "error",
            {"message": str(exc) or "cache scan failed"},
        )
        raise


def _build_completeness_payload(
    entries: list[Any],
    *,
    symbol: str,
    timeframe: str,
    year: int,
) -> dict[str, Any]:
    data_type = _bar_data_type_from_timeframe(timeframe)
    if not data_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="timeframe must be a valid bar timeframe",
        )
    merged_counts: dict[str, int] = {}
    normalized_symbol = symbol.strip()
    for entry in entries:
        if str(getattr(entry, "symbol", "")).strip() != normalized_symbol:
            continue
        if str(getattr(entry, "data_type", "")).strip() != data_type:
            continue
        for day, count in _entry_daily_counts(entry).items():
            if not day.startswith(f"{year:04d}-"):
                continue
            merged_counts[day] = merged_counts.get(day, 0) + count
    return {
        "symbol": normalized_symbol,
        "timeframe": _normalise_bar_timeframe(timeframe) or timeframe,
        "year": year,
        "days": _status_from_daily_counts(merged_counts, year=year),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


async def _run_cache_completeness_job(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    year: int,
) -> None:
    catalog = _get_catalog(request)
    entries = await catalog.list_entries(refresh=False)
    payload = await asyncio.to_thread(
        _build_completeness_payload,
        entries,
        symbol=symbol,
        timeframe=timeframe,
        year=year,
    )
    hub = getattr(request.app.state, "websocket_hub", None)
    if hub is not None:
        await hub.broadcast(MARKET_CACHE_COVERAGE_TOPIC, payload)


def _get_catalog(request: Request) -> MarketDataCatalog:
    catalog = getattr(request.app.state, "market_data_catalog", None)
    if catalog is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data catalog not configured",
        )
    return catalog


def _normalise_symbol(value: str | None) -> str | None:
    if not value:
        return None
    stripped = value.strip()
    return stripped or None


def _symbol_root(value: str) -> str:
    return re.sub(r"\d+.*", "", value.upper())


def _resolve_preferred_symbol_from_symbols(
    symbols: list[str], configured: str | None
) -> str | None:
    preferred = _normalise_symbol(configured)
    if preferred:
        return preferred

    if not symbols:
        return None

    for root in _ENTITLEMENT_SAFE_ROOTS:
        for symbol in symbols:
            if _symbol_root(symbol) == root:
                return symbol

    return symbols[0]


@router.get("/catalog", summary="List market data directory hierarchy")
async def list_catalog_hierarchy(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    snapshot = await catalog.list_directory()
    symbols = snapshot.get("symbols", [])
    preferred_symbol = _resolve_preferred_symbol_from_symbols(
        symbols, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {**snapshot, "preferred_symbol": preferred_symbol}


@router.post("/catalog/scan", summary="Quick scan for market data ranges")
async def scan_catalog_range(
    request: Request,
    payload: CatalogScanRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )
    if symbol.lower().startswith("symbol="):
        symbol = symbol.split("=", 1)[1]
    data_type = payload.data_type.strip()
    if not data_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="data_type must be provided",
        )

    is_dom = data_type.casefold() in {"dom", "dom_metrics"} or "dom" in data_type.casefold()
    await catalog.refresh_catalog_for(
        symbol,
        data_type,
        read_counts=not is_dom,
    )
    entries = await catalog.list_entries(
        data_type=data_type,
        symbol=symbol,
        refresh=False,
    )
    return {
        "items": [entry.to_dict() for entry in entries],
        "total": len(entries),
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
    }


@router.post("/catalog/quick-scan", summary="Fast scan for market data entries")
async def quick_scan_catalog_entries(
    request: Request,
    payload: QuickCatalogScanRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    symbol = payload.symbol.strip()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol must be provided",
        )
    if symbol.lower().startswith("symbol="):
        symbol = symbol.split("=", 1)[1]
    data_type = payload.data_type.strip()
    if not data_type:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="data_type must be provided",
        )

    if payload.refresh:
        await catalog.refresh_catalog_for(
            symbol,
            data_type,
            read_counts=False,
        )
    entries = await catalog.list_entries(
        data_type=data_type,
        symbol=symbol,
        refresh=False,
    )

    total = len(entries)

    # Calculate overall date range
    min_date = None
    max_date = None
    for entry in entries:
        if entry.start:
            if min_date is None or entry.start < min_date:
                min_date = entry.start
        if entry.end:
            if max_date is None or entry.end > max_date:
                max_date = entry.end

    # Pagination
    start_idx = (payload.page - 1) * payload.page_size
    end_idx = start_idx + payload.page_size
    paged_entries = entries[start_idx:end_idx]

    return {
        "entries": [
            {
                "symbol": entry.symbol,
                "data_type": entry.data_type,
                "start": entry.start.isoformat() if entry.start else None,
                "end": entry.end.isoformat() if entry.end else None,
                "path": str(entry.path),
                "size_bytes": entry.size_bytes,
                "updated_at": entry.updated_at.isoformat(),
            }
            for entry in paged_entries
        ],
        "total": total,
        "min_date": min_date.isoformat() if min_date else None,
        "max_date": max_date.isoformat() if max_date else None,
        "page": payload.page,
        "page_size": payload.page_size,
        "last_refreshed": catalog.last_refreshed.isoformat()
        if catalog.last_refreshed
        else None,
    }


@router.post("/catalog/refresh", summary="Refresh the market data directory")
async def refresh_catalog(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    snapshot = await catalog.list_directory(refresh=True)
    symbols = snapshot.get("symbols", [])
    preferred_symbol = _resolve_preferred_symbol_from_symbols(
        symbols, getattr(request.app.state, "market_data_preferred_symbol", None)
    )
    return {**snapshot, "preferred_symbol": preferred_symbol}


@router.get("/cache/summary", summary="Summarize cached bar data by symbol and day")
async def get_cache_summary(
    request: Request,
    refresh: bool = Query(False, description="Force a catalog refresh before summarizing"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    entries = await catalog.list_entries(refresh=refresh)
    payload = _summarise_cache_entries(entries)
    refreshed_at = catalog.last_refreshed
    return {
        **payload,
        "last_refreshed": refreshed_at.isoformat() if refreshed_at else None,
    }


@router.post(
    "/cache/scan",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start an asynchronous pushed scan of cached bar data",
)
async def request_cache_scan(
    request: Request,
    payload: CacheScanRequest | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    _schedule_background_task(
        request,
        _run_cache_scan_job(
            request,
            refresh=bool(payload.refresh) if payload else False,
            symbol=payload.symbol if payload else None,
            timeframe=payload.timeframe if payload else None,
            year=payload.year if payload else None,
        ),
    )
    return {
        "accepted": True,
        "topic": MARKET_CACHE_SCAN_TOPIC,
    }


@router.post(
    "/cache/completeness",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Asynchronously evaluate visible cache day completeness",
)
async def request_cache_completeness(
    request: Request,
    payload: CacheCompletenessRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    symbol = payload.symbol.strip()
    timeframe = (_normalise_bar_timeframe(payload.timeframe) or "").strip()
    if not symbol or not timeframe:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="symbol and valid timeframe must be provided",
        )
    _schedule_background_task(
        request,
        _run_cache_completeness_job(
            request,
            symbol=symbol,
            timeframe=timeframe,
            year=payload.year,
        ),
    )
    return {
        "accepted": True,
        "topic": MARKET_CACHE_COVERAGE_TOPIC,
        "symbol": symbol,
        "timeframe": timeframe,
        "year": payload.year,
    }


@router.post("/cache/delete", summary="Delete cached market data for selected symbols")
async def delete_cache_symbols(
    request: Request,
    payload: CacheDeleteRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    catalog = _get_catalog(request)
    result = await catalog.delete_symbols(payload.symbols)
    refreshed_at = catalog.last_refreshed
    return {
        "deleted": True,
        **result,
        "last_refreshed": refreshed_at.isoformat() if refreshed_at else None,
    }


def _schedule_background_task(request: Request, coro: Awaitable[Any]) -> asyncio.Task[Any]:
    background_tasks = getattr(request.app.state, "background_tasks", None)
    if background_tasks is None:
        background_tasks = []
        request.app.state.background_tasks = background_tasks

    task = asyncio.create_task(coro)
    background_tasks.append(task)

    def _cleanup(completed: asyncio.Task[Any]) -> None:
        try:
            background_tasks.remove(completed)
        except ValueError:  # pragma: no cover - defensive cleanup
            pass

    task.add_done_callback(_cleanup)
    return task



@router.get("/local-bars", summary="Read actual local bar timestamp bounds")
async def local_bars(
    request: Request,
    limit: int = Query(100, ge=1, le=100),
    cursor: str | None = Query(None, max_length=16),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    from ati_shared_sdk.common.market_data.local_files import local_bar_coverage
    if cursor is not None and (not cursor.isascii() or not cursor.isdecimal()):
        raise HTTPException(status_code=400, detail="Invalid local bars cursor")
    offset = int(cursor or "0")
    catalog = _get_catalog(request)
    try:
        items = await asyncio.to_thread(local_bar_coverage, catalog.base_path)
    except (OSError, ValueError, ImportError):
        raise HTTPException(status_code=503, detail="Local bar coverage is unavailable") from None
    return {"items": items[offset:offset + limit],
            "next_cursor": str(offset + limit) if offset + limit < len(items) else None,
            "scanned_at": datetime.now(UTC).isoformat()}


@router.get("/local-bars/downloads/{filename}", summary="Download a fixed local data helper; never execute it")
async def local_bar_download(
    filename: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    from ati_shared_sdk.common.market_data.local_download_help import download_asset
    try:
        content, content_type = download_asset(filename)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown local data helper") from None
    return Response(content, media_type=content_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
