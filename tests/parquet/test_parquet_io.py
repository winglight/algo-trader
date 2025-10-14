from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

from parquet_io import ParquetReader, ParquetWriter, ensure_schema


@pytest.fixture()
def price_schema() -> pa.Schema:
    return ensure_schema(
        {
            "symbol": str,
            "timestamp": "datetime64[us]",
            "price": float,
            "volume": int,
        }
    )


def _sample_records(symbol: str, start: datetime) -> list[dict]:
    return [
        {
            "symbol": symbol,
            "timestamp": start + timedelta(minutes=index),
            "price": 100 + index * 0.5,
            "volume": 10 + index,
        }
        for index in range(3)
    ]


def test_writer_creates_partition_directories(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol"])
    batch_path = writer.write_batch(_sample_records("AAPL", datetime(2024, 4, 18, 9, 30)), {"symbol": "AAPL"})
    writer.close()

    assert batch_path.exists()
    assert batch_path.parent.name == "symbol=AAPL"


def test_writer_reuses_daily_partition_file(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    first_batch = writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 9, 30)),
        {"symbol": "AAPL", "date": "2024-04-18"},
    )
    second_batch = writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 10, 30)),
        {"symbol": "AAPL", "date": "2024-04-18"},
    )
    writer.close()

    assert first_batch == second_batch
    assert list(first_batch.parent.glob("*.parquet")) == [first_batch]


def test_writer_consolidates_legacy_files(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(
        tmp_path / "prices",
        price_schema,
        partition_columns=["symbol", "date"],
        file_prefix="bars",
    )
    partition = {"symbol": "AAPL", "date": "2024-04-18"}
    target_dir = tmp_path / "prices" / "symbol=AAPL" / "date=2024-04-18"
    target_dir.mkdir(parents=True)

    legacy_records = _sample_records("AAPL", datetime(2024, 4, 18, 9, 30))
    legacy_table = pa.Table.from_pylist(legacy_records, schema=price_schema)
    pq.write_table(legacy_table.slice(0, 2), target_dir / "bars-00000.parquet")
    pq.write_table(legacy_table.slice(2, 1), target_dir / "bars-00001.parquet")

    new_records = _sample_records("AAPL", datetime(2024, 4, 18, 10, 30))
    output_path = writer.write_batch(new_records, partition)
    writer.close()

    assert output_path == target_dir / "bars.parquet"
    assert sorted(target_dir.glob("bars-*.parquet")) == []

    combined = pq.read_table(output_path, schema=price_schema)
    assert combined.num_rows == len(legacy_records) + len(new_records)


def test_reader_filters_by_time_range(tmp_path: Path, price_schema: pa.Schema) -> None:
    dataset_root = tmp_path / "prices"
    writer = ParquetWriter(dataset_root, price_schema, partition_columns=["symbol"])
    start = datetime(2024, 4, 18, 9, 30)
    writer.write_batch(_sample_records("AAPL", start), {"symbol": "AAPL"})
    writer.write_batch(_sample_records("AAPL", start + timedelta(days=1)), {"symbol": "AAPL"})
    writer.write_batch(_sample_records("TSLA", start), {"symbol": "TSLA"})
    writer.close()

    reader = ParquetReader(dataset_root, price_schema)
    lower_bound = start + timedelta(minutes=1)
    upper_bound = start + timedelta(minutes=1, seconds=1)
    rows = reader.read_range("AAPL", start=lower_bound, end=upper_bound)

    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["timestamp"] == lower_bound


def test_reader_returns_empty_for_missing_dataset(tmp_path: Path, price_schema: pa.Schema) -> None:
    reader = ParquetReader(tmp_path / "missing", price_schema)
    assert reader.read_range("AAPL") == []
