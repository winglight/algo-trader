from __future__ import annotations

from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("anyio")
pa = pytest.importorskip("pyarrow")

import pyarrow.parquet as pq
from fastapi.testclient import TestClient

try:  # pragma: no cover - support running without installing the package
    from server import AppResources, AppSettings, create_app
    from server.market_data import MarketDataCatalog
except ModuleNotFoundError:  # pragma: no cover - fallback when running from source tree
    from src.server import AppResources, AppSettings, create_app  # type: ignore
    from src.server.market_data import MarketDataCatalog  # type: ignore


def test_market_data_ranges_include_inferred_timestamps(tmp_path) -> None:
    base_path = tmp_path / "market-data"
    file_path = base_path / "bars" / "symbol=ES" / "2024" / "06" / "01" / "session.parquet"
    file_path.parent.mkdir(parents=True, exist_ok=True)

    table = pa.table(
        {
            "timestamp": [
                datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc),
                datetime(2024, 6, 1, 13, 30, tzinfo=timezone.utc),
            ],
            "value": [1, 2],
        }
    )
    pq.write_table(table, file_path)

    catalog = MarketDataCatalog(base_path=base_path)
    settings = AppSettings(
        market_data_path=str(base_path),
        allow_anonymous_access=True,
    )
    resources = AppResources(market_data_catalog=catalog)

    app = create_app(settings=settings, resources=resources)

    with TestClient(app) as client:
        response = client.get("/data/market/ranges")

    assert response.status_code == 200
    payload = response.json()
    assert payload["items"], "Expected at least one catalog entry"
    entry = payload["items"][0]
    assert entry["start"] is not None
    assert entry["end"] is not None
    assert entry["start"].startswith("2024-06-01T12:00:00")
    assert entry["end"].startswith("2024-06-01T13:30:00")
