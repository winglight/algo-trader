"""Helpers for reading and writing cached dataset splits."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any, Iterable, Mapping, Sequence

try:  # pragma: no cover - optional dependency mirrors dataset manager usage.
    import pyarrow as pa  # type: ignore[import-untyped]
    import pyarrow.parquet as pq  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

METADATA_SUFFIX = ".meta.json"
ID_DELIMITER = "__"


def build_split_cache_id(symbol: str, interval: str, split: str) -> str:
    safe_symbol = str(symbol).strip().lower()
    safe_interval = str(interval).strip().lower()
    safe_split = str(split).strip().lower()
    return f"{safe_symbol}{ID_DELIMITER}{safe_interval}{ID_DELIMITER}{safe_split}"


def parse_split_cache_id(value: str) -> tuple[str, str, str] | None:
    parts = value.split(ID_DELIMITER)
    if len(parts) < 3:
        return None
    return parts[0], parts[1], parts[2]


def build_windowed_cache_id(
    symbol: str,
    interval: str,
    split: str,
    *,
    start_at: datetime | None,
    end_at: datetime | None,
) -> str:
    base = build_split_cache_id(symbol, interval, split)
    if start_at is None or end_at is None:
        return base
    start_ts = int(start_at.timestamp())
    end_ts = int(end_at.timestamp())
    return f"{base}{ID_DELIMITER}{start_ts}-{end_ts}"


def build_cache_filename(cache_id: str, fmt: str) -> str:
    return f"{cache_id}.{fmt}"


def metadata_path(cache_path: Path) -> Path:
    return cache_path.with_suffix(METADATA_SUFFIX)


def write_split_metadata(
    cache_path: Path,
    *,
    symbol: str,
    interval: str,
    split: str,
    lookback: int,
    rows: int,
    feature_count: int,
    created_at: datetime,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    features: Sequence[str] | None = None,
    synthetic: bool = False,
    id: str | None = None,
) -> None:
    payload = {
        "id": id or f"{symbol.lower()}-{interval}",
        "symbol": symbol,
        "interval": interval,
        "split": split,
        "lookback": lookback,
        "synthetic": synthetic,
        "lookbackWindow": f"{lookback} bars",
        "rows": rows,
        "featureCount": feature_count,
        "createdAt": created_at.isoformat(),
    }
    if start_at is not None:
        payload["startAt"] = start_at.isoformat()
    if end_at is not None:
        payload["endAt"] = end_at.isoformat()
    if features is not None:
        payload["features"] = [feature for feature in features]
    try:
        with metadata_path(cache_path).open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
    except OSError:  # pragma: no cover - defensive persistence guard
        return


def load_split_metadata(cache_path: Path) -> Mapping[str, Any] | None:
    path = metadata_path(cache_path)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError):  # pragma: no cover - defensive parsing guard
        return None
    if isinstance(payload, Mapping):
        return payload
    return None


def load_cached_split_records(path: Path) -> Sequence[Mapping[str, Any]]:
    if path.suffix == ".json":
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
        if not isinstance(payload, Sequence):
            raise ValueError("cached split payload must be an array")
        return tuple(
            item for item in payload if isinstance(item, Mapping)
        )
    if path.suffix == ".parquet":
        if pq is None or pa is None:
            raise RuntimeError("pyarrow is required to load parquet cached splits")
        table = pq.read_table(path)
        return tuple(entry for entry in table.to_pylist() if isinstance(entry, Mapping))
    raise ValueError("Unsupported cached split format")


def normalise_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def infer_time_bounds(records: Sequence[Mapping[str, Any]]) -> tuple[datetime | None, datetime | None]:
    timestamps: list[datetime] = []
    for entry in records:
        ts_value = entry.get("timestamp")
        ts = normalise_timestamp(ts_value)
        if ts is not None:
            timestamps.append(ts)
    if not timestamps:
        return None, None
    timestamps.sort()
    return timestamps[0], timestamps[-1]


def extract_feature_names(records: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    if not records:
        return tuple()
    feature_keys: set[str] = set()
    for entry in records:
        for key in entry.keys():
            if isinstance(key, str):
                feature_keys.add(key)
    excluded = {"symbol", "interval", "timestamp"}
    filtered = sorted(key for key in feature_keys if key not in excluded)
    return tuple(filtered)


def summarize_numeric_features(
    records: Sequence[Mapping[str, Any]],
) -> Sequence[Mapping[str, float | None | str]]:
    if not records:
        return tuple()
    feature_keys: set[str] = set()
    for entry in records:
        feature_keys.update(entry.keys())

    statistics: list[Mapping[str, float | None | str]] = []
    total_rows = len(records)
    for feature in sorted(feature_keys):
        values = [entry.get(feature) for entry in records]
        numeric_values: list[float] = []
        missing = 0
        for value in values:
            if value is None:
                missing += 1
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                numeric_values.append(float(value))
            else:
                numeric_values = []
                break
        if not numeric_values:
            continue
        mean_value = mean(numeric_values)
        variance = 0.0
        if len(numeric_values) > 1:
            variance = sum((value - mean_value) ** 2 for value in numeric_values) / len(numeric_values)
        std_value = math.sqrt(variance)
        missing_ratio = missing / total_rows if total_rows else None
        statistics.append(
            {
                "feature": feature,
                "mean": mean_value,
                "std": std_value,
                "min": min(numeric_values),
                "max": max(numeric_values),
                "missing_ratio": missing_ratio,
            }
        )
    return tuple(statistics)


def iter_cached_split_files(cache_path: Path) -> Iterable[Path]:
    for path in sorted(cache_path.glob("*")):
        if not path.is_file():
            continue
        if path.name.endswith(METADATA_SUFFIX):
            continue
        if path.suffix not in {".json", ".parquet", ".npz"}:
            continue
        yield path


def find_cached_split_path(cache_path: Path, split: str) -> Path | None:
    for suffix in (".json", ".parquet", ".npz"):
        candidate = cache_path / f"{split}{suffix}"
        if candidate.exists():
            return candidate
    return None


def resolve_latest_cache_id(
    cache_path: Path,
    *,
    symbol: str,
    interval: str,
    split: str,
) -> str | None:
    candidates: list[tuple[datetime, str]] = []
    norm_symbol = str(symbol).strip().lower()
    norm_interval = str(interval).strip().lower()
    norm_split = str(split).strip().lower()
    for path in iter_cached_split_files(cache_path):
        metadata = load_split_metadata(path)
        if not metadata:
            continue
        if str(metadata.get("symbol", "")).strip().lower() != norm_symbol:
            continue
        if str(metadata.get("interval", "")).strip().lower() != norm_interval:
            continue
        if str(metadata.get("split", "")).strip().lower() != norm_split:
            continue
        created_value = metadata.get("createdAt") or metadata.get("created_at")
        created_at = normalise_timestamp(created_value)
        if created_at is None:
            created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        candidates.append((created_at, path.stem))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    base_id = build_split_cache_id(symbol, interval, split)
    fallback = find_cached_split_path(cache_path, base_id)
    if fallback is not None:
        return fallback.stem
    return None


def list_cached_split_candidates(
    cache_path: Path,
    *,
    symbol: str,
    interval: str,
    split: str,
) -> list[Mapping[str, Any]]:
    candidates: list[dict[str, Any]] = []
    norm_symbol = str(symbol).strip().lower()
    norm_interval = str(interval).strip().lower()
    norm_split = str(split).strip().lower()
    for path in iter_cached_split_files(cache_path):
        metadata = load_split_metadata(path)
        if metadata:
            if str(metadata.get("symbol", "")).strip().lower() != norm_symbol:
                continue
            if str(metadata.get("interval", "")).strip().lower() != norm_interval:
                continue
            if str(metadata.get("split", "")).strip().lower() != norm_split:
                continue
            created_value = metadata.get("createdAt") or metadata.get("created_at")
            created_at = normalise_timestamp(created_value)
            if created_at is None:
                created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            candidates.append(
                {
                    "id": path.stem,
                    "created_at": created_at,
                    "start_at": normalise_timestamp(metadata.get("startAt") or metadata.get("start_at")),
                    "end_at": normalise_timestamp(metadata.get("endAt") or metadata.get("end_at")),
                }
            )
            continue
        parsed = parse_split_cache_id(path.stem)
        if not parsed:
            continue
        parsed_symbol, parsed_interval, parsed_split = parsed
        if parsed_symbol != norm_symbol or parsed_interval != norm_interval or parsed_split != norm_split:
            continue
        created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        candidates.append(
            {
                "id": path.stem,
                "created_at": created_at,
                "start_at": None,
                "end_at": None,
            }
        )
    candidates.sort(key=lambda item: item["created_at"], reverse=True)
    return candidates


def resolve_cache_id_for_window(
    cache_path: Path,
    *,
    symbol: str,
    interval: str,
    split: str,
    start_at: Any,
    end_at: Any,
) -> str | None:
    requested_start = normalise_timestamp(start_at)
    requested_end = normalise_timestamp(end_at)
    if requested_start is None or requested_end is None:
        return None
    candidates: list[tuple[datetime, str]] = []
    norm_symbol = str(symbol).strip().lower()
    norm_interval = str(interval).strip().lower()
    norm_split = str(split).strip().lower()
    for path in iter_cached_split_files(cache_path):
        metadata = load_split_metadata(path)
        if not metadata:
            continue
        if str(metadata.get("symbol", "")).strip().lower() != norm_symbol:
            continue
        if str(metadata.get("interval", "")).strip().lower() != norm_interval:
            continue
        if str(metadata.get("split", "")).strip().lower() != norm_split:
            continue
        meta_start = normalise_timestamp(metadata.get("startAt") or metadata.get("start_at"))
        meta_end = normalise_timestamp(metadata.get("endAt") or metadata.get("end_at"))
        if meta_start is None or meta_end is None:
            continue
        if meta_start != requested_start or meta_end != requested_end:
            continue
        created_value = metadata.get("createdAt") or metadata.get("created_at")
        created_at = normalise_timestamp(created_value)
        if created_at is None:
            created_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        candidates.append((created_at, path.stem))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    return None
