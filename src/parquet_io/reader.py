"""Helpers for reading from partitioned Parquet datasets."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional

try:
    import pyarrow as pa
    import pyarrow.dataset as ds
except ImportError as exc:  # pragma: no cover - import guard
    raise ImportError("parquet_io requires the 'pyarrow' package to be installed") from exc


@dataclass
class ParquetReader:
    """Read slices of a partitioned Parquet dataset."""

    base_path: Path
    schema: pa.Schema
    symbol_column: str = "symbol"
    timestamp_column: str = "timestamp"

    def __post_init__(self) -> None:
        self._base_path = Path(self.base_path)
        self._timestamp_type = self.schema.field(self.timestamp_column).type

    def read_range(
        self,
        symbol: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
        columns: Optional[Iterable[str]] = None,
    ) -> List[dict]:
        """Read records for ``symbol`` between ``start`` and ``end`` (inclusive)."""

        if not self._base_path.exists():
            return []

        dataset = ds.dataset(
            source=str(self._base_path),
            schema=self.schema,
            format="parquet",
            partitioning="hive",
        )

        filter_expr = ds.field(self.symbol_column) == symbol
        if start is not None:
            filter_expr = filter_expr & (ds.field(self.timestamp_column) >= pa.scalar(start, type=self._timestamp_type))
        if end is not None:
            filter_expr = filter_expr & (ds.field(self.timestamp_column) <= pa.scalar(end, type=self._timestamp_type))

        table = dataset.to_table(filter=filter_expr, columns=columns)
        return table.to_pylist()
