from __future__ import annotations

from collections import Counter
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
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    paths = writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 9, 30)),
        {"symbol": "AAPL"},
    )
    writer.close()

    assert len(paths) == 1
    batch_path = paths[0]
    assert batch_path.exists()
    assert batch_path.name == "data.parquet"
    assert batch_path.parent.relative_to(tmp_path / "prices") == Path("AAPL/2024/04/18")


def test_writer_reuses_daily_partition_file(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    first_paths = writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 9, 30)),
        {"symbol": "AAPL"},
    )
    second_paths = writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 10, 30)),
        {"symbol": "AAPL"},
    )
    writer.close()

    assert first_paths == second_paths
    file_path = first_paths[0]
    assert list(file_path.parent.glob("*.parquet")) == [file_path]

    table = pq.read_table(file_path, schema=price_schema)
    assert table.num_rows == 6


def test_writer_consolidates_legacy_files(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(
        tmp_path / "prices",
        price_schema,
        partition_columns=["symbol", "date"],
        legacy_file_prefixes=("bars",),
    )
    partition = {"symbol": "AAPL"}
    target_dir = tmp_path / "prices" / "AAPL" / "2024" / "04" / "18"
    target_dir.mkdir(parents=True)

    legacy_records = _sample_records("AAPL", datetime(2024, 4, 18, 9, 30))
    legacy_table = pa.Table.from_pylist(legacy_records, schema=price_schema)
    pq.write_table(legacy_table.slice(0, 2), target_dir / "bars-00000.parquet")
    pq.write_table(legacy_table.slice(2, 1), target_dir / "bars-00001.parquet")

    new_records = _sample_records("AAPL", datetime(2024, 4, 18, 10, 30))
    output_paths = writer.write_batch(new_records, partition)
    writer.close()

    assert output_paths == [target_dir / "data.parquet"]
    assert sorted(target_dir.glob("bars-*.parquet")) == []

    combined = pq.read_table(target_dir / "data.parquet", schema=price_schema)
    assert combined.num_rows == len(legacy_records) + len(new_records)


def test_writer_splits_cross_day_batches(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    records = _sample_records("AAPL", datetime(2024, 4, 18, 23, 58)) + _sample_records(
        "AAPL", datetime(2024, 4, 19, 0, 1)
    )
    paths = writer.write_batch(records, {"symbol": "AAPL"})
    writer.close()

    assert sorted(path.parent.name for path in paths) == ["18", "19"]
    expected_counts = Counter(
        record["timestamp"].strftime("%d") for record in records
    )
    for path in paths:
        table = pq.read_table(path, schema=price_schema)
        day = path.parent.name
        assert table.num_rows == expected_counts[day]


def test_writer_deduplicates_records(tmp_path: Path, price_schema: pa.Schema) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    start = datetime(2024, 4, 18, 9, 30)
    records = _sample_records("AAPL", start)
    duplicate_records = records[:1] + _sample_records("AAPL", start + timedelta(minutes=3))

    writer.write_batch(records, {"symbol": "AAPL"})
    paths = writer.write_batch(duplicate_records, {"symbol": "AAPL"})
    writer.close()

    table = pq.read_table(paths[0], schema=price_schema)
    all_records = records + duplicate_records
    expected_total = len({record["timestamp"] for record in all_records})

    if not hasattr(pa.Table, "drop_duplicates"):
        pytest.skip("pyarrow.Table.drop_duplicates is not available")

    assert table.num_rows == expected_total


def test_writer_handles_corrupted_existing_file(
    tmp_path: Path, price_schema: pa.Schema, caplog: pytest.LogCaptureFixture
) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    partition = {"symbol": "AAPL"}
    target_dir = tmp_path / "prices" / "AAPL" / "2024" / "04" / "18"
    target_dir.mkdir(parents=True)
    existing_file = target_dir / "data.parquet"
    existing_file.write_text("not a parquet file")

    with caplog.at_level("WARNING"):
        paths = writer.write_batch(
            _sample_records("AAPL", datetime(2024, 4, 18, 9, 30)),
            partition,
        )

    writer.close()

    assert paths == [existing_file]
    backup_file = existing_file.with_suffix(existing_file.suffix + ".corrupted")
    assert backup_file.exists()

    table = pq.read_table(existing_file, schema=price_schema)
    assert table.num_rows == 3
    assert any("unreadable Parquet file" in message for message in caplog.messages)


def test_writer_uses_atomic_replacement(
    tmp_path: Path, price_schema: pa.Schema, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = ParquetWriter(tmp_path / "prices", price_schema, partition_columns=["symbol", "date"])
    partition = {"symbol": "AAPL"}
    target_dir = tmp_path / "prices" / "AAPL" / "2024" / "04" / "18"

    write_calls: list[Path] = []
    original_write_table = pq.write_table

    def _tracking_write_table(table: pa.Table, where, *args, **kwargs):
        write_calls.append(Path(where))
        return original_write_table(table, where, *args, **kwargs)

    monkeypatch.setattr(pq, "write_table", _tracking_write_table)

    writer.write_batch(
        _sample_records("AAPL", datetime(2024, 4, 18, 9, 30)),
        partition,
    )
    writer.close()

    assert write_calls, "Expected Parquet writes to be recorded"
    final_path = target_dir / "data.parquet"
    assert final_path.exists()
    assert write_calls[0] != final_path
    assert write_calls[0].parent == target_dir
    assert write_calls[0].name.startswith(".data.parquet.")
    assert write_calls[0].suffix == ".tmp"
    assert all(path.suffix != ".tmp" for path in target_dir.iterdir())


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
