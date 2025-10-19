"""Persistence helpers for optimizer jobs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
import logging
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ..database import BaseRepository
from .models import (
    OptimizerJobEntity,
    OptimizerJobResult,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)

__all__ = ["OptimizerJobRepository", "OPTIMIZER_JOBS_SCHEMA"]


LOGGER = logging.getLogger(__name__)


OPTIMIZER_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimizer_jobs (
    id VARCHAR(191) PRIMARY KEY,
    optimizer_plan_id VARCHAR(191) NULL,
    objective VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    progress DOUBLE NOT NULL DEFAULT 0,
    metadata JSON NULL,
    parameter_space JSON NULL,
    result_payload JSON NULL,
    error TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


def _serialize_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        dt = value.replace(tzinfo=timezone.utc)
    else:
        dt = value.astimezone(timezone.utc)
    return dt.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _deserialize_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if value in (None, "", b""):
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _serialize_metadata(metadata: Mapping[str, Any]) -> str:
    return json.dumps(dict(metadata or {}))


def _serialize_parameter_space(parameter_space: OptimizerParameterSpace) -> str:
    return json.dumps(parameter_space.as_dict())


def _serialize_result(result: OptimizerJobResult | None) -> str | None:
    if result is None:
        return None
    payload = {
        "best_parameters": dict(result.best_parameters),
        "metrics": dict(result.metrics),
        "samples": result.samples,
        "completed_at": _serialize_datetime(result.completed_at),
    }
    return json.dumps(payload)


def _deserialize_metadata(raw: Any) -> Mapping[str, Any]:
    if raw in (None, "", b""):
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        data = json.loads(raw)
        if isinstance(data, Mapping):
            return dict(data)
    except (TypeError, json.JSONDecodeError):
        return {}
    return {}


def _deserialize_parameter_space(raw: Any) -> OptimizerParameterSpace:
    if raw in (None, "", b""):
        return OptimizerParameterSpace()
    if isinstance(raw, Mapping):
        payload = raw
    else:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            payload = {}
    if not isinstance(payload, Mapping):
        payload = {}
    return OptimizerParameterSpace.from_raw(payload)


def _deserialize_result(
    raw: Any,
    *,
    job_id: str,
    legacy_job_id: str | None,
) -> OptimizerJobResult | None:
    if raw in (None, "", b""):
        return None
    if isinstance(raw, Mapping):
        payload = raw
    else:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, Mapping):
            return None
    best_parameters = payload.get("best_parameters") or {}
    if not isinstance(best_parameters, Mapping):
        best_parameters = {}
    metrics = payload.get("metrics") or {}
    if not isinstance(metrics, Mapping):
        metrics = {}
    samples = payload.get("samples")
    try:
        samples_int = int(samples)
    except (TypeError, ValueError):
        samples_int = 0
    completed_at_raw = payload.get("completed_at")
    completed_at = _deserialize_datetime(completed_at_raw)
    return OptimizerJobResult(
        id=str(job_id),
        legacy_job_id=legacy_job_id,
        best_parameters=dict(best_parameters),
        metrics=dict(metrics),
        samples=samples_int,
        completed_at=completed_at,
    )


class OptimizerJobRepository(BaseRepository):
    """Data access helper for optimizer job persistence."""

    def __init__(self, session_factory, retry_policy=None) -> None:  # type: ignore[override]
        super().__init__(session_factory, retry_policy=retry_policy)
        self._table_columns: set[str] | None = None
        self._backfill_checked = False

    async def _get_columns(self) -> set[str]:
        if self._table_columns is None:
            rows = await self.fetch_all("PRAGMA table_info(optimizer_jobs)")
            columns = {
                str(row.get("name"))
                for row in rows
                if isinstance(row, Mapping) and row.get("name")
            }
            self._table_columns = columns
            await self._maybe_backfill_plan_ids(columns)
        return self._table_columns

    async def _maybe_backfill_plan_ids(self, columns: set[str]) -> None:
        if self._backfill_checked:
            return
        self._backfill_checked = True
        if "optimizer_plan_id" not in columns or "plan_id" not in columns:
            return
        rows = await self.fetch_all(
            "SELECT id, job_id, plan_id, optimizer_plan_id "
            "FROM optimizer_jobs WHERE (optimizer_plan_id IS NULL OR optimizer_plan_id = '') "
            "AND plan_id IS NOT NULL AND plan_id <> ''"
        )
        if not rows:
            return
        for row in rows:
            plan_value = row.get("plan_id") if isinstance(row, Mapping) else None
            if not plan_value:
                continue
            identifier = row.get("id") if isinstance(row, Mapping) else None
            legacy_identifier = row.get("job_id") if isinstance(row, Mapping) else None
            target_value: Sequence[Any] | None = None
            if identifier:
                target_value = (str(identifier),)
                where_clause = "id = ?"
            elif legacy_identifier:
                target_value = (str(legacy_identifier),)
                where_clause = "job_id = ?"
            else:
                LOGGER.warning(
                    "Unable to backfill optimizer_plan_id for row without identifier: %s",
                    row,
                )
                continue
            await self.execute(
                f"UPDATE optimizer_jobs SET optimizer_plan_id = ? WHERE {where_clause}",
                [str(plan_value), *target_value],
            )

    async def create(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        columns = await self._get_columns()
        canonical_id = str(record.id or record.legacy_job_id or uuid4())
        record.id = canonical_id
        legacy_job_id = record.legacy_job_id or canonical_id
        plan_identifier = record.optimizer_plan_id or record.plan_id
        serialized_metadata = _serialize_metadata(record.metadata)
        serialized_space = _serialize_parameter_space(record.parameter_space)
        serialized_result = _serialize_result(record.result)
        created_at = _serialize_datetime(record.created_at)
        updated_at = _serialize_datetime(record.updated_at)

        column_names: list[str] = []
        values: list[Any] = []

        def include(column: str, value: Any) -> None:
            if column in columns:
                column_names.append(column)
                values.append(value)

        include("id", canonical_id)
        include("job_id", legacy_job_id)
        include("optimizer_plan_id", plan_identifier)
        include("plan_id", plan_identifier)
        include("objective", record.objective)
        include("status", record.status.value)
        include("progress", float(record.progress))
        include("metadata", serialized_metadata)
        include("parameter_space", serialized_space)
        include("result_payload", serialized_result)
        include("error", record.error)
        include("created_at", created_at)
        include("updated_at", updated_at)

        if not column_names:  # pragma: no cover - defensive
            raise RuntimeError("optimizer_jobs table has no recognised columns")

        placeholders = ", ".join(["?"] * len(column_names))
        sql = (
            f"INSERT INTO optimizer_jobs ({', '.join(column_names)}) "
            f"VALUES ({placeholders})"
        )
        await self.execute(sql, values)

        refreshed = await self.get(canonical_id)
        if refreshed is None and "job_id" in columns:
            refreshed = await self.get(legacy_job_id)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Optimizer job {canonical_id} was not persisted")
        if refreshed.legacy_job_id is None and record.legacy_job_id:
            refreshed.legacy_job_id = record.legacy_job_id
        return refreshed

    async def update(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        columns = await self._get_columns()
        plan_identifier = record.optimizer_plan_id or record.plan_id

        assignments: list[str] = []
        values: list[Any] = []

        def set_column(column: str, value: Any) -> None:
            if column in columns:
                assignments.append(f"{column} = ?")
                values.append(value)

        set_column("optimizer_plan_id", plan_identifier)
        set_column("plan_id", plan_identifier)
        set_column("objective", record.objective)
        set_column("status", record.status.value)
        set_column("progress", float(record.progress))
        set_column("metadata", _serialize_metadata(record.metadata))
        set_column("parameter_space", _serialize_parameter_space(record.parameter_space))
        set_column("result_payload", _serialize_result(record.result))
        set_column("error", record.error)
        set_column("updated_at", _serialize_datetime(record.updated_at))

        if not assignments:  # pragma: no cover - defensive
            return record

        target_identifier: str | None = record.id or None
        legacy_identifier: str | None = record.legacy_job_id or None
        where_clause: str | None = None
        identifier_value: Any | None = None

        if target_identifier and "id" in columns:
            where_clause = "id = ?"
            identifier_value = target_identifier
        elif legacy_identifier and "job_id" in columns:
            where_clause = "job_id = ?"
            identifier_value = legacy_identifier
        elif target_identifier and "job_id" in columns:
            where_clause = "job_id = ?"
            identifier_value = target_identifier

        if where_clause is None:  # pragma: no cover - invalid state guard
            raise ValueError("Optimizer job missing identifier for update")

        sql = f"UPDATE optimizer_jobs SET {', '.join(assignments)} WHERE {where_clause}"
        await self.execute(sql, [*values, identifier_value])

        lookup_key = target_identifier or legacy_identifier
        if lookup_key is None:
            lookup_key = identifier_value
        refreshed = await self.get(str(lookup_key))
        if refreshed is None and legacy_identifier is not None:
            refreshed = await self.get(legacy_identifier)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError("Optimizer job missing after update")
        refreshed.created_at = record.created_at
        if refreshed.legacy_job_id is None and record.legacy_job_id:
            refreshed.legacy_job_id = record.legacy_job_id
        return refreshed

    async def get(self, job_id: str) -> OptimizerJobEntity | None:
        columns = await self._get_columns()
        row: Mapping[str, Any] | None = None
        if "id" in columns:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_jobs WHERE id = ?", (job_id,)
            )
            if row is None:
                try:
                    numeric = int(str(job_id))
                except (TypeError, ValueError):
                    numeric = None
                if numeric is not None:
                    row = await self.fetch_one(
                        "SELECT * FROM optimizer_jobs WHERE id = ?", (numeric,)
                    )
        if row is None and "job_id" in columns:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_jobs WHERE job_id = ?", (job_id,)
            )
        if row is None:
            return None
        return self._from_row(row)

    async def list_jobs(self) -> list[OptimizerJobEntity]:
        rows = await self.fetch_all(
            "SELECT * FROM optimizer_jobs ORDER BY created_at ASC",
        )
        return [self._from_row(row) for row in rows]

    def _from_row(self, row: Mapping[str, Any]) -> OptimizerJobEntity:
        row_map = dict(row)
        status_raw = row_map.get("status")
        try:
            status = OptimizerJobStatus(str(status_raw))
        except ValueError:
            status = OptimizerJobStatus.PENDING
        progress_raw = row_map.get("progress")
        try:
            progress = float(progress_raw)
        except (TypeError, ValueError):
            progress = 0.0
        identifier_raw = row_map.get("id")
        legacy_job_id_raw = row_map.get("job_id")
        identifier_value = ""
        if identifier_raw not in (None, ""):
            identifier_value = str(identifier_raw)
        elif legacy_job_id_raw not in (None, ""):
            identifier_value = str(legacy_job_id_raw)
        legacy_job_id = (
            str(legacy_job_id_raw) if legacy_job_id_raw not in (None, "") else None
        )
        optimizer_plan_raw = row_map.get("optimizer_plan_id")
        plan_identifier: str | None
        if optimizer_plan_raw not in (None, ""):
            plan_identifier = str(optimizer_plan_raw)
        else:
            plan_identifier = None
        legacy_plan_raw = row_map.get("plan_id")
        plan_fallback = (
            str(legacy_plan_raw) if legacy_plan_raw not in (None, "") else None
        )
        if plan_identifier is None:
            plan_identifier = plan_fallback
        metadata = _deserialize_metadata(row_map.get("metadata"))
        strategy_raw = row_map.get("strategy_id")
        if not strategy_raw:
            strategy_candidate = metadata.get("strategy_id") or metadata.get("strategy")
        else:
            strategy_candidate = strategy_raw
        strategy_id = str(strategy_candidate or "unknown-strategy")
        job_identifier = identifier_value or legacy_job_id or ""
        entity = OptimizerJobEntity(
            id=str(job_identifier),
            optimizer_plan_id=plan_identifier,
            plan_id=plan_fallback,
            strategy_id=strategy_id,
            objective=str(row_map.get("objective")),
            parameter_space=_deserialize_parameter_space(row_map.get("parameter_space")),
            metadata=metadata,
            status=status,
            progress=progress,
            created_at=_deserialize_datetime(row_map.get("created_at")),
            updated_at=_deserialize_datetime(row_map.get("updated_at")),
            result=_deserialize_result(
                row_map.get("result_payload"),
                job_id=job_identifier,
                legacy_job_id=legacy_job_id,
            ),
            error=row_map.get("error") or None,
            legacy_job_id=legacy_job_id,
        )
        return entity
