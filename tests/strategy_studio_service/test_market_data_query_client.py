from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pyarrow as pa
import pytest

from src.strategy_studio_service.backtest_runner import StudioBacktestRunner
from src.strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest
from src.strategy_studio_service.market_data_query_client import (
    StudioMarketDataQueryClient,
    _decode_arrow,
)
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine


def test_arrow_chunk_decoder_preserves_utc_timestamp() -> None:
    timestamp = datetime(2026, 7, 16, 14, 30, tzinfo=UTC)
    table = pa.Table.from_pylist(
        [
            {
                "symbol": "AAPL",
                "timestamp": timestamp,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
            }
        ]
    )
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    decoded = _decode_arrow(sink.getvalue().to_pybytes())
    assert decoded[0]["timestamp"] == timestamp


@pytest.mark.asyncio
async def test_query_client_awaits_discovered_base_url(monkeypatch) -> None:
    requested: list[str] = []

    async def resolve_base_url() -> str:
        return "http://cloud-studio-market-data:8116"

    class Response:
        status_code = 200
        is_error = False

        @staticmethod
        def json() -> dict[str, str]:
            return {"status": "ok"}

    class AsyncClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

        async def request(self, _method, url, **_kwargs):
            requested.append(url)
            return Response()

    monkeypatch.setattr(
        "src.strategy_studio_service.market_data_query_client.httpx.AsyncClient",
        AsyncClient,
    )
    client = StudioMarketDataQueryClient(
        service_secret="test-secret",
        base_url_resolver=resolve_base_url,
    )

    response = await client._request("GET", "/healthz")

    assert response == {"status": "ok"}
    assert requested == ["http://cloud-studio-market-data:8116/healthz"]
    assert client.base_url == "http://cloud-studio-market-data:8116"


@pytest.mark.asyncio
async def test_backtest_loader_uses_cloud_query_client_for_legacy_cache_request() -> None:
    start = datetime(2026, 7, 15, tzinfo=UTC)
    end = start + timedelta(hours=1)
    calls: list[dict] = []

    class QueryClient:
        async def fetch_bars(self, symbol, timeframe, **kwargs):
            calls.append({"symbol": symbol, "timeframe": timeframe, **kwargs})
            return [
                {
                    "symbol": symbol,
                    "timestamp": start,
                    "time": start,
                    "open": 1.0,
                    "high": 1.0,
                    "low": 1.0,
                    "close": 1.0,
                    "volume": 1.0,
                }
            ]

    runner = StudioBacktestRunner(
        SimpleNamespace(),
        market_data_query_client=QueryClient(),  # type: ignore[arg-type]
    )
    request = StudioBacktestRunCreateRequest(
        workflowId="workflow",
        symbols=["AAPL"],
        timeframe="5m",
        startTime=start,
        endTime=end,
        dataSource={"type": "studio_cache", "rootPath": "/must/not/be/read"},
    )
    bars = await runner._load_bars(request)
    assert len(bars) == 1
    assert calls == [
        {
            "symbol": "AAPL",
            "timeframe": "5m",
            "start": start,
            "end": end,
            "adjustment_view": "qfq_split",
            "require_complete_coverage": True,
        }
    ]


@pytest.mark.asyncio
async def test_workflow_run_local_cache_hook_uses_cloud_query_client() -> None:
    start = datetime(2026, 7, 15, tzinfo=UTC)
    end = start + timedelta(hours=1)
    calls: list[tuple[str, str]] = []

    class QueryClient:
        async def fetch_bars(self, symbol, timeframe, **_kwargs):
            calls.append((symbol, timeframe))
            return [{"symbol": symbol, "timestamp": start, "close": 1.0}]

    engine = StrategyStudioWorkflowEngine(
        market_data_query_client=QueryClient(),  # type: ignore[arg-type]
    )
    bars = await engine._load_bars_from_local_cache(
        symbol="AAPL",
        timeframe="5m",
        start=start,
        end=end,
    )
    assert bars[0]["symbol"] == "AAPL"
    assert calls == [("AAPL", "5m")]
