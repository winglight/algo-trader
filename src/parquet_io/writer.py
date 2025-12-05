"""Partition-aware Parquet writer."""
from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence
from uuid import uuid4

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
    from pyarrow.lib import ArrowInvalid
except ImportError as exc:  # pragma: no cover - import guard
    raise ImportError("parquet_io requires the 'pyarrow' package to be installed") from exc


@dataclass
class ParquetWriter:
    """Write record batches to partitioned Parquet files."""

    base_path: Path
    schema: pa.Schema
    partition_columns: Sequence[str] = field(default_factory=tuple)
    file_name: str = "data.parquet"
    timestamp_column: str = "timestamp"
    date_partition_name: str = "date"
    file_prefix: Optional[str] = None
    legacy_file_prefixes: Sequence[str] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        self._logger = logging.getLogger(__name__)
        self._base_path = Path(self.base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._partition_columns = tuple(self.partition_columns)
        if self.date_partition_name and self.date_partition_name not in self._partition_columns:
            self._partition_columns = (*self._partition_columns, self.date_partition_name)
        prefix = (self.file_prefix or "").strip()
        self._file_prefix = prefix or None
        self._legacy_file_prefixes = tuple(
            candidate.strip()
            for candidate in self.legacy_file_prefixes
            if isinstance(candidate, str) and candidate.strip()
        )

    def write_batch(
        self,
        records: Iterable[Mapping[str, object]],
        partition_keys: Optional[Mapping[str, object]] = None,
    ) -> list[Path]:
        """Write the provided records to one or more Parquet files."""

        if self._closed:
            raise RuntimeError("ParquetWriter has been closed.")

        record_list = list(records)
        if not record_list:
            raise ValueError("records must contain at least one entry")

        table = pa.Table.from_pylist(record_list, schema=self.schema)
        grouped_tables = self._split_table_by_day(table)

        written_paths: list[Path] = []
        for date_key, day_table in grouped_tables.items():
            partition_values = dict(partition_keys or {})
            partition_values[self.date_partition_name] = date_key
            target_directory = self._resolve_partition_path(partition_values)
            if self._file_prefix:
                self._migrate_static_partition_file(target_directory)
                file_path = self._allocate_partition_file(target_directory)
                tables: list[pa.Table] = [day_table]
            else:
                file_path = target_directory / self.file_name
                self._maybe_consolidate_legacy_files(target_directory, file_path)
                tables = [day_table]
                if file_path.exists():
                    try:
                        existing_table = pq.read_table(file_path, schema=self.schema)
                    except (ArrowInvalid, ValueError, OSError) as exc:
                        backup_path = file_path.with_suffix(file_path.suffix + ".corrupted")
                        with contextlib.suppress(OSError):
                            file_path.replace(backup_path)
                        self._logger.warning(
                            "Detected unreadable Parquet file at %s; renamed to %s and regenerating."
                            " Error: %s",
                            file_path,
                            backup_path,
                            exc,
                        )
                    else:
                        tables.insert(0, existing_table)
            combined = pa.concat_tables(tables).combine_chunks()
            with contextlib.suppress(AttributeError):
                combined = combined.drop_duplicates()
            self._write_table_atomically(combined, file_path)
            written_paths.append(file_path)

        return written_paths

    def flush(self) -> None:
        """Flush writer state (no-op for the simple writer)."""

    def close(self) -> None:
        """Prevent additional writes from being issued."""

        self._closed = True

    # Internal helpers -------------------------------------------------

    def _resolve_partition_path(self, partition_keys: Mapping[str, object]) -> Path:
        if any(column not in partition_keys for column in self._partition_columns):
            missing = [column for column in self._partition_columns if column not in partition_keys]
            raise ValueError(f"Missing partition columns: {missing}")

        directory = self._base_path
        for column in self._partition_columns:
            value = partition_keys[column]
            if column == self.date_partition_name:
                year, month, day = self._split_date_partition(value)
                for component in (year, month, day):
                    directory = directory / component
                continue
            directory = directory / self._sanitize_partition_value(value)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _maybe_consolidate_legacy_files(self, directory: Path, consolidated_path: Path) -> None:
        if consolidated_path.exists():
            return

        legacy_files: list[Path] = []
        for prefix in self._legacy_file_prefixes:
            legacy_files.extend(sorted(directory.glob(f"{prefix}-*.parquet")))
            candidate = directory / f"{prefix}.parquet"
            if candidate.exists():
                legacy_files.append(candidate)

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

    def _split_table_by_day(self, table: pa.Table) -> dict[str, pa.Table]:
        if self.timestamp_column not in table.schema.names:
            raise ValueError(
                f"timestamp column '{self.timestamp_column}' missing from record batch"
            )

        timestamp_values = table.column(self.timestamp_column).to_pylist()
        groups: dict[str, list[int]] = {}
        for index, value in enumerate(timestamp_values):
            if not isinstance(value, datetime):
                raise ValueError("timestamp values must be datetime instances")
            groups.setdefault(value.date().isoformat(), []).append(index)

        if not groups:
            raise ValueError("no valid timestamp values found in records")

        grouped_tables: dict[str, pa.Table] = {}
        for date_key, indices in groups.items():
            index_array = pa.array(indices, type=pa.int64())
            grouped_tables[date_key] = table.take(index_array)
        return grouped_tables

    def _split_date_partition(self, value: object) -> tuple[str, str, str]:
        if isinstance(value, datetime):
            date_value = value.date()
        elif isinstance(value, str):
            try:
                date_value = datetime.fromisoformat(value).date()
            except ValueError as exc:
                raise ValueError(f"Invalid date partition value: {value}") from exc
        else:
            raise ValueError(f"Unsupported date partition value type: {type(value)!r}")

        return (
            f"{date_value.year:04d}",
            f"{date_value.month:02d}",
            f"{date_value.day:02d}",
        )

    @staticmethod
    def _sanitize_partition_value(value: object) -> str:
        return str(value).replace("/", "_")

    def _write_table_atomically(self, table: pa.Table, destination: Path) -> None:
        """Write ``table`` to ``destination`` using an atomic replace."""

        temp_name = f".{destination.name}.{uuid4().hex}.tmp"
        temp_path = destination.with_name(temp_name)

        try:
            pq.write_table(table, temp_path)
            temp_path.replace(destination)
        except Exception:
            with contextlib.suppress(OSError):
                temp_path.unlink()
            raise

    def _allocate_partition_file(self, directory: Path) -> Path:
        timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%f")
        suffix = uuid4().hex[:8]
        prefix = self._file_prefix or Path(self.file_name).stem or "data"
        return directory / f"{prefix}-{timestamp}-{suffix}.parquet"

    def _migrate_static_partition_file(self, directory: Path) -> None:
        if not self._file_prefix:
            return
        legacy_targets = [directory / self.file_name]
        for prefix in self._legacy_file_prefixes:
            legacy_targets.append(directory / f"{prefix}.parquet")
        for legacy_path in legacy_targets:
            if not legacy_path.exists():
                continue
            migrated = directory / f"{self._file_prefix}-legacy-{uuid4().hex}.parquet"
            try:
                legacy_path.replace(migrated)
            except OSError:
                continue
