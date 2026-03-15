"""HTTP client for the market data service used by the news service."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable, Mapping

import httpx

from src.common.market_hours import is_market_open

LOGGER = logging.getLogger(__name__)


class MarketDataClientError(RuntimeError):
    """Base exception raised when market data requests fail."""


class MarketDataClientUnavailable(MarketDataClientError):
    """Raised when the market data service cannot be reached."""


class MarketDataClient:
    """Minimal market data client that fetches latest prices by symbol."""

    def __init__(
        self,
        base_url: str | None,
        *,
        timeout_seconds: float = 5.0,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url)
        self._timeout = float(timeout_seconds)
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str:
        if not base_url:
            return ""
        text = str(base_url).strip().rstrip("/")
        if not text:
            return ""
        return f"{text}/"

    async def _resolve_base_url(self) -> str:
        resolver = self._base_url_resolver
        if resolver is None:
            return self._base_url
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return self._base_url
            try:
                resolved = await resolver()
            except Exception:
                LOGGER.exception("Market data base URL resolver failed")
                return self._base_url
            normalized = self._normalize_base_url(resolved)
            if normalized:
                self._base_url = normalized
            return self._base_url

    async def fetch_latest_ticker(self, symbol: str) -> Mapping[str, Any]:
        base_url = await self._resolve_base_url()
        if not base_url:
            raise MarketDataClientUnavailable("Market data service URL is not configured")
        async with httpx.AsyncClient(base_url=base_url, timeout=self._timeout) as client:
            response = await client.get(
                "/market/ticker/latest",
                params={"symbol": symbol},
            )
        if response.status_code == 404:
            return {}
        if response.status_code >= 400:
            raise MarketDataClientError(
                f"Market data service error: {response.status_code} {response.text}"
            )
        payload = response.json()
        if isinstance(payload, Mapping):
            return payload
        return {}

    async def fetch_latest_price(self, symbol: str) -> dict[str, Any]:
        ticker = await self.fetch_latest_ticker(symbol)
        if not ticker:
            return {}
        price, source = _derive_price_from_ticker(ticker)
        timestamp = _coerce_datetime(ticker.get("timestamp"))
        return {
            "symbol": ticker.get("symbol") or symbol,
            "price": price,
            "price_source": source,
            "timestamp": timestamp.isoformat() if timestamp else None,
            "last": _coerce_float(ticker.get("last")),
            "bid": _coerce_float(ticker.get("bid")),
            "ask": _coerce_float(ticker.get("ask")),
            "raw": dict(ticker),
        }

    async def fetch_recent_bars(
        self,
        symbol: str,
        *,
        timeframe: str = "5m",
        duration_hours: int = 4,
    ) -> dict[str, Any]:
        base_url = await self._resolve_base_url()
        if not base_url:
            raise MarketDataClientUnavailable("Market data service URL is not configured")
        timeframe_seconds = _timeframe_to_seconds(timeframe)
        window_hours = max(1, int(duration_hours))
        bars_needed = max(1, int((window_hours * 3600) / timeframe_seconds))
        end_at = _resolve_recent_open_end(
            datetime.now(UTC),
            symbol=symbol,
            step_seconds=max(60, timeframe_seconds),
        )
        if end_at is None:
            return {}
        start_at = end_at - timedelta(hours=window_hours)
        params = {
            "symbol": symbol,
            "timeframe": timeframe,
            "start": _to_utc_z(start_at),
            "end": _to_utc_z(end_at),
        }
        async with httpx.AsyncClient(base_url=base_url, timeout=self._timeout) as client:
            response = await client.get("/market/historical", params=params)
        if response.status_code == 404:
            return {}
        if response.status_code >= 400:
            raise MarketDataClientError(
                f"Market data service error: {response.status_code} {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, Mapping):
            return {}
        raw_items = payload.get("items")
        items: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, Mapping):
                    continue
                items.append(
                    {
                        "timestamp": entry.get("timestamp"),
                        "open": _coerce_float(entry.get("open")),
                        "high": _coerce_float(entry.get("high")),
                        "low": _coerce_float(entry.get("low")),
                        "close": _coerce_float(entry.get("close")),
                        "volume": _coerce_float(entry.get("volume")),
                    }
                )
        if not items:
            return {}
        selected_items = items[-bars_needed:]
        return {
            "symbol": payload.get("symbol") or symbol,
            "timeframe": payload.get("timeframe") or timeframe,
            "start": selected_items[0].get("timestamp") if selected_items else payload.get("start"),
            "end": selected_items[-1].get("timestamp") if selected_items else payload.get("end"),
            "bars": selected_items,
        }


def _derive_price_from_ticker(
    ticker: Mapping[str, Any],
) -> tuple[float | None, str | None]:
    candidates: list[tuple[float | None, str]] = [
        (_coerce_float(ticker.get("last")), "last"),
        (_coerce_float(ticker.get("mid_price")), "mid"),
        (_coerce_float(ticker.get("close")), "close"),
    ]
    for value, source in candidates:
        if value is not None:
            return value, source
    bid = _coerce_float(ticker.get("bid"))
    ask = _coerce_float(ticker.get("ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0, "average"
    if bid is not None:
        return bid, "bid"
    if ask is not None:
        return ask, "ask"
    return None, None


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _to_utc_z(value: datetime) -> str:
    utc_value = value.astimezone(UTC)
    return utc_value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_recent_open_end(
    now_utc: datetime,
    *,
    symbol: str,
    step_seconds: int,
    max_lookback_hours: int = 240,
) -> datetime | None:
    if step_seconds <= 0:
        step_seconds = 300
    if is_market_open(now_utc, symbol=symbol):
        return now_utc
    step = timedelta(seconds=step_seconds)
    max_checks = max(1, int((max_lookback_hours * 3600) / step_seconds))
    cursor = now_utc
    for _ in range(max_checks):
        cursor -= step
        if is_market_open(cursor, symbol=symbol):
            return cursor
    return None


def _timeframe_to_seconds(timeframe: str) -> int:
    token = str(timeframe or "").strip().lower()
    if token.endswith("m"):
        try:
            minutes = int(token[:-1] or "0")
        except ValueError:
            minutes = 0
        if minutes > 0:
            return minutes * 60
    if token.endswith("h"):
        try:
            hours = int(token[:-1] or "0")
        except ValueError:
            hours = 0
        if hours > 0:
            return hours * 3600
    return 300


__all__ = [
    "MarketDataClient",
    "MarketDataClientError",
    "MarketDataClientUnavailable",
]
