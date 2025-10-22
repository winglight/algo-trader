"""Persistence helpers for optimizer task combinations."""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
import math

try:  # pragma: no cover - optional dependency guard
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # pragma: no cover - pyarrow not installed
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

__all__ = [
    "OPTIMIZER_DATA_ROOT",
    "delete_plan_data",
    "delete_task_data",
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
) -> Path | None:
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
    """

    if not is_pyarrow_available():
        _LOGGER.debug(
            "Skipping combination persistence for plan %s task %s because pyarrow is not available.",
            plan_id,
            task_id,
        )
        return None

    combination_entries = _resolve_combinations(result, combinations)
    if not combination_entries:
        _LOGGER.debug(
            "No combination entries provided for plan %s task %s; nothing to persist.",
            plan_id,
            task_id,
        )
        return None

    summary_map = dict(summary or {})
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
    target_root = Path(base_path) if base_path is not None else OPTIMIZER_DATA_ROOT
    target_directory = target_root / plan_id
    target_directory.mkdir(parents=True, exist_ok=True)
    target_path = target_directory / f"{task_id}.parquet"
    pq.write_table(table, target_path)  # type: ignore[union-attr]
    return target_path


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

    if plan_directory.is_dir():
        try:
            next(plan_directory.iterdir())
        except StopIteration:
            with contextlib.suppress(OSError):
                plan_directory.rmdir()


def _resolve_combinations(
    result: Mapping[str, Any] | None,
    combinations: Sequence[Mapping[str, Any]] | None,
) -> Sequence[Mapping[str, Any]]:
    if combinations:
        return list(combinations)
    if not isinstance(result, Mapping):
        return []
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
