"""Tests for the Parquet persistence import fallback behaviour."""

from __future__ import annotations

import asyncio
import builtins
import importlib
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.market_data.config import (
    MarketDataPersistenceSettings,
    MarketDataSubscription,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_parquet_worker_uses_src_package_when_top_level_missing(
    tmp_path, monkeypatch
) -> None:
    """Ensure the worker can recover when ``parquet_io`` is missing from PYTHONPATH."""

    stub_module = types.ModuleType("src.parquet_io")

    class DummyWriter:  # pragma: no cover - simple stub used in tests
        """Minimal stand-in for the real Parquet writer used by the worker."""

        instances: list["DummyWriter"] = []

        def __init__(
            self,
            base_path,
            schema,
            partition_columns=(),
            file_prefix="batch",
        ) -> None:
            self.base_path = Path(base_path)
            self.base_path.mkdir(parents=True, exist_ok=True)
            self.partition_columns = tuple(partition_columns)
            self.file_prefix = file_prefix
            self.schema = schema
            self.writes: list[tuple[list[dict], dict]] = []
            self.closed = False
            DummyWriter.instances.append(self)

        def write_batch(self, records, partition_keys=None):
            batch_records = list(records)
            partitions = dict(partition_keys or {})
            self.writes.append((batch_records, partitions))
            return self.base_path / "dummy.parquet"

        def flush(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    def ensure_schema(schema_definition):
        return schema_definition

    schema_module = types.ModuleType("src.parquet_io.schema")
    schema_module.ensure_schema = ensure_schema

    stub_module.ParquetWriter = DummyWriter
    stub_module.ensure_schema = ensure_schema
    stub_module.schema = schema_module

    import src

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "parquet_io":
            raise ModuleNotFoundError("No module named 'parquet_io'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.delitem(sys.modules, "parquet_io", raising=False)
    monkeypatch.setitem(sys.modules, "src.parquet_io", stub_module)
    monkeypatch.setitem(sys.modules, "src.parquet_io.schema", schema_module)
    monkeypatch.setattr(src, "parquet_io", stub_module, raising=False)
    monkeypatch.delitem(sys.modules, "src.market_data.persistence", raising=False)

    persistence = importlib.import_module("src.market_data.persistence")

    assert persistence.ParquetWriter is DummyWriter

    settings = MarketDataPersistenceSettings(
        enabled=True,
        base_path=str(tmp_path),
        flush_interval_seconds=0.01,
        max_batch_size=1,
        max_queue_size=10,
    )

    worker = persistence.ParquetPersistenceWorker(settings)
    await worker.start()

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=True,
        enable_bars=True,
    )

    bar_timestamp = datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc)
    await worker.enqueue_bars(
        subscription,
        [
            {
                "timestamp": bar_timestamp.isoformat(),
                "open": 4200.0,
                "high": 4201.0,
                "low": 4199.5,
                "close": 4200.5,
                "volume": 1000,
                "wap": 4200.2,
                "count": 15,
            }
        ],
        timeframe="bar_1s",
    )

    dom_timestamp = datetime(2024, 5, 21, 12, 0, 5, tzinfo=timezone.utc)
    await worker.enqueue_dom(
        subscription,
        {
            "subscription_id": subscription.subscription_id,
            "symbol": subscription.symbol,
            "exchange": subscription.exchange,
            "currency": subscription.currency,
            "timestamp": dom_timestamp.isoformat(),
            "depth": 1,
            "bids": [{"price": 4200.0, "size": 2.0, "market_maker": "MM1"}],
            "asks": [{"price": 4200.5, "size": 1.5, "market_maker": "MM2"}],
            "best_bid": {"price": 4200.0, "size": 2.0},
            "best_ask": {"price": 4200.5, "size": 1.5},
            "mid_price": 4200.25,
            "spread": 0.5,
            "total_bid_size": 2.0,
            "total_ask_size": 1.5,
        },
    )

    metrics_timestamp = datetime(2024, 5, 21, 12, 0, 6, tzinfo=timezone.utc)
    await worker.enqueue_dom_metrics(
        subscription,
        {
            "timestamp": metrics_timestamp.isoformat(),
            "mid_price": 4200.35,
            "spread": 0.5,
            "total_bid_size": 3.5,
            "total_ask_size": 1.5,
            "obi": 0.7,
            "ofi": 1.2,
            "cvd": 1.2,
        },
    )

    await asyncio.sleep(0)
    await worker.shutdown()

    bar_writer = next(w for w in DummyWriter.instances if w.file_prefix == "bars")
    dom_writer = next(w for w in DummyWriter.instances if w.file_prefix == "dom")
    dom_metrics_writer = next(
        w for w in DummyWriter.instances if w.file_prefix == "dom_metrics"
    )

    assert len(bar_writer.writes) == 1
    bar_records, bar_partition = bar_writer.writes[0]
    assert bar_partition["symbol"] == "ES"
    assert bar_partition["date"] == "2024-05-21"
    assert bar_records[0]["timeframe"] == "bar_1s"

    assert len(dom_writer.writes) == 1
    dom_records, dom_partition = dom_writer.writes[0]
    assert dom_partition["symbol"] == "ES"
    assert dom_records[0]["depth"] == 1
    assert dom_records[0]["mid_price"] == pytest.approx(4200.25)

    assert len(dom_metrics_writer.writes) == 1
    metrics_records, metrics_partition = dom_metrics_writer.writes[0]
    assert metrics_partition["symbol"] == "ES"
    assert metrics_records[0]["obi"] == pytest.approx(0.7)
    assert metrics_records[0]["ofi"] == pytest.approx(1.2)


@pytest.mark.anyio
async def test_parquet_worker_falls_back_when_writer_lacks_date_partition_support(
    tmp_path, monkeypatch, caplog
) -> None:
    """Ensure fallback activates when external writer cannot disable date partitions."""

    pytest.importorskip("pyarrow")

    class LegacyWriter:  # pragma: no cover - simple stub used to trigger fallback
        def __init__(self, *args, **kwargs) -> None:
            self.args = args
            self.kwargs = kwargs

        def write_batch(self, *_args, **_kwargs):  # pragma: no cover - should never be called
            raise AssertionError("Fallback did not use bundled ParquetWriter")

        def flush(self) -> None:  # pragma: no cover - interface completeness
            return None

        def close(self) -> None:  # pragma: no cover - interface completeness
            return None

    def ensure_schema(schema_definition):  # pragma: no cover - simple passthrough
        return schema_definition

    schema_module = types.ModuleType("parquet_io.schema")
    schema_module.ensure_schema = ensure_schema

    stub_module = types.ModuleType("parquet_io")
    stub_module.ParquetWriter = LegacyWriter
    stub_module.ensure_schema = ensure_schema
    stub_module.schema = schema_module

    caplog.set_level(logging.INFO)

    monkeypatch.setitem(sys.modules, "parquet_io", stub_module)
    monkeypatch.setitem(sys.modules, "parquet_io.schema", schema_module)
    monkeypatch.delitem(sys.modules, "src.market_data.persistence", raising=False)

    persistence = importlib.import_module("src.market_data.persistence")

    from src.parquet_io.writer import ParquetWriter as BundledWriter

    assert persistence.ParquetWriter is BundledWriter

    warning_messages = [record.getMessage() for record in caplog.records]
    assert any("lacks configurable date partition support" in message for message in warning_messages)
    assert any(
        "Market data persistence using src.parquet_io.ParquetWriter" in message
        for message in warning_messages
    )

    settings = MarketDataPersistenceSettings(
        enabled=True,
        base_path=str(tmp_path),
        dom_subdirectory="dom",
        dom_metrics_subdirectory="dom_metrics",
        flush_interval_seconds=0.01,
        max_batch_size=1,
        max_queue_size=10,
    )

    worker = persistence.ParquetPersistenceWorker(settings)
    await worker.start()

    subscription = MarketDataSubscription(
        symbol="ES",
        sec_type="FUT",
        exchange="CME",
        currency="USD",
        enable_dom=True,
        enable_bars=False,
    )

    dom_timestamp = datetime(2024, 5, 21, 12, 0, tzinfo=timezone.utc)
    await worker.enqueue_dom(
        subscription,
        {
            "timestamp": dom_timestamp.isoformat(),
            "depth": 1,
            "bids": [],
            "asks": [],
        },
    )

    metrics_timestamp = datetime(2024, 5, 21, 12, 1, tzinfo=timezone.utc)
    await worker.enqueue_dom_metrics(
        subscription,
        {
            "timestamp": metrics_timestamp.isoformat(),
            "mid_price": 4200.0,
            "obi": 0.1,
            "ofi": 0.2,
            "total_bid_size": 1.0,
            "total_ask_size": 2.0,
        },
    )

    await asyncio.sleep(0)
    await worker.shutdown()

    dom_dir = tmp_path / "dom" / "symbol=ES" / "date=2024-05-21"
    metrics_dir = tmp_path / "dom_metrics" / "symbol=ES" / "date=2024-05-21"

    assert dom_dir.is_dir()
    assert metrics_dir.is_dir()
    assert any(path.suffix == ".parquet" for path in dom_dir.iterdir())
    assert any(path.suffix == ".parquet" for path in metrics_dir.iterdir())
