import asyncio

import pytest

from src.market_data.application import (
    MarketDataApiResources,
    MarketDataApiSettings,
    create_app,
)
from src.market_data.query import MarketDataQueryService
from src.market_data.storage import DataUnavailableError


class _RaisingProvider:
    def __init__(self, *args, **kwargs):
        raise ImportError("pyarrow not installed")

def test_create_app_without_pyarrow(monkeypatch):
    monkeypatch.setattr(
        "src.market_data.application.HistoricalDataProvider",
        _RaisingProvider,
    )

    resources = MarketDataApiResources()
    resources.auto_start_market_data_service = False

    app = create_app(settings=MarketDataApiSettings(), resources=resources)

    async def _exercise() -> None:
        async with app.router.lifespan_context(app):
            provider = app.state.market_data_provider
            assert provider is not None
            with pytest.raises(DataUnavailableError) as excinfo:
                await provider.fetch_bars("ES", "bar_1s")
            assert excinfo.value.reason == "dataset_missing"
            assert "pyarrow" in (excinfo.value.hint or "").lower()

            query_service = app.state.market_data_query
            assert isinstance(query_service, MarketDataQueryService)

            market_service = app.state.market_data_service
            assert market_service is not None

    asyncio.run(_exercise())
