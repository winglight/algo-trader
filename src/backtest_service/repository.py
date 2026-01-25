"""Database access helpers for backtest runs."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Mapping

try:  # pragma: no cover - optional SQLAlchemy dependency
    from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError
except Exception:  # pragma: no cover - executed when SQLAlchemy is absent
    SQLAlchemyIntegrityError = None  # type: ignore[assignment]

from ..database.repository import BaseRepository
from ..database.settings import RetryPolicy
from .exceptions import RunConflictError
from .models import RunRecord
from .state import RunStatus

LOGGER = logging.getLogger(__name__)

__all__ = ["RunRepository"]


def _parse_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(value)
    except ValueError:  # pragma: no cover - defensive branch for malformed data
        return datetime.now(timezone.utc)


def _is_integrity_error(exc: Exception) -> bool:
	if SQLAlchemyIntegrityError is not None and isinstance(exc, SQLAlchemyIntegrityError):
		return True
	return False


class RunRepository(BaseRepository):
    """CRUD helpers for the ``runs`` and ``run_configs`` tables."""

    def __init__(self, session_factory, retry_policy: RetryPolicy | None = None) -> None:
        super().__init__(session_factory, retry_policy=retry_policy)

    async def create(self, record: RunRecord) -> RunRecord:
        payload = json.dumps(record.config, separators=(",", ":"), sort_keys=True)
        created_at = record.created_at.isoformat()
        updated_at = record.updated_at.isoformat()

        try:
            async with self.session_factory() as session:
                await session.execute(
                    """
                    INSERT INTO runs (
                        run_id, status, strategy_id, strategy_version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.run_id,
                        record.status.value,
                        record.strategy_id,
                        record.strategy_version,
                        created_at,
                        updated_at,
                    ),
                )
                await session.execute(
                    """
                    INSERT INTO run_configs (
                        run_id, payload, created_at, updated_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        record.run_id,
                        payload,
                        created_at,
                        updated_at,
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            if _is_integrity_error(exc):
                raise RunConflictError("run already exists") from exc
            raise

        stored = await self.fetch(record.run_id)
        if stored is None:  # pragma: no cover - defensive
            raise RuntimeError("Failed to persist backtest run")
        return stored

    async def fetch(self, run_id: str) -> RunRecord | None:
        row = await self.fetch_one(
            """
            SELECT
                r.run_id,
                r.status,
                r.strategy_id,
                r.strategy_version,
                r.created_at,
                r.updated_at,
                c.payload
            FROM runs AS r
            LEFT JOIN run_configs AS c ON c.run_id = r.run_id
            WHERE r.run_id = ?
            """,
            (run_id,),
        )
        if not row:
            return None
        return self._row_to_record(row)

    async def list(self, *, limit: int = 50) -> list[RunRecord]:
        rows = await self.fetch_all(
            """
            SELECT
                r.run_id,
                r.status,
                r.strategy_id,
                r.strategy_version,
                r.created_at,
                r.updated_at,
                c.payload
            FROM runs AS r
            LEFT JOIN run_configs AS c ON c.run_id = r.run_id
            ORDER BY r.created_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [self._row_to_record(row) for row in rows]

    async def update_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        updated_at: datetime | None = None,
    ) -> RunRecord | None:
        timestamp = (updated_at or datetime.now(timezone.utc)).isoformat()
        result = await self.execute(
            "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
            (status.value, timestamp, run_id),
        )
        rowcount = getattr(result, "rowcount", None)
        if rowcount is not None and rowcount <= 0:
            return None
        return await self.fetch(run_id)

    async def delete(self, run_id: str) -> bool:
        async with self.session_factory() as session:
            # Delete config first (if not cascading)
            await session.execute("DELETE FROM run_configs WHERE run_id = ?", (run_id,))
            result = await session.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            rowcount = getattr(result, "rowcount", 0)
            return rowcount > 0

    def _row_to_record(self, row: Mapping[str, object]) -> RunRecord:
        payload_raw = row.get("payload")
        config: dict[str, object]
        if isinstance(payload_raw, str):
            try:
                decoded = json.loads(payload_raw)
            except json.JSONDecodeError:  # pragma: no cover - defensive
                LOGGER.warning("Failed to decode run config for %s", row.get("run_id"))
                decoded = {}
            config = decoded if isinstance(decoded, dict) else {}
        elif isinstance(payload_raw, Mapping):
            config = dict(payload_raw)
        else:
            config = {}

        return RunRecord(
            run_id=str(row["run_id"]),
            status=RunStatus(str(row["status"])),
            strategy_id=str(row["strategy_id"]),
            strategy_version=(
                None
                if row.get("strategy_version") in {None, ""}
                else str(row.get("strategy_version"))
            ),
            created_at=_parse_datetime(str(row.get("created_at"))),
            updated_at=_parse_datetime(str(row.get("updated_at"))),
            config=config,
        )
