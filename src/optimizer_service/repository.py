"""Persistence helpers for optimizer jobs."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4
import math

from database import BaseRepository
from .models import (
    OptimizerJobEntity,
    OptimizerJobRequest,
    OptimizerJobResult,
    OptimizerJobSnapshot,
    OptimizerJobStatus,
    OptimizerParameterSpace,
)

__all__ = ["OptimizerJobRepository", "OPTIMIZER_JOBS_SCHEMA"]


OPTIMIZER_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimizer_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    optimizer_plan_id VARCHAR(191) NOT NULL,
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


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite numbers (NaN/Inf) with None for JSON validity."""
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [ _sanitize_json(v) for v in obj ]
    if isinstance(obj, float):
        if math.isnan(obj) or not math.isfinite(obj):
            return None
        return obj
    # Numbers and other primitives are fine
    return obj


def _serialize_metadata(metadata: Mapping[str, Any]) -> str:
    payload = _sanitize_json(dict(metadata or {}))
    return json.dumps(payload, allow_nan=False)


def _serialize_parameter_space(parameter_space: OptimizerParameterSpace) -> str:
    return json.dumps(parameter_space.as_dict(), allow_nan=False)


def _serialize_result(result: OptimizerJobResult | None) -> str | None:
    if result is None:
        return None
    payload = {
        "best_parameters": dict(result.best_parameters),
        "metrics": dict(result.metrics),
        "samples": result.samples,
        "completed_at": _serialize_datetime(result.completed_at),
    }
    payload = _sanitize_json(payload)
    return json.dumps(payload, allow_nan=False)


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

    async def create(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        legacy_job_id = record.legacy_job_id or str(uuid4())
        metadata = dict(record.metadata)
        metadata.setdefault("legacy_job_id", legacy_job_id)
        sql = (
            "INSERT INTO optimizer_jobs (optimizer_plan_id, objective, status, progress, "
            "metadata, parameter_space, result_payload, error, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        result = await self.execute(
            sql,
            [
                record.plan_id,
                record.objective,
                record.status.value,
                float(record.progress),
                _serialize_metadata(metadata),
                _serialize_parameter_space(record.parameter_space),
                _serialize_result(record.result),
                record.error,
                _serialize_datetime(record.created_at),
                _serialize_datetime(record.updated_at),
            ],
        )
        inserted_id = getattr(result, "lastrowid", None)
        if not inserted_id:
            primary_key = getattr(result, "inserted_primary_key", None)
            if primary_key:
                inserted_id = primary_key[0]
        refreshed = await self.get(inserted_id)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Optimizer job {legacy_job_id} was not persisted")
        return refreshed

    async def update(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        if record.id is None:
            raise ValueError("Optimizer job missing primary key for update")
        metadata = dict(record.metadata)
        if record.legacy_job_id is not None:
            metadata.setdefault("legacy_job_id", record.legacy_job_id)
        parameters = [
            record.plan_id,
            record.objective,
            record.status.value,
            float(record.progress),
            _serialize_metadata(metadata),
            _serialize_parameter_space(record.parameter_space),
            _serialize_result(record.result),
            record.error,
            _serialize_datetime(record.updated_at),
        ]
        try:
            target_identifier = int(record.id)
        except (TypeError, ValueError) as exc:  # pragma: no cover - invalid state guard
            raise ValueError("Optimizer job missing valid numeric identifier") from exc
        sql = (
            "UPDATE optimizer_jobs SET "
            "optimizer_plan_id = ?, "
            "objective = ?, "
            "status = ?, "
            "progress = ?, "
            "metadata = ?, "
            "parameter_space = ?, "
            "result_payload = ?, "
            "error = ?, "
            "updated_at = ? "
            "WHERE id = ?"
        )
        await self.execute(sql, [*parameters, target_identifier])
        refreshed = await self.get(target_identifier)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError("Optimizer job missing after update")
        refreshed.created_at = record.created_at
        return refreshed

    async def get(self, job_id: int | str | None) -> OptimizerJobEntity | None:
        if job_id is None:
            return None
        try:
            identifier = int(job_id)
        except (TypeError, ValueError):
            return None
        row = await self.fetch_one(
            "SELECT * FROM optimizer_jobs WHERE id = ?", (identifier,)
        )
        if row is None:
            return None
        return self._from_row(row)

    async def list_jobs(self) -> list[OptimizerJobEntity]:
        rows = await self.fetch_all(
            "SELECT * FROM optimizer_jobs ORDER BY created_at ASC",
        )
        return [self._from_row(row) for row in rows]

    async def delete(self, job_id: int | str) -> bool:
        """Remove a persisted optimizer job by its primary key."""

        try:
            identifier = int(job_id)
        except (TypeError, ValueError):
            try:
                identifier = int(str(job_id).strip())
            except (TypeError, ValueError):
                return False
        result = await self.execute(
            "DELETE FROM optimizer_jobs WHERE id = ?",
            (identifier,),
        )
        try:
            rowcount = int(getattr(result, "rowcount", 0))
        except (TypeError, ValueError):
            rowcount = 0
        return rowcount > 0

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
        identifier_value = str(identifier_raw) if identifier_raw is not None else None
        metadata = _deserialize_metadata(row_map.get("metadata"))
        legacy_job_id_raw = metadata.get("legacy_job_id")
        legacy_job_id = str(legacy_job_id_raw) if legacy_job_id_raw is not None else None
        strategy_raw = row_map.get("strategy_id")
        if not strategy_raw:
            strategy_candidate = metadata.get("strategy_id") or metadata.get("strategy")
        else:
            strategy_candidate = strategy_raw
        strategy_id = str(strategy_candidate or "unknown-strategy")
        job_identifier = identifier_value or legacy_job_id or ""
        entity = OptimizerJobEntity(
            id=identifier_value,
            plan_id=str(row_map.get("optimizer_plan_id")),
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
