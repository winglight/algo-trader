from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from src.server.routes import data


def test_cache_summary_uses_actual_parquet_days_not_monthly_filename_range(monkeypatch) -> None:
    entry = SimpleNamespace(
        symbol="MES",
        data_type="bar_1m",
        # Monthly filenames infer this full range, even when only July 1 has rows.
        start=datetime(2026, 7, 1, tzinfo=UTC),
        end=datetime(2026, 7, 31, 23, 59, tzinfo=UTC),
        path=Path("202607_MES_1m.parquet"),
        size_bytes=123,
    )
    monkeypatch.setattr(data, "_entry_daily_counts", lambda _: {"2026-07-01": 895})

    payload = data._summarise_cache_entries([entry])

    days = payload["symbols"][0]["timeframes"][0]["years"][0]["days"]
    assert days == [{"date": "2026-07-01", "status": "complete"}]
