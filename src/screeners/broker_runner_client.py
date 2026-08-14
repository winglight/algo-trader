"""Screeners-facing Broker Runner client; never imports a vendor adapter."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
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


class ScreenersBrokerRunnerClient:
    def __init__(self, client: BrokerRunnerClient) -> None:
        self._client = client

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
        return await self._client.request_market_snapshot(
            contract,
            generic_tick_list=generic_tick_list,
            snapshot_timeout=snapshot_timeout,
        )

    async def contract_details(
        self, contract: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        return await self._client.request_contract_details(contract)

    async def historical_bars(
        self,
        contract: Mapping[str, Any],
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "20 D",
        bar_size: str = "5 mins",
        what_to_show: str = "TRADES",
        use_rth: bool = False,
    ) -> list[HistoricalBar]:
        return await self._client.get_historical_data(
            contract,
            end_datetime=end_datetime,
            duration=duration,
            bar_size=bar_size,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )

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


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_str(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None
