"""Partition-aware Parquet writer."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError as exc:  # pragma: no cover - import guard
    raise ImportError("parquet_io requires the 'pyarrow' package to be installed") from exc


@dataclass
class ParquetWriter:
    """Write record batches to partitioned Parquet files."""

    base_path: Path
    schema: pa.Schema
    partition_columns: Sequence[str] = field(default_factory=tuple)
    file_prefix: str = "batch"

    def __post_init__(self) -> None:
        self._base_path = Path(self.base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._closed = False

    def write_batch(
        self,
        records: Iterable[Mapping[str, object]],
        partition_keys: Optional[Mapping[str, object]] = None,
    ) -> Path:
        """Write the provided records to a Parquet file."""

        if self._closed:
            raise RuntimeError("ParquetWriter has been closed.")

        record_list = list(records)
        if not record_list:
            raise ValueError("records must contain at least one entry")

        table = pa.Table.from_pylist(record_list, schema=self.schema)
        target_directory = self._resolve_partition_path(partition_keys or {})
        file_path = target_directory / f"{self.file_prefix}.parquet"
        self._maybe_consolidate_legacy_files(target_directory, file_path)
        if file_path.exists():
            # ``pyarrow.parquet.write_table`` removed the ``append`` argument in
            # recent releases. Emulate the previous behaviour by reading the
            # existing file and concatenating the new records before writing the
            # combined table back to disk.
            existing_table = pq.read_table(file_path)
            table = pa.concat_tables([existing_table, table])

        pq.write_table(table, file_path)
        return file_path

    def flush(self) -> None:
        """Flush writer state (no-op for the simple writer)."""

    def close(self) -> None:
        """Prevent additional writes from being issued."""

        self._closed = True

    # Internal helpers -------------------------------------------------

    def _resolve_partition_path(self, partition_keys: Mapping[str, object]) -> Path:
        if any(column not in partition_keys for column in self.partition_columns):
            missing = [column for column in self.partition_columns if column not in partition_keys]
            raise ValueError(f"Missing partition columns: {missing}")

        directory = self._base_path
        for column in self.partition_columns:
            value = partition_keys[column]
            directory = directory / f"{column}={self._sanitize_partition_value(value)}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _maybe_consolidate_legacy_files(self, directory: Path, consolidated_path: Path) -> None:
        if consolidated_path.exists():
            return

        legacy_files = sorted(directory.glob(f"{self.file_prefix}-*.parquet"))
        if not legacy_files:
            return

        pq_writer: pq.ParquetWriter | None = None
        try:
            for legacy_file in legacy_files:
                parquet_file = pq.ParquetFile(legacy_file)
                for batch in parquet_file.iter_batches():
                    table = pa.Table.from_batches([batch], schema=self.schema)
                    if pq_writer is None:
                        pq_writer = pq.ParquetWriter(consolidated_path, self.schema)
                    pq_writer.write_table(table)
        finally:
            if pq_writer is not None:
                pq_writer.close()

        if pq_writer is None:
            return

        for legacy_file in legacy_files:
            with contextlib.suppress(OSError):
                legacy_file.unlink()

    @staticmethod
    def _sanitize_partition_value(value: object) -> str:
        return str(value).replace("/", "_")
