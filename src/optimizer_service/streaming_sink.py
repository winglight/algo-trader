"""Streaming persistence helpers for optimizer combination results."""

from __future__ import annotations

import json
import math
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, MutableMapping, Sequence
from urllib.parse import unquote, urlparse

try:  # pragma: no cover - import guard exercised indirectly in tests
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError as exc:  # pragma: no cover - defensive guard
    raise ImportError(
        "optimizer_service.streaming_sink requires the 'pyarrow' package"
    ) from exc

__all__ = [
    "CombinationStreamingSink",
    "load_streamed_combinations",
]


_SCHEMA = pa.schema(
    [
        pa.field("index", pa.int64()),
        pa.field("feature", pa.string()),
        pa.field("parameters_json", pa.string()),
        pa.field("metrics_json", pa.string()),
        pa.field("score", pa.float64()),
    ]
)


def _normalise_json(value: Mapping[str, object] | Sequence[object] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _path_from_uri(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme and parsed.scheme != "file":
        raise ValueError(f"unsupported URI scheme: {parsed.scheme}")
    if parsed.scheme == "file":
        path = Path(unquote(parsed.path))
    else:
        path = Path(uri)
    return path


@dataclass(slots=True)
class CombinationStreamingSink:
    """Accumulates evaluated combinations and flushes them to Parquet chunks."""

    chunk_size: int = 500
    base_path: Path | None = None
    file_prefix: str = "chunk"
    _buffer: list[MutableMapping[str, object]] = field(default_factory=list, init=False)
    _chunk_index: int = field(default=0, init=False)
    _path: Path = field(init=False)

    def __post_init__(self) -> None:
        root = self.base_path or Path(tempfile.mkdtemp(prefix="optimizer-combos-"))
        self._path = Path(root)
        self._path.mkdir(parents=True, exist_ok=True)

    @property
    def path(self) -> Path:
        """Return the base directory where chunks are written."""

        return self._path

    @property
    def uri(self) -> str:
        """Return a file URI pointing at the persisted dataset."""

        return self._path.resolve().as_uri()

    def emit(self, record: Mapping[str, object]) -> None:
        """Append ``record`` to the current buffer and flush if needed."""

        serialised: MutableMapping[str, object] = {
            "index": int(record.get("index", 0) or 0),
            "feature": record.get("feature"),
            "parameters_json": _normalise_json(record.get("parameters")),
            "metrics_json": _normalise_json(record.get("metrics")),
            "score": float(record.get("score", 0.0) or 0.0),
        }
        self._buffer.append(serialised)
        if len(self._buffer) >= max(1, self.chunk_size):
            self._flush()

    def flush(self) -> None:
        """Force any buffered combinations to be written out."""

        if self._buffer:
            self._flush()

    def finalize(self) -> str:
        """Flush remaining records and return the dataset URI."""

        self.flush()
        return self.uri

    def _flush(self) -> None:
        file_path = self._path / f"{self.file_prefix}-{self._chunk_index:05d}.parquet"
        self._chunk_index += 1
        table = self._build_table(self._buffer)
        pq.write_table(table, file_path)
        self._buffer.clear()

    @staticmethod
    def _build_table(records: Iterable[Mapping[str, object]]) -> pa.Table:
        indexes: list[int] = []
        features: list[str | None] = []
        parameters: list[str | None] = []
        metrics: list[str | None] = []
        scores: list[float] = []

        for record in records:
            indexes.append(int(record.get("index", 0) or 0))
            feature = record.get("feature")
            features.append(str(feature) if feature not in {None, ""} else None)
            parameters.append(record.get("parameters_json"))
            metrics.append(record.get("metrics_json"))
            value = record.get("score", 0.0)
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                numeric = math.nan
            scores.append(numeric)

        arrays = {
            "index": pa.array(indexes, type=pa.int64()),
            "feature": pa.array(features, type=pa.string()),
            "parameters_json": pa.array(parameters, type=pa.string()),
            "metrics_json": pa.array(metrics, type=pa.string()),
            "score": pa.array(scores, type=pa.float64()),
        }
        return pa.table(arrays, schema=_SCHEMA)


def load_streamed_combinations(uri: str, limit: int | None = None) -> list[dict[str, object]]:
    """Load streamed combinations from ``uri`` and return them as dictionaries."""

    base_path = _path_from_uri(uri)
    if not base_path.exists():
        return []

    combination_records: list[dict[str, object]] = []
    for chunk_path in sorted(base_path.glob("*.parquet")):
        table = pq.read_table(chunk_path, schema=_SCHEMA)
        indexes = table.column("index").to_pylist()
        features = table.column("feature").to_pylist()
        parameters = table.column("parameters_json").to_pylist()
        metrics = table.column("metrics_json").to_pylist()
        scores = table.column("score").to_pylist()

        for index, feature, params_json, metrics_json, score in zip(
            indexes, features, parameters, metrics, scores
        ):
            record = {
                "index": int(index) if index is not None else 0,
                "feature": feature,
                "parameters": json.loads(params_json) if params_json else {},
                "metrics": json.loads(metrics_json) if metrics_json else {},
                "score": float(score) if score is not None else math.nan,
            }
            combination_records.append(record)
            if limit is not None and len(combination_records) >= limit:
                return combination_records

    combination_records.sort(key=lambda item: item.get("index", 0))
    return combination_records

