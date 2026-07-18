"""Chunked client for the Cloud-owned Studio market-data service."""

from __future__ import annotations

import base64
import hashlib
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from src.redis_client.manager import RedisClientManager


class StudioMarketDataQueryError(RuntimeError):
    """Raised when a Cloud market-data query cannot be completed precisely."""


class StudioMarketDataQueryClient:
    def __init__(
        self,
        base_url: str = "",
        *,
        service_secret: str,
        timeout: float = 30.0,
        redis_manager: RedisClientManager | None = None,
        base_url_resolver: Callable[[], str | Awaitable[str | None] | None] | None = None,
        max_rows: int = 10_000,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._base_url_resolver = base_url_resolver
        self._service_secret = service_secret.strip()
        self._timeout = max(1.0, float(timeout))
        self._redis_manager = redis_manager
        self._max_rows = min(max(int(max_rows), 1), 100_000)
        self._max_bytes = min(max(int(max_bytes), 1024), 64 * 1024 * 1024)

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url_resolver(
        self,
        resolver: Callable[[], str | Awaitable[str | None] | None] | None,
    ) -> None:
        self._base_url_resolver = resolver

    async def iter_bars(
        self,
        datasets: Sequence[tuple[str, str]],
        *,
        start: datetime,
        end: datetime,
        adjustment_view: str = "raw",
        require_complete_coverage: bool = True,
    ) -> AsyncIterator[tuple[str, str, list[dict[str, Any]]]]:
        normalized = [
            (str(symbol).strip().upper(), str(timeframe).removeprefix("bar_").strip().lower())
            for symbol, timeframe in datasets
        ]
        delivery_mode = "redis_ref" if self._redis_manager is not None else "inline"
        session = await self._request(
            "POST",
            "/internal/query/sessions",
            json={
                "datasets": [
                    {"symbol": symbol, "timeframe": timeframe}
                    for symbol, timeframe in normalized
                ],
                "startTime": _utc(start).isoformat(),
                "endTime": _utc(end).isoformat(),
                "adjustmentView": adjustment_view,
                "deliveryMode": delivery_mode,
                "maxRows": self._max_rows,
                "maxBytes": self._max_bytes,
                "requireCompleteCoverage": require_complete_coverage,
            },
        )
        session_id = str(session["sessionId"])
        cursor = str(session["cursor"])
        try:
            while cursor:
                chunk = await self._request(
                    "POST",
                    f"/internal/query/sessions/{session_id}/chunks/next",
                    json={"cursor": cursor},
                )
                if chunk.get("rowCount"):
                    payload = await self._chunk_payload(chunk)
                    rows = _decode_arrow(payload)
                    dataset_key = str(chunk.get("datasetKey") or "")
                    symbol, _, timeframe = dataset_key.partition("|")
                    yield symbol, timeframe, rows
                    await self._request(
                        "POST",
                        f"/internal/query/sessions/{session_id}/chunks/{chunk['chunkId']}/ack",
                    )
                cursor = str(chunk.get("nextCursor") or "")
                if chunk.get("done"):
                    break
        finally:
            await self._request(
                "DELETE",
                f"/internal/query/sessions/{session_id}",
                tolerate_missing=True,
            )

    async def fetch_bars(
        self,
        symbol: str,
        timeframe: str,
        *,
        start: datetime,
        end: datetime,
        adjustment_view: str = "raw",
        require_complete_coverage: bool = True,
    ) -> list[dict[str, Any]]:
        bars: list[dict[str, Any]] = []
        async for _, _, rows in self.iter_bars(
            [(symbol, timeframe)],
            start=start,
            end=end,
            adjustment_view=adjustment_view,
            require_complete_coverage=require_complete_coverage,
        ):
            bars.extend(_normalize_bars(rows, symbol))
        return bars

    async def _chunk_payload(self, chunk: Mapping[str, Any]) -> bytes:
        encoded = chunk.get("payloadBase64")
        if isinstance(encoded, str) and encoded:
            payload = base64.b64decode(encoded)
        else:
            redis_key = str(chunk.get("redisKey") or "").strip()
            if not redis_key or self._redis_manager is None:
                raise StudioMarketDataQueryError(
                    "Market-data chunk did not provide the configured delivery reference"
                )
            redis_client = await self._redis_manager.get_client()
            payload = await redis_client.get(redis_key)
            if not isinstance(payload, bytes):
                raise StudioMarketDataQueryError(
                    f"Market-data Redis chunk is missing or expired: {redis_key}"
                )
        expected = str(chunk.get("checksum") or "")
        actual = hashlib.sha256(payload).hexdigest()
        if expected and actual != expected:
            raise StudioMarketDataQueryError("Market-data chunk checksum mismatch")
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        tolerate_missing: bool = False,
    ) -> dict[str, Any]:
        base_url = await self._resolve_base_url()
        if not base_url:
            raise StudioMarketDataQueryError(
                "studio-market-data is unavailable in Cloud service discovery"
            )
        if not self._service_secret:
            raise StudioMarketDataQueryError(
                "Cloud service shared secret is not configured for studio-market-data"
            )
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    method,
                    f"{base_url}{path}",
                    headers={"x-cloud-service-secret": self._service_secret},
                    json=dict(json) if json is not None else None,
                )
        except httpx.HTTPError as exc:
            raise StudioMarketDataQueryError(
                f"studio-market-data request failed: {exc}"
            ) from exc
        if tolerate_missing and response.status_code in {404, 410}:
            return {}
        if response.is_error:
            try:
                detail = response.json().get("detail")
            except Exception:
                detail = response.text
            raise StudioMarketDataQueryError(
                f"studio-market-data rejected the query ({response.status_code}): {detail}"
            )
        return response.json()

    async def _resolve_base_url(self) -> str:
        if self._base_url_resolver is not None:
            resolved = self._base_url_resolver()
            if inspect.isawaitable(resolved):
                resolved = await resolved
            if resolved:
                base_url = str(resolved).strip().rstrip("/")
                if not base_url.startswith(("http://", "https://")):
                    raise StudioMarketDataQueryError(
                        "studio-market-data discovery returned an invalid HTTP URL"
                    )
                self._base_url = base_url
        return self._base_url


def _decode_arrow(payload: bytes) -> list[dict[str, Any]]:
    try:
        import pyarrow as pa
    except ImportError as exc:
        raise StudioMarketDataQueryError(
            "pyarrow is required for Studio market-data chunks"
        ) from exc
    try:
        with pa.ipc.open_stream(payload) as reader:
            return reader.read_all().to_pylist()
    except Exception as exc:
        raise StudioMarketDataQueryError("Invalid Arrow market-data chunk") from exc


def _normalize_bars(
    rows: Sequence[Mapping[str, Any]],
    symbol: str,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in rows:
        timestamp = item.get("timestamp")
        if isinstance(timestamp, str):
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if not isinstance(timestamp, datetime):
            continue
        timestamp = _utc(timestamp)
        normalized.append(
            {
                "symbol": str(item.get("symbol") or symbol).upper(),
                "timestamp": timestamp,
                "time": timestamp,
                "open": float(item.get("open") or 0.0),
                "high": float(item.get("high") or 0.0),
                "low": float(item.get("low") or 0.0),
                "close": float(item.get("close") or 0.0),
                "volume": float(item.get("volume") or 0.0),
            }
        )
    return normalized


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
