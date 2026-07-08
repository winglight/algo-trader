"""MariaDB repository for Strategy Studio simulations."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Mapping, Sequence

from src.database.repository import BaseRepository

from .simulation_schemas import (
    StudioSimulationLogEntry,
    StudioSimulationReportResponse,
    StudioSimulationRunCreateRequest,
    StudioSimulationRunSummary,
    StudioSimulationStageResult,
)

_RUNS = "studio_simulation_runs"
_LOGS = "studio_simulation_logs"
_STAGES = "studio_simulation_stages"
_REPORTS = "studio_simulation_reports"
_SIGNALS = "studio_simulation_signal_events"
_RISK_EVENTS = "studio_simulation_risk_events"
_EXIT_EVENTS = "studio_simulation_exit_events"
_ORDER_EVENTS = "studio_simulation_order_events"
_AI_EVALUATIONS = "studio_simulation_ai_evaluations"
_INTERRUPTED_STATUS_MESSAGE = "Simulation interrupted by Strategy Studio service restart."
_INTERRUPTED_ERROR_MESSAGE = (
    "Simulation worker was interrupted before completion. "
    "Rerun the simulation to start a fresh isolated worker."
)


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return default
    return default


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        text = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


class StudioSimulationRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_RUNS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                workflow_id VARCHAR(191) NOT NULL,
                workflow_version INT NULL,
                strategy_name VARCHAR(255) NOT NULL,
                template_id VARCHAR(191) NOT NULL,
                symbols_json LONGTEXT NOT NULL,
                timeframe VARCHAR(64) NOT NULL,
                timeframes_json LONGTEXT NOT NULL,
                start_time DATETIME NOT NULL,
                end_time DATETIME NOT NULL,
                request_json LONGTEXT NOT NULL,
                status VARCHAR(64) NOT NULL,
                progress DOUBLE NOT NULL DEFAULT 0,
                status_message TEXT NULL,
                verdict VARCHAR(64) NULL,
                confidence_score DOUBLE NULL,
                error_message TEXT NULL,
                created_at DATETIME NOT NULL,
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_simulation_runs_run_id UNIQUE KEY (run_id),
                KEY idx_studio_simulation_runs_workflow (workflow_id),
                KEY idx_studio_simulation_runs_status (status),
                KEY idx_studio_simulation_runs_created_at (created_at)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_LOGS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                log_id VARCHAR(191) NOT NULL,
                run_id VARCHAR(191) NOT NULL,
                timestamp DATETIME NOT NULL,
                level VARCHAR(32) NOT NULL,
                message TEXT NOT NULL,
                context_json LONGTEXT NOT NULL,
                CONSTRAINT uq_studio_simulation_logs_log_id UNIQUE KEY (log_id),
                KEY idx_studio_simulation_logs_run_id (run_id),
                KEY idx_studio_simulation_logs_timestamp (timestamp)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_STAGES} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                stage_id VARCHAR(191) NOT NULL,
                status VARCHAR(64) NOT NULL,
                progress DOUBLE NOT NULL DEFAULT 0,
                summary_json LONGTEXT NOT NULL,
                diagnostics_json LONGTEXT NOT NULL,
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_simulation_stage UNIQUE KEY (run_id, stage_id),
                KEY idx_studio_simulation_stages_run_id (run_id)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_REPORTS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                verdict VARCHAR(64) NOT NULL,
                confidence_score DOUBLE NOT NULL,
                report_json LONGTEXT NOT NULL,
                generated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_simulation_reports_run_id UNIQUE KEY (run_id)
            )
            """
        )
        for table, event_id in (
            (_SIGNALS, "signal_id"),
            (_RISK_EVENTS, "event_id"),
            (_EXIT_EVENTS, "event_id"),
            (_ORDER_EVENTS, "event_id"),
        ):
            await self.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {table} (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    {event_id} VARCHAR(191) NOT NULL,
                    run_id VARCHAR(191) NOT NULL,
                    stage_id VARCHAR(191) NULL,
                    event_time DATETIME NULL,
                    symbol VARCHAR(64) NULL,
                    side VARCHAR(32) NULL,
                    payload_json LONGTEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    CONSTRAINT uq_{table}_{event_id} UNIQUE KEY ({event_id}),
                    KEY idx_{table}_run_id (run_id),
                    KEY idx_{table}_stage_id (stage_id),
                    KEY idx_{table}_event_time (event_time)
                )
                """
            )

    async def create_run(
        self,
        *,
        run_id: str,
        request: StudioSimulationRunCreateRequest,
        strategy_name: str,
        workflow_version: int | None,
        now: datetime,
    ) -> StudioSimulationRunSummary:
        await self.execute(
            f"""
            INSERT INTO {_RUNS}
                (run_id, workflow_id, workflow_version, strategy_name, template_id,
                 symbols_json, timeframe, timeframes_json, start_time, end_time, request_json,
                 status, progress, status_message, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                request.workflow_id,
                workflow_version,
                strategy_name,
                request.template.template_id,
                _json_dumps(request.symbols),
                request.timeframe,
                _json_dumps(request.timeframes),
                request.start_time,
                request.end_time,
                _json_dumps(request.model_dump(mode="json", by_alias=True)),
                "queued",
                0.0,
                "Simulation queued.",
                now,
                now,
            ),
        )
        return await self.get_run(run_id)  # type: ignore[return-value]

    async def list_runs(
        self,
        *,
        workflow_id: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[StudioSimulationRunSummary]:
        filters: list[str] = []
        params: list[Any] = []
        if workflow_id:
            filters.append("workflow_id = ?")
            params.append(workflow_id)
        if tenant_id:
            filters.append(
                "(JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.__cloudTenantId__')) = ? "
                "OR JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.cloudTenantId')) = ?)"
            )
            params.extend([tenant_id, tenant_id])
        if user_id:
            filters.append(
                "(JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.__cloudUserId__')) = ? "
                "OR JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.cloudUserId')) = ?)"
            )
            params.extend([user_id, user_id])
        where_sql = f" WHERE {' AND '.join(filters)}" if filters else ""
        rows = await self.fetch_all(
            f"SELECT * FROM {_RUNS}{where_sql} ORDER BY created_at DESC, id DESC",
            tuple(params),
        )
        return [self._run_from_row(row) for row in rows]

    async def get_run(self, run_id: str) -> StudioSimulationRunSummary | None:
        row = await self.fetch_one(f"SELECT * FROM {_RUNS} WHERE run_id = ?", (run_id,))
        return self._run_from_row(row) if row else None

    async def mark_interrupted_runs(self, *, now: datetime | None = None) -> int:
        timestamp = now or datetime.now(UTC)
        await self.execute(
            f"""
            UPDATE {_STAGES}
            SET status = ?, finished_at = ?, updated_at = ?
            WHERE status NOT IN ('completed', 'failed', 'cancelled')
              AND run_id IN (
                  SELECT run_id FROM {_RUNS}
                  WHERE status IN ('queued', 'running')
              )
            """,
            ("failed", timestamp, timestamp),
        )
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, status_message = ?, error_message = ?, finished_at = ?, updated_at = ?
            WHERE status IN ('queued', 'running')
            """,
            (
                "failed",
                _INTERRUPTED_STATUS_MESSAGE,
                _INTERRUPTED_ERROR_MESSAGE,
                timestamp,
                timestamp,
            ),
        )
        row = await self.fetch_one("SELECT ROW_COUNT() AS count")
        return int((row or {}).get("count") or 0)

    async def mark_run_failed(
        self,
        run_id: str,
        *,
        status_message: str,
        error_message: str,
        now: datetime | None = None,
    ) -> StudioSimulationRunSummary | None:
        timestamp = now or datetime.now(UTC)
        await self.execute(
            f"""
            UPDATE {_STAGES}
            SET status = ?, finished_at = ?, updated_at = ?
            WHERE run_id = ?
              AND status NOT IN ('completed', 'failed', 'cancelled')
            """,
            ("failed", timestamp, timestamp, run_id),
        )
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, status_message = ?, error_message = ?, finished_at = ?, updated_at = ?
            WHERE run_id = ?
              AND status IN ('queued', 'running')
            """,
            ("failed", status_message, error_message, timestamp, timestamp, run_id),
        )
        return await self.get_run(run_id)

    async def recover_interrupted_runs(self, *, now: datetime | None = None) -> list[str]:
        """Reset resumable simulation runs so a fresh worker can rerun them.

        Simulation workers are isolated subprocesses. If the Strategy Studio
        service restarts while a run is queued or running, the old worker is
        gone and partial artifacts are not reliable. The correct recovery is a
        clean replay of the same run id, preserving the original request and
        audit log.
        """
        timestamp = now or datetime.now(UTC)
        rows = await self.fetch_all(
            f"""
            SELECT run_id FROM {_RUNS}
            WHERE status IN ('queued', 'running')
               OR (status = 'failed' AND error_message = ?)
            ORDER BY created_at ASC, id ASC
            """,
            (_INTERRUPTED_ERROR_MESSAGE,),
        )
        run_ids = [str(row.get("run_id")) for row in rows if row.get("run_id")]
        for run_id in run_ids:
            for table in (_SIGNALS, _RISK_EVENTS, _EXIT_EVENTS, _ORDER_EVENTS, _STAGES, _REPORTS):
                await self.execute(f"DELETE FROM {table} WHERE run_id = ?", (run_id,))
            await self.execute(
                f"""
                UPDATE {_RUNS}
                SET status = ?, progress = ?, status_message = ?, verdict = NULL,
                    confidence_score = NULL, error_message = NULL, started_at = NULL,
                    finished_at = NULL, updated_at = ?
                WHERE run_id = ?
                """,
                (
                    "queued",
                    0.0,
                    "Simulation queued after Strategy Studio service restart.",
                    timestamp,
                    run_id,
                ),
            )
            await self.append_log(
                log_id=f"slog_recover_{run_id}_{int(timestamp.timestamp() * 1000)}",
                run_id=run_id,
                level="warning",
                message="Simulation requeued after Strategy Studio service restart",
                context={"reason": "service_restart", "previousStatus": "interrupted"},
            )
        return run_ids

    async def delete_run(self, run_id: str) -> bool:
        return bool(await self.delete_runs([run_id]))

    async def delete_runs(
        self,
        run_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> list[str]:
        normalized = [run_id for run_id in dict.fromkeys(str(item).strip() for item in run_ids if str(item).strip())]
        if not normalized:
            return []
        placeholders = ", ".join("?" for _ in normalized)
        scope_filters: list[str] = []
        scope_params: list[Any] = []
        if tenant_id:
            scope_filters.append(
                "(JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.__cloudTenantId__')) = ? "
                "OR JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.cloudTenantId')) = ?)"
            )
            scope_params.extend([tenant_id, tenant_id])
        if user_id:
            scope_filters.append(
                "(JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.__cloudUserId__')) = ? "
                "OR JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.workerContext.cloudUserId')) = ?)"
            )
            scope_params.extend([user_id, user_id])
        scope_sql = f" AND {' AND '.join(scope_filters)}" if scope_filters else ""
        existing_rows = await self.fetch_all(
            f"""
            SELECT run_id FROM {_RUNS}
            WHERE run_id IN ({placeholders}){scope_sql}
            ORDER BY FIELD(run_id, {placeholders})
            """,
            (*normalized, *scope_params, *normalized),
        )
        deleted = [str(row.get("run_id")) for row in existing_rows if row.get("run_id")]
        if not deleted:
            return []
        delete_placeholders = ", ".join("?" for _ in deleted)
        parameters = tuple(deleted)
        for table in (_SIGNALS, _RISK_EVENTS, _EXIT_EVENTS, _ORDER_EVENTS, _LOGS, _STAGES, _REPORTS, _AI_EVALUATIONS):
            await self.execute(f"DELETE FROM {table} WHERE run_id IN ({delete_placeholders})", parameters)
        await self.execute(f"DELETE FROM {_RUNS} WHERE run_id IN ({delete_placeholders})", parameters)
        return deleted

    async def get_request(self, run_id: str) -> StudioSimulationRunCreateRequest | None:
        row = await self.fetch_one(f"SELECT request_json FROM {_RUNS} WHERE run_id = ?", (run_id,))
        if not row:
            return None
        return StudioSimulationRunCreateRequest.model_validate(_json_loads(row.get("request_json"), {}))

    async def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        progress: float | None = None,
        status_message: str | None = None,
        verdict: str | None = None,
        confidence_score: float | None = None,
        error: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> StudioSimulationRunSummary:
        current = await self.get_run(run_id)
        if current is None:
            raise KeyError(run_id)
        now = datetime.now(UTC)
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, progress = ?, status_message = ?, verdict = ?, confidence_score = ?,
                error_message = ?, started_at = COALESCE(?, started_at), finished_at = COALESCE(?, finished_at),
                updated_at = ?
            WHERE run_id = ?
            """,
            (
                status or current.status,
                progress if progress is not None else current.progress,
                status_message if status_message is not None else current.status_message,
                verdict if verdict is not None else current.verdict,
                confidence_score if confidence_score is not None else current.confidence_score,
                error if error is not None else current.error,
                started_at,
                finished_at,
                now,
                run_id,
            ),
        )
        return await self.get_run(run_id)  # type: ignore[return-value]

    async def append_log(self, *, log_id: str, run_id: str, level: str, message: str, context: Mapping[str, Any]) -> None:
        await self.execute(
            f"""
            INSERT INTO {_LOGS} (log_id, run_id, timestamp, level, message, context_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (log_id, run_id, datetime.now(UTC), level, message, _json_dumps(dict(context))),
        )

    async def get_logs(self, run_id: str) -> list[StudioSimulationLogEntry]:
        rows = await self.fetch_all(f"SELECT * FROM {_LOGS} WHERE run_id = ? ORDER BY timestamp ASC, id ASC", (run_id,))
        return [
            StudioSimulationLogEntry(
                logId=str(row.get("log_id")),
                timestamp=_dt(row.get("timestamp")) or datetime.now(UTC),
                level=str(row.get("level") or "info"),
                message=str(row.get("message") or ""),
                context=_json_loads(row.get("context_json"), {}),
            )
            for row in rows
        ]

    async def save_stage(
        self,
        *,
        run_id: str,
        stage_id: str,
        status: str,
        progress: float,
        summary: Mapping[str, Any],
        diagnostics: Mapping[str, Any],
        started_at: datetime | None,
        finished_at: datetime | None,
    ) -> None:
        now = datetime.now(UTC)
        await self.execute(
            f"""
            INSERT INTO {_STAGES}
                (run_id, stage_id, status, progress, summary_json, diagnostics_json, started_at, finished_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status), progress = VALUES(progress), summary_json = VALUES(summary_json),
                diagnostics_json = VALUES(diagnostics_json), started_at = VALUES(started_at),
                finished_at = VALUES(finished_at), updated_at = VALUES(updated_at)
            """,
            (
                run_id,
                stage_id,
                status,
                progress,
                _json_dumps(dict(summary)),
                _json_dumps(dict(diagnostics)),
                started_at,
                finished_at,
                now,
            ),
        )

    async def get_stages(self, run_id: str) -> list[StudioSimulationStageResult]:
        rows = await self.fetch_all(f"SELECT * FROM {_STAGES} WHERE run_id = ? ORDER BY id ASC", (run_id,))
        return [
            StudioSimulationStageResult(
                stageId=str(row.get("stage_id")),
                status=str(row.get("status") or "completed"),
                progress=float(row.get("progress") or 0),
                summary=_json_loads(row.get("summary_json"), {}),
                diagnostics=_json_loads(row.get("diagnostics_json"), {}),
                startedAt=_dt(row.get("started_at")),
                finishedAt=_dt(row.get("finished_at")),
                updatedAt=_dt(row.get("updated_at")),
            )
            for row in rows
        ]

    async def append_signal_event(
        self,
        *,
        signal_id: str,
        run_id: str,
        stage_id: str | None,
        event_time: datetime | None,
        symbol: str | None,
        side: str | None,
        payload: Mapping[str, Any],
    ) -> None:
        await self._append_event(
            table=_SIGNALS,
            event_column="signal_id",
            event_id=signal_id,
            run_id=run_id,
            stage_id=stage_id,
            event_time=event_time,
            symbol=symbol,
            side=side,
            payload=payload,
        )

    async def append_signal_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> None:
        await self._append_events(
            table=_SIGNALS,
            event_column="signal_id",
            event_id_key="signal_id",
            events=events,
            progress_callback=progress_callback,
        )

    async def append_risk_event(
        self,
        *,
        event_id: str,
        run_id: str,
        stage_id: str | None,
        event_time: datetime | None,
        symbol: str | None,
        side: str | None,
        payload: Mapping[str, Any],
    ) -> None:
        await self._append_event(
            table=_RISK_EVENTS,
            event_column="event_id",
            event_id=event_id,
            run_id=run_id,
            stage_id=stage_id,
            event_time=event_time,
            symbol=symbol,
            side=side,
            payload=payload,
        )

    async def append_risk_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> None:
        await self._append_events(
            table=_RISK_EVENTS,
            event_column="event_id",
            event_id_key="event_id",
            events=events,
            progress_callback=progress_callback,
        )

    async def append_exit_event(
        self,
        *,
        event_id: str,
        run_id: str,
        stage_id: str | None,
        event_time: datetime | None,
        symbol: str | None,
        side: str | None,
        payload: Mapping[str, Any],
    ) -> None:
        await self._append_event(
            table=_EXIT_EVENTS,
            event_column="event_id",
            event_id=event_id,
            run_id=run_id,
            stage_id=stage_id,
            event_time=event_time,
            symbol=symbol,
            side=side,
            payload=payload,
        )

    async def append_exit_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> None:
        await self._append_events(
            table=_EXIT_EVENTS,
            event_column="event_id",
            event_id_key="event_id",
            events=events,
            progress_callback=progress_callback,
        )

    async def append_order_event(
        self,
        *,
        event_id: str,
        run_id: str,
        stage_id: str | None,
        event_time: datetime | None,
        symbol: str | None,
        side: str | None,
        payload: Mapping[str, Any],
    ) -> None:
        await self._append_event(
            table=_ORDER_EVENTS,
            event_column="event_id",
            event_id=event_id,
            run_id=run_id,
            stage_id=stage_id,
            event_time=event_time,
            symbol=symbol,
            side=side,
            payload=payload,
        )

    async def append_order_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> None:
        await self._append_events(
            table=_ORDER_EVENTS,
            event_column="event_id",
            event_id_key="event_id",
            events=events,
            progress_callback=progress_callback,
        )

    async def _append_event(
        self,
        *,
        table: str,
        event_column: str,
        event_id: str,
        run_id: str,
        stage_id: str | None,
        event_time: datetime | None,
        symbol: str | None,
        side: str | None,
        payload: Mapping[str, Any],
    ) -> None:
        await self.execute(
            f"""
            INSERT INTO {table}
                ({event_column}, run_id, stage_id, event_time, symbol, side, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                stage_id = VALUES(stage_id), event_time = VALUES(event_time), symbol = VALUES(symbol),
                side = VALUES(side), payload_json = VALUES(payload_json)
            """,
            (
                event_id,
                run_id,
                stage_id,
                event_time,
                symbol,
                side,
                _json_dumps(dict(payload)),
                datetime.now(UTC),
            ),
        )

    async def _append_events(
        self,
        *,
        table: str,
        event_column: str,
        event_id_key: str,
        events: Sequence[Mapping[str, Any]],
        progress_callback: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> None:
        rows = [dict(event) for event in events if event.get(event_id_key)]
        if not rows:
            if progress_callback is not None:
                await progress_callback(0, 0)
            return
        sql = f"""
            INSERT INTO {table}
                ({event_column}, run_id, stage_id, event_time, symbol, side, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                stage_id = VALUES(stage_id), event_time = VALUES(event_time), symbol = VALUES(symbol),
                side = VALUES(side), payload_json = VALUES(payload_json)
            """
        now = datetime.now(UTC)
        batch_size = 500
        delays = self._retry_policy.delays() or [0.0]
        processed = 0
        if progress_callback is not None:
            await progress_callback(0, len(rows))
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            attempt = 0
            while True:
                try:
                    async with self._session_factory() as session:
                        for row in batch:
                            await session.execute(
                                sql,
                                (
                                    row[event_id_key],
                                    row.get("run_id"),
                                    row.get("stage_id"),
                                    row.get("event_time"),
                                    row.get("symbol"),
                                    row.get("side"),
                                    _json_dumps(dict(row.get("payload") or {})),
                                    now,
                                ),
                            )
                    processed += len(batch)
                    if progress_callback is not None:
                        await progress_callback(processed, len(rows))
                    break
                except Exception:  # noqa: BLE001
                    delay = delays[min(attempt, len(delays) - 1)]
                    attempt += 1
                    if attempt >= len(delays):
                        raise
                    if delay:
                        await asyncio.sleep(delay)

    async def get_signal_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return await self._get_events(_SIGNALS, "signal_id", run_id, limit=limit)

    async def get_risk_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return await self._get_events(_RISK_EVENTS, "event_id", run_id, limit=limit)

    async def get_exit_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return await self._get_events(_EXIT_EVENTS, "event_id", run_id, limit=limit)

    async def get_order_events(self, run_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return await self._get_events(_ORDER_EVENTS, "event_id", run_id, limit=limit)

    async def _get_events(self, table: str, event_column: str, run_id: str, *, limit: int) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            f"SELECT * FROM {table} WHERE run_id = ? ORDER BY event_time ASC, id ASC LIMIT ?",
            (run_id, max(1, min(int(limit), 5000))),
        )
        return [
            {
                "id": str(row.get(event_column) or ""),
                "runId": str(row.get("run_id") or ""),
                "stageId": row.get("stage_id"),
                "eventTime": (_dt(row.get("event_time")) or datetime.now(UTC)).isoformat(),
                "symbol": row.get("symbol"),
                "side": row.get("side"),
                "payload": _json_loads(row.get("payload_json"), {}),
            }
            for row in rows
        ]



    async def save_report(self, report: StudioSimulationReportResponse) -> None:
        payload = report.model_dump(mode="json", by_alias=True)
        await self.execute(
            f"""
            INSERT INTO {_REPORTS} (run_id, verdict, confidence_score, report_json, generated_at)
            VALUES (?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                verdict = VALUES(verdict), confidence_score = VALUES(confidence_score),
                report_json = VALUES(report_json), generated_at = VALUES(generated_at)
            """,
            (
                report.run_id,
                report.verdict,
                report.confidence_score,
                _json_dumps(payload),
                report.generated_at,
            ),
        )

    async def get_report(self, run_id: str) -> StudioSimulationReportResponse | None:
        row = await self.fetch_one(f"SELECT report_json FROM {_REPORTS} WHERE run_id = ?", (run_id,))
        if not row:
            return None
        return StudioSimulationReportResponse.model_validate(_json_loads(row.get("report_json"), {}))

    def _run_from_row(self, row: Mapping[str, Any]) -> StudioSimulationRunSummary:
        return StudioSimulationRunSummary(
            runId=str(row.get("run_id")),
            workflowId=str(row.get("workflow_id")),
            workflowVersion=row.get("workflow_version"),
            strategyName=str(row.get("strategy_name") or "Simulation"),
            templateId=str(row.get("template_id") or "deployment_readiness"),
            symbols=_json_loads(row.get("symbols_json"), []),
            timeframe=str(row.get("timeframe") or ""),
            timeframes=_json_loads(row.get("timeframes_json"), []),
            startTime=_dt(row.get("start_time")),
            endTime=_dt(row.get("end_time")),
            status=str(row.get("status") or "queued"),
            progress=float(row.get("progress") or 0),
            statusMessage=row.get("status_message"),
            verdict=row.get("verdict"),
            confidenceScore=row.get("confidence_score"),
            createdAt=_dt(row.get("created_at")) or datetime.now(UTC),
            startedAt=_dt(row.get("started_at")),
            finishedAt=_dt(row.get("finished_at")),
            updatedAt=_dt(row.get("updated_at")) or datetime.now(UTC),
            error=row.get("error_message"),
        )


__all__ = ["StudioSimulationRepository"]
