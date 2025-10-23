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
    "BatchContext",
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


@dataclass(slots=True, frozen=True)
class BatchContext:
    """Metadata describing the lifecycle of a batch of combination records."""

    batch_id: str | None = None
    chunk_index: int | None = None
    position: int | None = None
    size: int | None = None
    finalize: bool = False

    def should_finalize(self) -> bool:
        """Return ``True`` when the current record should flush its batch."""

        if self.finalize:
            return True
        if self.position is not None and self.size is not None:
            return self.position + 1 >= self.size
        return False


@dataclass(slots=True)
class CombinationStreamingSink:
    """Accumulates evaluated combinations and flushes them to Parquet chunks."""

    chunk_size: int = 500
    base_path: Path | None = None
    file_prefix: str = "chunk"
    _buffer: list[MutableMapping[str, object]] = field(default_factory=list, init=False)
    _chunk_index: int = field(default=0, init=False)
    _path: Path = field(init=False)
    _active_context: BatchContext | None = field(default=None, init=False)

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

    def emit(self, record: Mapping[str, object], *, batch: BatchContext | None = None) -> str | None:
        """Append ``record`` to the current buffer and flush if needed.

        Parameters
        ----------
        record:
            The combination payload to append to the buffer.
        batch:
            Optional :class:`BatchContext` describing the batch this record
            belongs to. When provided the sink will flush at the end of the
            batch (``batch.should_finalize()``) and use the supplied
            ``chunk_index``/``batch_id`` to derive a deterministic file name.

        Returns
        -------
        Optional[str]
            File URI pointing at the flushed Parquet chunk when a flush occurs;
            ``None`` when the record remains buffered.
        """

        serialised: MutableMapping[str, object] = {
            "index": int(record.get("index", 0) or 0),
            "feature": record.get("feature"),
            "parameters_json": _normalise_json(record.get("parameters")),
            "metrics_json": _normalise_json(record.get("metrics")),
            "score": float(record.get("score", 0.0) or 0.0),
        }
        self._buffer.append(serialised)

        flush_uri: str | None = None

        if batch is not None:
            if (
                self._active_context is not None
                and batch.batch_id is not None
                and self._active_context.batch_id is not None
                and batch.batch_id != self._active_context.batch_id
            ):
                self.flush()
            self._active_context = batch

        if batch is None and len(self._buffer) >= max(1, self.chunk_size):
            path = self._flush(None)
            flush_uri = path.resolve().as_uri()

        if batch is not None and batch.should_finalize() and self._buffer:
            path = self._flush(batch)
            flush_uri = path.resolve().as_uri()
            self._active_context = None
        elif batch is not None and batch.should_finalize():
            self._active_context = None

        return flush_uri

    def flush(self) -> None:
        """Force any buffered combinations to be written out."""

        if self._buffer:
            context = self._active_context
            self._flush(context)
            self._active_context = None

    def finalize(self) -> str:
        """Flush remaining records and return the dataset URI."""

        self.flush()
        return self.uri

    def _flush(self, batch: BatchContext | None) -> Path:
        file_path = self._resolve_chunk_path(batch)
        table = self._build_table(self._buffer)
        pq.write_table(table, file_path)
        self._buffer.clear()
        return file_path

    def _resolve_chunk_path(self, batch: BatchContext | None) -> Path:
        if batch is not None:
            if batch.chunk_index is not None:
                try:
                    index_value = int(batch.chunk_index)
                except (TypeError, ValueError):
                    suffix = str(batch.chunk_index)
                else:
                    suffix = f"{index_value:05d}"
                return self._path / f"{self.file_prefix}-{suffix}.parquet"
            if batch.batch_id:
                safe = "".join(
                    ch if ch.isalnum() or ch in {"-", "_"} else "-"
                    for ch in str(batch.batch_id)
                )
                if not safe:
                    safe = f"{self._chunk_index:05d}"
                return self._path / f"{self.file_prefix}-{safe}.parquet"
        file_path = self._path / f"{self.file_prefix}-{self._chunk_index:05d}.parquet"
        self._chunk_index += 1
        return file_path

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

