"""MariaDB repository for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from src.database.repository import BaseRepository

from .monte_carlo_schemas import StudioMonteCarloAnalysisSummary

_RUNS = "studio_monte_carlo_runs"
_REPORTS = "studio_monte_carlo_reports"
_ARTIFACTS = "studio_monte_carlo_artifacts"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


class StudioMonteCarloRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_RUNS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                analysis_id VARCHAR(191) NOT NULL,
                source_type VARCHAR(32) NOT NULL,
                source_run_id VARCHAR(191) NOT NULL,
                workflow_id VARCHAR(191) NULL,
                workflow_version INT NULL,
                status VARCHAR(64) NOT NULL,
                progress DOUBLE NOT NULL DEFAULT 0,
                seed BIGINT NOT NULL,
                iteration_count INT NOT NULL,
                request_json LONGTEXT NOT NULL,
                input_hash VARCHAR(128) NULL,
                algorithm_version VARCHAR(64) NOT NULL,
                verdict VARCHAR(64) NULL,
                reliability_score DOUBLE NULL,
                error_message TEXT NULL,
                created_at DATETIME NOT NULL,
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_mc_runs_analysis_id UNIQUE KEY (analysis_id),
                KEY idx_studio_mc_runs_source (source_type, source_run_id),
                KEY idx_studio_mc_runs_status (status),
                KEY idx_studio_mc_runs_created_at (created_at)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_REPORTS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                analysis_id VARCHAR(191) NOT NULL,
                report_json LONGTEXT NOT NULL,
                generated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_mc_reports_analysis_id UNIQUE KEY (analysis_id)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_ARTIFACTS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                analysis_id VARCHAR(191) NOT NULL,
                artifact_type VARCHAR(64) NOT NULL,
                payload_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL,
                KEY idx_studio_mc_artifacts_analysis (analysis_id, artifact_type)
            )
            """
        )

    async def create_analysis(
        self,
        *,
        analysis_id: str,
        request_payload: dict[str, Any],
        source_type: str,
        source_run_id: str,
        seed: int,
        iteration_count: int,
        now: datetime,
    ) -> StudioMonteCarloAnalysisSummary:
        await self.execute(
            f"""
            INSERT INTO {_RUNS}
                (analysis_id, source_type, source_run_id, status, progress, seed, iteration_count,
                 request_json, algorithm_version, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                analysis_id,
                source_type,
                source_run_id,
                "queued",
                0.0,
                seed,
                iteration_count,
                _json_dumps(request_payload),
                "mc.v1",
                now,
                now,
            ),
        )
        item = await self.get_analysis(analysis_id)
        if item is None:
            raise RuntimeError("Monte Carlo analysis was not persisted")
        return item

    async def list_analyses(
        self,
        *,
        source_type: str | None = None,
        source_run_id: str | None = None,
    ) -> list[StudioMonteCarloAnalysisSummary]:
        where: list[str] = []
        params: list[Any] = []
        if source_type:
            where.append("source_type = ?")
            params.append(source_type)
        if source_run_id:
            where.append("source_run_id = ?")
            params.append(source_run_id)
        sql = f"SELECT * FROM {_RUNS}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC"
        rows = await self.fetch_all(sql, params)
        return [self._summary_from_row(row) for row in rows]

    async def get_analysis(self, analysis_id: str) -> StudioMonteCarloAnalysisSummary | None:
        row = await self.fetch_one(f"SELECT * FROM {_RUNS} WHERE analysis_id = ?", (analysis_id,))
        return self._summary_from_row(row) if row else None

    async def get_request_payload(self, analysis_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(f"SELECT request_json FROM {_RUNS} WHERE analysis_id = ?", (analysis_id,))
        if not row:
            return None
        payload = _json_loads(row.get("request_json"), {})
        return payload if isinstance(payload, dict) else {}

    async def latest_for_source(self, source_type: str, source_run_id: str) -> StudioMonteCarloAnalysisSummary | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_RUNS}
            WHERE source_type = ? AND source_run_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (source_type, source_run_id),
        )
        return self._summary_from_row(row) if row else None

    async def mark_running(self, analysis_id: str, *, now: datetime) -> None:
        await self.execute(
            f"UPDATE {_RUNS} SET status = ?, progress = ?, started_at = ?, updated_at = ? WHERE analysis_id = ?",
            ("running", 0.05, now, now, analysis_id),
        )

    async def update_progress(self, analysis_id: str, progress: float, *, now: datetime) -> None:
        await self.execute(
            f"UPDATE {_RUNS} SET progress = ?, updated_at = ? WHERE analysis_id = ? AND status = ?",
            (max(0.0, min(float(progress), 0.99)), now, analysis_id, "running"),
        )

    async def save_report(self, analysis_id: str, report: dict[str, Any], *, now: datetime) -> None:
        source = report.get("source") if isinstance(report.get("source"), dict) else {}
        await self.execute(
            f"""
            INSERT INTO {_REPORTS} (analysis_id, report_json, generated_at)
            VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE report_json = VALUES(report_json), generated_at = VALUES(generated_at)
            """,
            (analysis_id, _json_dumps(report), now),
        )
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, progress = ?, workflow_id = ?, workflow_version = ?, input_hash = ?,
                verdict = ?, reliability_score = ?, finished_at = ?, updated_at = ?
            WHERE analysis_id = ?
            """,
            (
                "blocked" if str(report.get("verdict") or "") == "blocked" else "completed",
                1.0,
                source.get("workflowId"),
                source.get("workflowVersion"),
                source.get("inputHash"),
                report.get("verdict"),
                report.get("reliabilityScore"),
                now,
                now,
                analysis_id,
            ),
        )

    async def mark_failed(self, analysis_id: str, error: str, *, now: datetime) -> None:
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, progress = ?, error_message = ?, finished_at = ?, updated_at = ?
            WHERE analysis_id = ?
            """,
            ("failed", 1.0, error, now, now, analysis_id),
        )

    async def cancel(self, analysis_id: str, *, now: datetime) -> StudioMonteCarloAnalysisSummary | None:
        await self.execute(
            f"""
            UPDATE {_RUNS}
            SET status = ?, progress = ?, finished_at = ?, updated_at = ?
            WHERE analysis_id = ? AND status IN ('queued', 'running')
            """,
            ("cancelled", 1.0, now, now, analysis_id),
        )
        return await self.get_analysis(analysis_id)

    async def get_report(self, analysis_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(f"SELECT report_json FROM {_REPORTS} WHERE analysis_id = ?", (analysis_id,))
        if not row:
            return None
        return _json_loads(row.get("report_json"), {})

    async def latest_compare_metrics(self, source_run_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT r.report_json
            FROM {_REPORTS} r
            INNER JOIN {_RUNS} a ON a.analysis_id = r.analysis_id
            WHERE a.source_type = ? AND a.source_run_id = ? AND a.status IN ('completed', 'blocked')
            ORDER BY a.created_at DESC, a.id DESC
            LIMIT 1
            """,
            ("backtest", source_run_id),
        )
        if not row:
            latest = await self.latest_for_source("backtest", source_run_id)
            if latest is None:
                return {"status": "not_run"}
            return {"status": latest.status, "analysisId": latest.analysis_id}
        report = _json_loads(row.get("report_json"), {})
        metrics = report.get("compareMetrics") if isinstance(report, dict) else None
        return dict(metrics) if isinstance(metrics, dict) else None

    async def latest_report_for_source(self, source_type: str, source_run_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT r.report_json
            FROM {_REPORTS} r
            INNER JOIN {_RUNS} a ON a.analysis_id = r.analysis_id
            WHERE a.source_type = ? AND a.source_run_id = ? AND a.status IN ('completed', 'blocked')
            ORDER BY a.created_at DESC, a.id DESC
            LIMIT 1
            """,
            (source_type, source_run_id),
        )
        if not row:
            return None
        report = _json_loads(row.get("report_json"), {})
        return report if isinstance(report, dict) else None

    def _summary_from_row(self, row: Any) -> StudioMonteCarloAnalysisSummary:
        return StudioMonteCarloAnalysisSummary(
            analysisId=str(row.get("analysis_id") or ""),
            sourceType=str(row.get("source_type") or ""),
            sourceRunId=str(row.get("source_run_id") or ""),
            workflowId=row.get("workflow_id"),
            workflowVersion=row.get("workflow_version"),
            status=str(row.get("status") or "queued"),
            progress=float(row.get("progress") or 0.0),
            seed=int(row.get("seed") or 0),
            iterationCount=int(row.get("iteration_count") or 0),
            inputHash=row.get("input_hash"),
            algorithmVersion=str(row.get("algorithm_version") or "mc.v1"),
            verdict=row.get("verdict"),
            reliabilityScore=row.get("reliability_score"),
            error=row.get("error_message"),
            createdAt=_dt(row.get("created_at")) or datetime.now(UTC),
            startedAt=_dt(row.get("started_at")),
            finishedAt=_dt(row.get("finished_at")),
            updatedAt=_dt(row.get("updated_at")) or datetime.now(UTC),
        )
