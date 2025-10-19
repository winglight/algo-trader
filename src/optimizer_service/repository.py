"""Persistence helpers for optimizer jobs."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Mapping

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
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    job_id VARCHAR(191) NULL,
    plan_id VARCHAR(191) NULL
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


def _deserialize_result(raw: Any, *, job_id: str) -> OptimizerJobResult | None:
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
        best_parameters=dict(best_parameters),
        metrics=dict(metrics),
        samples=samples_int,
        completed_at=completed_at,
        job_id=str(job_id),
    )


class OptimizerJobRepository(BaseRepository):
    """Data access helper for optimizer job persistence."""

    async def create(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        job_identifier = str(record.id)
        plan_reference = record.plan_id
        payload = [
            job_identifier,
            plan_reference,
            record.objective,
            record.status.value,
            float(record.progress),
            _serialize_metadata(record.metadata),
            _serialize_parameter_space(record.parameter_space),
            _serialize_result(record.result),
            record.error,
            _serialize_datetime(record.created_at),
            _serialize_datetime(record.updated_at),
            record.job_id,
            record.plan_id,
        ]
        sql = (
            "INSERT INTO optimizer_jobs "
            "(id, optimizer_plan_id, objective, status, progress, metadata, parameter_space, "
            "result_payload, error, created_at, updated_at, job_id, plan_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        try:
            await self.execute(sql, payload)
        except Exception:
            legacy_sql = (
                "INSERT INTO optimizer_jobs (job_id, plan_id, objective, status, progress, "
                "metadata, parameter_space, result_payload, error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            legacy_payload = [
                record.job_id or job_identifier,
                record.plan_id,
                record.objective,
                record.status.value,
                float(record.progress),
                _serialize_metadata(record.metadata),
                _serialize_parameter_space(record.parameter_space),
                _serialize_result(record.result),
                record.error,
                _serialize_datetime(record.created_at),
                _serialize_datetime(record.updated_at),
            ]
            await self.execute(legacy_sql, legacy_payload)
        refreshed = await self.get(job_identifier)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Optimizer job {job_identifier} was not persisted")
        return refreshed

    async def update(self, record: OptimizerJobEntity) -> OptimizerJobEntity:
        params = [
            record.plan_id,
            record.objective,
            record.status.value,
            float(record.progress),
            _serialize_metadata(record.metadata),
            _serialize_parameter_space(record.parameter_space),
            _serialize_result(record.result),
            record.error,
            _serialize_datetime(record.updated_at),
            record.job_id,
            record.plan_id,
            record.id,
        ]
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
            "updated_at = ?, "
            "job_id = ?, "
            "plan_id = ? "
            "WHERE id = ?"
        )
        try:
            await self.execute(sql, params)
        except Exception:
            legacy_sql = (
                "UPDATE optimizer_jobs SET "
                "plan_id = ?, "
                "objective = ?, "
                "status = ?, "
                "progress = ?, "
                "metadata = ?, "
                "parameter_space = ?, "
                "result_payload = ?, "
                "error = ?, "
                "updated_at = ? "
                "WHERE job_id = ?"
            )
            legacy_params = [
                record.plan_id,
                record.objective,
                record.status.value,
                float(record.progress),
                _serialize_metadata(record.metadata),
                _serialize_parameter_space(record.parameter_space),
                _serialize_result(record.result),
                record.error,
                _serialize_datetime(record.updated_at),
                record.job_id or record.id,
            ]
            await self.execute(legacy_sql, legacy_params)
        refreshed = await self.get(record.id)
        if refreshed is None:  # pragma: no cover - defensive
            raise RuntimeError(f"Optimizer job {record.id} missing after update")
        refreshed.created_at = record.created_at
        if record.db_id is not None and refreshed.db_id is None:
            refreshed.db_id = record.db_id
        return refreshed

    async def get(self, job_id: str) -> OptimizerJobEntity | None:
        row = await self.fetch_one("SELECT * FROM optimizer_jobs WHERE id = ?", (job_id,))
        if row is None:
            row = await self.fetch_one(
                "SELECT * FROM optimizer_jobs WHERE job_id = ?",
                (job_id,),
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
        legacy_job_id = row_map.get("job_id")
        raw_identifier = row_map.get("id")
        has_string_id = isinstance(raw_identifier, str) and raw_identifier.strip() != ""
        has_new_schema = "optimizer_plan_id" in row_map or has_string_id
        if has_new_schema and raw_identifier not in (None, ""):
            identifier = raw_identifier
        else:
            identifier = legacy_job_id or raw_identifier
        if identifier is None:
            raise ValueError("optimizer job row missing identifier")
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
        db_id: int | None = None
        db_id_raw = row_map.get("id")
        try:
            db_id = int(db_id_raw)
        except (TypeError, ValueError):
            try:
                db_id = int(row_map.get("pk"))
            except (TypeError, ValueError):
                db_id = None
        metadata = _deserialize_metadata(row_map.get("metadata"))
        strategy_raw = row_map.get("strategy_id")
        if not strategy_raw:
            strategy_candidate = metadata.get("strategy_id") or metadata.get("strategy")
        else:
            strategy_candidate = strategy_raw
        strategy_id = str(strategy_candidate or "unknown-strategy")
        plan_raw = row_map.get("optimizer_plan_id")
        if plan_raw is None:
            plan_raw = row_map.get("plan_id")
        legacy_job_id = legacy_job_id if legacy_job_id not in (None, "") else None
        entity = OptimizerJobEntity(
            id=str(identifier),
            plan_id=str(plan_raw) if plan_raw is not None else None,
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
                job_id=str(identifier),
            ),
            error=row_map.get("error") or None,
            db_id=db_id,
            job_id=str(legacy_job_id) if legacy_job_id is not None else None,
        )
        return entity

    async def backfill_optimizer_plan_ids(self) -> None:
        """Populate ``optimizer_plan_id`` from legacy ``plan_id`` values when present."""

        try:
            result = await self.execute(
                "UPDATE optimizer_jobs SET optimizer_plan_id = plan_id "
                "WHERE optimizer_plan_id IS NULL AND plan_id IS NOT NULL",
                commit=True,
            )
        except Exception:  # pragma: no cover - best effort
            LOGGER.debug("Optimizer jobs table missing optimizer_plan_id column")
            return
        updated = getattr(result, "rowcount", None)
        if updated:
            LOGGER.info(
                "Backfilled optimizer_plan_id for %s optimizer jobs from legacy column",
                updated,
            )
