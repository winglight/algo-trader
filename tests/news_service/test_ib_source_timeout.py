from __future__ import annotations

import httpx
import pytest

from src.news_service.config import SourceSettings
from src.news_service.sources.base import SourceExecutionError
from src.news_service.sources.ib_source import IbNewsSource


class _TimeoutingMarketDataClient:
    async def fetch_ib_news(
        self,
        symbol: str,
        *,
        providers: list[str] | None = None,
        limit: int = 20,
        published_before: str | None = None,
    ) -> dict[str, object]:
        raise httpx.ReadTimeout("timed out")


@pytest.mark.asyncio
async def test_ib_source_wraps_market_data_timeout_as_structured_timeout() -> None:
    source = IbNewsSource(
        SourceSettings(
            source_id="ib-primary",
            type="ib",
            params={"symbols": ["NQ"], "providers": ["BRFG"]},
        ),
        market_data_client=_TimeoutingMarketDataClient(),
    )

    with pytest.raises(SourceExecutionError) as exc_info:
        await source.fetch(limit=5)

    error = exc_info.value
    assert error.error_class == "timeout"
    assert error.message == "IB news request timed out for NQ"
    assert error.diagnostics["symbol"] == "NQ"
    assert error.diagnostics["providers_requested"] == ["BRFG"]
