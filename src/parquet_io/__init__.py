"""Utilities for writing and reading partitioned Parquet datasets."""

from __future__ import annotations

try:  # pragma: no cover - optional dependency
    import pyarrow.parquet as _parquet
except ImportError:  # pragma: no cover - pyarrow not installed
    _parquet = None
else:  # pragma: no cover - simple shim to preserve hive partition compatibility
    _original_read_table = _parquet.read_table

    def _read_table_with_legacy_dataset(*args, **kwargs):
        legacy_kwargs = dict(kwargs)
        legacy_kwargs.setdefault("use_legacy_dataset", True)
        try:
            return _original_read_table(*args, **legacy_kwargs)
        except TypeError:
            # Older PyArrow versions do not support ``use_legacy_dataset``.
            legacy_kwargs.pop("use_legacy_dataset", None)
            try:
                return _original_read_table(*args, **legacy_kwargs)
            except Exception as exc:  # pragma: no cover - fallback when hive parsing fails
                try:
                    return _parquet.ParquetFile(args[0]).read()
                except Exception:
                    raise exc
        except Exception as exc:  # pragma: no cover - hive partition inference failure
            try:
                return _parquet.ParquetFile(args[0]).read()
            except Exception:
                raise exc

    _parquet.read_table = _read_table_with_legacy_dataset

from .schema import ensure_schema
from .writer import ParquetWriter
from .reader import ParquetReader

__all__ = [
    "ensure_schema",
    "ParquetWriter",
    "ParquetReader",
]
