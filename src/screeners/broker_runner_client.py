"""Screeners-facing Broker Runner client; never imports a vendor adapter."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.broker.dto import (
    BrokerHistoricalNewsItem,
    BrokerHistoricalNewsRequest,
    HistoricalBar,
    RealTimePrice,
    ScreenerDiscoveryRequest,
    ScreenerSnapshot,
    ScreenerSymbolRow,
)
from ati_shared_sdk.common.market_data.api import MarketDataServiceClient


class ScreenersBrokerRunnerClient:
    def __init__(
        self,
        client: BrokerRunnerClient,
        *,
        market_data_client: MarketDataServiceClient | None = None,
        history_signals: Any | None = None,
        history_wait_seconds: float = 2.0,
    ) -> None:
        self._client = client
        self._market_data_client = market_data_client
        self.history_signals = history_signals
        self.history_wait_seconds = history_wait_seconds

    async def manifest(self) -> dict[str, object]:
        return dict(await self._client.get_manifest())

    async def scanner_parameters(self) -> str:
        return await self._client.get_scanner_parameters()

    async def stream_discovery(
        self, request: ScreenerDiscoveryRequest
    ) -> AsyncIterator[ScreenerSnapshot]:
        return await self._client.stream_scanner_data(request)

    async def discovery_snapshot(
        self,
        request: ScreenerDiscoveryRequest,
        *,
        timeout_seconds: float,
    ) -> ScreenerSnapshot:
        """Fetch one finite scanner snapshot for an interactive Preview.

        Runtime discovery intentionally keeps using the streaming API. Preview
        must not own a remote stream while optional display enrichment is
        queued, because a reconnect can otherwise leave it waiting forever for
        the first pub/sub event.
        """

        rows = await self._client.request_scanner_data(
            {
                "scanCode": request.source_key,
                "instrument": request.instrument,
                "locationCode": request.location_code,
                "numberOfRows": request.max_rows,
                "filters": [
                    {"tag": key, "value": value}
                    for key, value in request.parameters.items()
                ],
            },
            stream_seconds=max(0.1, timeout_seconds),
        )
        return ScreenerSnapshot(
            source_key=request.source_key,
            rows=tuple(
                ScreenerSymbolRow(
                    rank=int(row.get("rank") or 0),
                    symbol=str(row.get("symbol") or ""),
                    contract_id=_optional_int(row.get("conId")),
                    sec_type=_optional_str(row.get("secType")),
                    exchange=_optional_str(row.get("exchange")),
                    primary_exchange=_optional_str(row.get("primaryExchange")),
                    currency=_optional_str(row.get("currency")),
                    local_symbol=_optional_str(row.get("localSymbol")),
                    trading_class=_optional_str(row.get("tradingClass")),
                    native_fields=dict(row.get("nativeFields") or {}),
                )
                for row in rows
                if str(row.get("symbol") or "").strip()
            ),
            received_at=datetime.now(timezone.utc),
        )

    async def market_snapshot(
        self,
        contract: Mapping[str, Any],
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._market_data_client is not None:
            symbol = str(contract.get("symbol") or "").strip().upper()
            if symbol:
                try:
                    ticker = await self._market_data_client.fetch_latest_ticker(symbol)
                    cached = ticker.model_dump(mode="json", exclude_none=True)
                    if _has_market_values(cached):
                        return cached
                except Exception:
                    # Preserve the direct Broker Runner fallback when the shared
                    # market-data service itself is unavailable.
                    pass
        snapshot = await self._client.request_market_snapshot(
            contract,
            generic_tick_list=generic_tick_list,
            snapshot_timeout=snapshot_timeout,
        )
        if not _has_market_values(snapshot):
            raise RuntimeError("screener_market_snapshot_unavailable")
        return snapshot

    async def contract_details(
        self, contract: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        return await self._client.request_contract_details(contract)

    async def fundamental_report(
        self, contract: Mapping[str, Any], *, report_type: str = "ReportSnapshot"
    ) -> str:
        report = await self._client.request_fundamental_report(
            contract, report_type=report_type
        )
        return report.content

    async def historical_bars(
        self,
        contract: Mapping[str, Any],
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "35 D",
        bar_size: str = "5 mins",
        what_to_show: str = "TRADES",
        use_rth: bool = False,
    ) -> list[HistoricalBar]:
        if self._market_data_client is not None:
            end_at = (
                end_datetime
                if isinstance(end_datetime, datetime)
                else datetime.now(timezone.utc)
            )
            if end_at.tzinfo is None:
                end_at = end_at.replace(tzinfo=timezone.utc)
            duration_parts = duration.strip().upper().split()
            duration_days = (
                int(duration_parts[0])
                if len(duration_parts) == 2 and duration_parts[1] == "D"
                else 35
            )
            cursor = await self.history_signals.open() if self.history_signals is not None else None
            response = await self._market_data_client.fetch_historical(
                symbol=str(contract.get("symbol") or "").strip().upper(),
                timeframe=_market_timeframe(bar_size),
                start=end_at - timedelta(days=max(1, duration_days)),
                end=end_at,
                # A cache miss must enqueue the service's single-flight
                # backfill. Previously Screeners only read the empty cache and
                # every subsequent Preview stayed empty as well.
                schedule_backfill=True,
            )
            # Open before capture so a completed fill cannot race past the waiter.
            if not response.items and cursor is not None:
                symbol = str(contract.get("symbol") or "").strip().upper()
                subject = f"{symbol}:{_market_timeframe(bar_size)}"
                try:
                    async with asyncio.timeout(self.history_wait_seconds):
                        while not response.items:
                            hints = await cursor.wait()
                            if not any(topic == "runtime.resync" or topic == "market.history" and scope == subject
                                       for topic, scope in hints):
                                continue
                            response = await self._market_data_client.fetch_historical(
                                symbol=symbol, timeframe=_market_timeframe(bar_size),
                                start=end_at-timedelta(days=max(1, duration_days)), end=end_at,
                                schedule_backfill=False)
                except TimeoutError:
                    pass
            cached_bars = [
                HistoricalBar(
                    time=item.timestamp,
                    open=item.open,
                    high=item.high,
                    low=item.low,
                    close=item.close,
                    volume=float(item.volume or 0.0),
                    wap=None,
                    count=None,
                )
                for item in response.items
            ]
            if cached_bars:
                return cached_bars
        bars = await self._client.get_historical_data(
            contract,
            end_datetime=end_datetime,
            duration=duration,
            bar_size=bar_size,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )
        if not bars:
            raise RuntimeError("screener_historical_bars_unavailable")
        return bars

    async def news_provider_codes(self) -> tuple[str, ...]:
        providers = await self._client.request_news_providers()
        return tuple(item.code for item in providers)

    async def historical_news(
        self, request: BrokerHistoricalNewsRequest
    ) -> list[BrokerHistoricalNewsItem]:
        return await self._client.request_historical_news(request)

    async def stream_realtime_price(
        self, contract: Mapping[str, Any]
    ) -> AsyncIterator[RealTimePrice]:
        return await self._client.stream_real_time_price(contract, snapshot=False)

    async def close(self) -> None:
        await self._client.close()


__all__ = ["ScreenersBrokerRunnerClient"]


def _market_timeframe(bar_size: str) -> str:
    normalized = bar_size.strip().lower()
    aliases = {
        "1 min": "bar_1m",
        "1 mins": "bar_1m",
        "5 min": "bar_5m",
        "5 mins": "bar_5m",
        "15 min": "bar_15m",
        "15 mins": "bar_15m",
        "1 hour": "bar_1h",
        "1 day": "bar_1d",
    }
    return aliases.get(normalized, f"bar_{normalized.replace(' ', '')}")


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_str(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _has_market_values(snapshot: Mapping[str, Any]) -> bool:
    return any(
        snapshot.get(key) is not None
        for key in ("last", "marketPrice", "close", "bid", "ask", "volume", "high")
    )
