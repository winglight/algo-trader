"""HTTP client for the market data service used by the news service."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

import httpx


class MarketDataClientError(RuntimeError):
    """Base exception raised when market data requests fail."""


class MarketDataClientUnavailable(MarketDataClientError):
    """Raised when the market data service cannot be reached."""


class MarketDataClient:
    """Minimal market data client that fetches latest prices by symbol."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 5.0) -> None:
        self._base_url = base_url.rstrip("/") + "/"
        self._timeout = float(timeout_seconds)

    @property
    def base_url(self) -> str:
        return self._base_url

    async def fetch_latest_ticker(self, symbol: str) -> Mapping[str, Any]:
        async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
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


__all__ = [
    "MarketDataClient",
    "MarketDataClientError",
    "MarketDataClientUnavailable",
]
