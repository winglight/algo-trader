"""Screeners-facing Broker Runner client; never imports a vendor adapter."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Mapping

from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.broker.dto import (
    BrokerHistoricalNewsItem,
    BrokerHistoricalNewsRequest,
    HistoricalBar,
    RealTimePrice,
    ScreenerDiscoveryRequest,
    ScreenerSnapshot,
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
