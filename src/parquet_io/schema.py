"""Schema helpers for Parquet read/write utilities."""
from __future__ import annotations

from typing import Mapping, MutableMapping, Union

try:
    import pyarrow as pa
except ImportError as exc:  # pragma: no cover - import guard
    raise ImportError("parquet_io requires the 'pyarrow' package to be installed") from exc


_PRIMITIVE_TYPE_MAP: MutableMapping[Union[type, str], pa.DataType] = {
    str: pa.string(),
    "str": pa.string(),
    "string": pa.string(),
    int: pa.int64(),
    "int": pa.int64(),
    "int64": pa.int64(),
    float: pa.float64(),
    "float": pa.float64(),
    "float64": pa.float64(),
    bool: pa.bool_(),
    "bool": pa.bool_(),
}


def _normalize_type(value: Union[pa.DataType, type, str]) -> pa.DataType:
    if isinstance(value, pa.DataType):
        return value
    if value in _PRIMITIVE_TYPE_MAP:
        return _PRIMITIVE_TYPE_MAP[value]
    if value in {"datetime", "datetime64", "datetime64[us]"}:
        return pa.timestamp("us")
    if value in {"datetime64[ms]", "datetime_ms"}:
        return pa.timestamp("ms")
    if value in {"datetime64[ns]", "datetime_ns"}:
        return pa.timestamp("ns")
    if value in {"date", "date32"}:
        return pa.date32()
    if value in {"date64"}:
        return pa.date64()
    if value is bytes or value == "bytes":
        return pa.binary()
    raise ValueError(f"Unsupported schema type hint: {value!r}")


def ensure_schema(fields: Mapping[str, Union[pa.DataType, type, str]]) -> pa.Schema:
    """Create a :class:`pyarrow.Schema` from a mapping of field definitions."""

    pa_fields = [pa.field(name, _normalize_type(data_type)) for name, data_type in fields.items()]
    return pa.schema(pa_fields)
