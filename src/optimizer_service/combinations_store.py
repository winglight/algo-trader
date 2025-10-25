"""Persistence helpers for optimizer task combinations."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlparse

try:  # pragma: no cover - optional dependency guard
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover - pyarrow not installed
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

from .chunk_utils import extract_chunk_combinations, normalise_chunk_payload

__all__ = [
    "OPTIMIZER_DATA_ROOT",
    "delete_plan_data",
    "delete_task_data",
    "get_task_chunk_count",
    "cleanup_task_chunk_files",
    "merge_task_combination_chunks",
    "is_pyarrow_available",
    "write_task_combinations",
]


_LOGGER = logging.getLogger(__name__)
OPTIMIZER_DATA_ROOT = Path("data/optimizer")


def is_pyarrow_available() -> bool:
    """Return ``True`` when :mod:`pyarrow` is available for use."""

    return pa is not None and pq is not None


def write_task_combinations(
    plan_id: str,
    task_id: str,
    result: Mapping[str, Any] | None,
    *,
    job_id: str | None = None,
    combinations: Sequence[Mapping[str, Any]] | None = None,
    completed_at: datetime | None = None,
    summary: Mapping[str, Any] | None = None,
    score: float | None = None,
    base_path: Path | str | None = None,
    chunk_index: int | None = None,
    parquet_uri: str | Path | None = None,
) -> str | None:
    """Persist optimizer combinations for a completed task.

    Parameters
    ----------
    plan_id:
        Identifier of the optimizer plan.
    task_id:
        Identifier of the optimisation task execution.
    result:
        Raw result payload returned by the worker. Only used as a fallback when
        ``combinations`` is ``None``.
    job_id:
        Identifier of the job instance that produced the result.
    combinations:
        Explicit combination payload extracted from ``result``. If omitted the
        combinations will be collected from ``result['combinations']`` or the
        legacy ``result['metrics']['combinations']`` field.
    completed_at:
        Timestamp describing when the task finished execution.
    summary:
        Aggregated summary metrics for the task result.
    score:
        A representative score for the task result (for example ``best_score``).
    base_path:
        Optional override for the persistence directory, used primarily for
        testing.
    chunk_index:
        When provided the payload is stored as a temporary chunk file. Chunk
        indices are 1-based and persisted as ``{task_id}.chunkNNNNN.parquet``.
    parquet_uri:
        Optional path or URI to a Parquet dataset that should be copied into
        the final ``{task_id}.parquet`` file. Mutually exclusive with
        ``chunk_index``.
    """

    if not is_pyarrow_available():
        _LOGGER.debug(
            "Skipping combination persistence for plan %s task %s because pyarrow is not available.",
            plan_id,
            task_id,
        )
        return None

    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    target_directory = target_root / plan_id
    target_directory.mkdir(parents=True, exist_ok=True)
    final_path = target_directory / f"{task_id}.parquet"

    normalised_chunk_index = None
    if chunk_index is not None:
        try:
            normalised_chunk_index = int(chunk_index)
        except (TypeError, ValueError) as exc:
            raise ValueError("chunk_index must be an integer") from exc
        if normalised_chunk_index <= 0:
            raise ValueError("chunk_index must be positive")

    summary_map = dict(summary or {})

    if parquet_uri is not None:
        source = _resolve_parquet_uri(parquet_uri)
        table = pq.read_table(str(source))  # type: ignore[union-attr]
        schema_names = set(table.schema.names)

        if "metrics_json" not in schema_names:
            if normalised_chunk_index is not None:
                target_path = target_directory / _chunk_file_name(
                    task_id, normalised_chunk_index
                )
            else:
                target_path = final_path

            target_path.parent.mkdir(parents=True, exist_ok=True)
            source_path = source
            try:
                source_resolved = source_path.resolve(strict=True)
            except FileNotFoundError:
                source_resolved = source_path.resolve()
            target_resolved = target_path.resolve()
            if source_resolved == target_resolved:
                return target_resolved.as_uri()

            shutil.copy2(source_resolved, target_path)
            return target_path.resolve().as_uri()

        records: list[Mapping[str, Any]] = []
        for row in table.to_pylist():
            parameters_payload = row.get("parameters_json")
            parameters: Mapping[str, Any] | None = None
            if isinstance(parameters_payload, (str, bytes)):
                parameters_text = (
                    parameters_payload.decode("utf-8")
                    if isinstance(parameters_payload, bytes)
                    else parameters_payload
                )
                try:
                    loaded_parameters = json.loads(parameters_text)
                except json.JSONDecodeError:
                    loaded_parameters = {}
                if isinstance(loaded_parameters, Mapping):
                    parameters = loaded_parameters
            elif isinstance(parameters_payload, Mapping):
                parameters = parameters_payload

            metrics_payload = row.get("metrics_json")
            metrics: Mapping[str, Any] | None = None
            if isinstance(metrics_payload, (str, bytes)):
                metrics_text = (
                    metrics_payload.decode("utf-8")
                    if isinstance(metrics_payload, bytes)
                    else metrics_payload
                )
                try:
                    loaded_metrics = json.loads(metrics_text)
                except json.JSONDecodeError:
                    loaded_metrics = {}
                if isinstance(loaded_metrics, Mapping):
                    metrics = loaded_metrics
            elif isinstance(metrics_payload, Mapping):
                metrics = metrics_payload

            combination: dict[str, Any] = {
                "index": row.get("index"),
                "feature": row.get("feature"),
                "parameters": parameters or {},
            }
            if metrics is not None:
                combination["metrics"] = metrics
            score_value = row.get("score")
            if score_value not in (None, ""):
                combination["score"] = score_value

            records.append(
                _build_record(
                    plan_id,
                    task_id,
                    job_id,
                    combination,
                    completed_at,
                    summary_map,
                    score,
                )
            )

        if not records:
            return None

        transformed = pa.Table.from_pylist(records)  # type: ignore[union-attr]

        if normalised_chunk_index is not None:
            target_path = target_directory / _chunk_file_name(
                task_id, normalised_chunk_index
            )
        else:
            target_path = final_path
        pq.write_table(transformed, target_path)  # type: ignore[union-attr]
        return target_path.resolve().as_uri()

    combination_entries = _resolve_combinations(result, combinations)
    if not combination_entries:
        _LOGGER.debug(
            "No combination entries provided for plan %s task %s; nothing to persist.",
            plan_id,
            task_id,
        )
        return None

    records = [
        _build_record(
            plan_id,
            task_id,
            job_id,
            entry,
            completed_at,
            summary_map,
            score,
        )
        for entry in combination_entries
    ]

    if not records:
        return None

    table = pa.Table.from_pylist(records)  # type: ignore[union-attr]

    if normalised_chunk_index is not None:
        chunk_path = target_directory / _chunk_file_name(task_id, normalised_chunk_index)
        pq.write_table(table, chunk_path)  # type: ignore[union-attr]
        return chunk_path.resolve().as_uri()

    pq.write_table(table, final_path)  # type: ignore[union-attr]
    return final_path.resolve().as_uri()


def delete_plan_data(plan_id: str, base_path: Path | str | None = None) -> None:
    """Remove persisted combination data for ``plan_id`` if present."""

    if not plan_id:
        return

    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    plan_directory = target_root / plan_id
    with contextlib.suppress(FileNotFoundError):
        shutil.rmtree(plan_directory)


def delete_task_data(
    plan_id: str, task_id: str, base_path: Path | str | None = None
) -> None:
    """Remove the persisted combination data for a specific task."""

    if not plan_id or not task_id:
        return

    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    plan_directory = target_root / plan_id
    task_path = plan_directory / f"{task_id}.parquet"

    with contextlib.suppress(FileNotFoundError):
        task_path.unlink()

    cleanup_task_chunk_files(plan_id, task_id, base_path=base_path)

    if plan_directory.is_dir():
        try:
            next(plan_directory.iterdir())
        except StopIteration:
            with contextlib.suppress(OSError):
                plan_directory.rmdir()


def get_task_chunk_count(
    plan_id: str, task_id: str, *, base_path: Path | str | None = None
) -> int:
    """Return the number of persisted chunk files for ``task_id``."""

    return len(_chunk_file_paths(plan_id, task_id, base_path=base_path))


def cleanup_task_chunk_files(
    plan_id: str, task_id: str, *, base_path: Path | str | None = None
) -> int:
    """Remove any temporary chunk files associated with ``task_id``."""

    removed = 0
    for _, path in _chunk_file_paths(plan_id, task_id, base_path=base_path):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
            removed += 1
    return removed


def merge_task_combination_chunks(
    plan_id: str,
    task_id: str,
    *,
    base_path: Path | str | None = None,
    cleanup: bool = True,
) -> str | None:
    """Merge chunked combination files into the final Parquet dataset."""

    if not is_pyarrow_available():
        return None

    chunk_entries = _chunk_file_paths(plan_id, task_id, base_path=base_path)
    if not chunk_entries:
        return None

    tables = [pq.read_table(path) for _, path in chunk_entries]  # type: ignore[union-attr]
    if not tables:
        return None

    combined = pa.concat_tables(tables)  # type: ignore[union-attr]
    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    plan_directory = target_root / plan_id
    plan_directory.mkdir(parents=True, exist_ok=True)
    final_path = plan_directory / f"{task_id}.parquet"
    pq.write_table(combined, final_path)  # type: ignore[union-attr]

    if cleanup:
        cleanup_task_chunk_files(plan_id, task_id, base_path=base_path)

    return final_path.resolve().as_uri()


def _resolve_combinations(
    result: Mapping[str, Any] | None,
    combinations: Sequence[Mapping[str, Any]] | None,
) -> Sequence[Mapping[str, Any]]:
    if combinations:
        return list(combinations)
    if not isinstance(result, Mapping):
        return []

    chunk_payload = normalise_chunk_payload(result.get("chunks"))
    if chunk_payload:
        chunk_combos = extract_chunk_combinations(chunk_payload)
        if chunk_combos:
            return chunk_combos

    direct = result.get("combinations")
    if isinstance(direct, Sequence):
        resolved_direct = [dict(entry) for entry in direct if isinstance(entry, Mapping)]
        if resolved_direct:
            return resolved_direct
    summary = result.get("summary")
    if isinstance(summary, Mapping):
        summary_combos = summary.get("combinations")
        if isinstance(summary_combos, Sequence):
            resolved_summary = [
                dict(entry) for entry in summary_combos if isinstance(entry, Mapping)
            ]
            if resolved_summary:
                return resolved_summary
    metrics = result.get("metrics")
    if isinstance(metrics, Mapping):
        legacy_combos = metrics.get("combinations")
        if isinstance(legacy_combos, Sequence):
            return [dict(entry) for entry in legacy_combos if isinstance(entry, Mapping)]
    return []


def _build_record(
    plan_id: str,
    task_id: str,
    job_id: str | None,
    combination: Mapping[str, Any],
    completed_at: datetime | None,
    summary: Mapping[str, Any],
    score: float | None,
) -> Mapping[str, Any]:
    metrics = combination.get("metrics")
    metrics_map = dict(metrics) if isinstance(metrics, Mapping) else {}
    parameters = combination.get("parameters")
    if "score" in combination:
        combination_score = combination.get("score")
    else:
        combination_score = score

    record: dict[str, Any] = {
        "plan_id": plan_id,
        "task_id": task_id,
        "job_id": job_id,
        "combination_index": _safe_int(combination.get("index")),
        "feature": combination.get("feature"),
        "parameters_json": json.dumps(parameters or {}, ensure_ascii=False, sort_keys=True),
        "metric_sharpe_ratio": _safe_float(metrics_map.get("sharpe_ratio")),
        "metric_max_drawdown": _safe_float(metrics_map.get("max_drawdown")),
        "metric_total_return": _safe_float(metrics_map.get("total_return")),
        "metric_hit_rate": _safe_float(metrics_map.get("win_rate")),
        "metric_objective": _safe_float(metrics_map.get("objective")),
        "metric_score": _safe_float(combination_score),
        "completed_at": completed_at,
        "summary_best_sharpe": _safe_float(summary.get("best_sharpe")),
        "summary_best_max_drawdown": _safe_float(summary.get("best_max_drawdown")),
        "summary_successful_combinations": _safe_int(summary.get("successful_combinations")),
        "summary_tested_combinations": _safe_int(summary.get("tested_combinations")),
        "summary_best_score": _safe_float(summary.get("best_score")),
        "task_best_score": _safe_float(score),
    }

    horizon_stats = metrics_map.get("horizon_statistics")
    if isinstance(horizon_stats, Mapping):
        for horizon, stats in horizon_stats.items():
            if not isinstance(stats, Mapping):
                continue
            for metric_name, value in stats.items():
                column_name = f"{horizon}-{metric_name}"
                record[column_name] = _safe_float(value)

    return record


def _safe_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        v = float(value)
        if math.isnan(v) or not math.isfinite(v):
            return None
        return v
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_CHUNK_PATTERN = re.compile(r"^(?P<task>.+)\.chunk(?P<index>\d+)\.parquet$")


def _chunk_file_paths(
    plan_id: str, task_id: str, *, base_path: Path | str | None = None
) -> list[tuple[int, Path]]:
    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    plan_directory = target_root / plan_id
    if not plan_directory.exists():
        return []

    matches: list[tuple[int, Path]] = []
    for path in plan_directory.glob(f"{task_id}.chunk*.parquet"):
        match = _CHUNK_PATTERN.match(path.name)
        if not match:
            continue
        index_text = match.group("index")
        try:
            index = int(index_text)
        except ValueError:
            continue
        matches.append((index, path))

    matches.sort(key=lambda item: item[0])
    return matches


def _chunk_file_name(task_id: str, chunk_index: int) -> str:
    return f"{task_id}.chunk{chunk_index:05d}.parquet"


def _resolve_parquet_uri(parquet_uri: str | Path) -> Path:
    if isinstance(parquet_uri, Path):
        return parquet_uri
    parsed = urlparse(str(parquet_uri))
    if parsed.scheme in {"", "file"}:
        if parsed.scheme == "file":
            return Path(unquote(parsed.path))
        return Path(parsed.path or parsed.geturl())
    raise ValueError(f"unsupported parquet URI scheme: {parsed.scheme}")
