"""Persistence for Strategy Spec runtime evaluation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Mapping

from ati_shared_sdk.database import BaseRepository

from .runtime_evaluation_schemas import StrategySpecRuntimeEvaluationSettings

_BASELINE_TABLE = "spec_runtime_backtest_baselines"
_DAILY_TABLE = "spec_runtime_daily_performance"
_REPORT_TABLE = "spec_runtime_performance_reports"
_PERIOD_REPORT_TABLE = "spec_runtime_period_reports"
_TASK_RUN_TABLE = "spec_runtime_report_task_runs"
_SCHEDULE_EXECUTION_TABLE = "spec_runtime_report_schedule_executions"
_SETTINGS_TABLE = "spec_runtime_evaluation_settings"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _load(value: Any, fallback: Any) -> Any:
    if value in (None, "", b""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return fallback


def _ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or UTC).isoformat()
    text = str(value).strip()
    return text or None


class StrategySpecRuntimeEvaluationRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_BASELINE_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                baseline_id VARCHAR(191) NOT NULL,
                deployment_id BIGINT UNSIGNED NULL,
                package_id VARCHAR(191) NULL,
                version_id VARCHAR(191) NULL,
                workflow_id VARCHAR(191) NULL,
                backtest_run_id VARCHAR(191) NULL,
                source_id VARCHAR(191) NULL,
                baseline_json LONGTEXT NOT NULL,
                imported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_backtest_baselines_baseline_id UNIQUE KEY (baseline_id),
                KEY idx_spec_runtime_backtest_baselines_deployment_id (deployment_id),
                KEY idx_spec_runtime_backtest_baselines_package_id (package_id)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_DAILY_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                performance_id VARCHAR(191) NOT NULL,
                deployment_id BIGINT UNSIGNED NOT NULL,
                package_id VARCHAR(191) NULL,
                version_id VARCHAR(191) NULL,
                trade_date DATE NOT NULL,
                realized_pnl DOUBLE NOT NULL DEFAULT 0,
                unrealized_pnl DOUBLE NOT NULL DEFAULT 0,
                total_pnl DOUBLE NOT NULL DEFAULT 0,
                trade_count INT NOT NULL DEFAULT 0,
                win_rate DOUBLE NULL,
                average_win DOUBLE NULL,
                average_loss DOUBLE NULL,
                expectancy DOUBLE NULL,
                profit_factor DOUBLE NULL,
                max_drawdown DOUBLE NULL,
                consecutive_losses INT NULL,
                average_slippage DOUBLE NULL,
                order_rejections INT NOT NULL DEFAULT 0,
                kill_switch_events INT NOT NULL DEFAULT 0,
                metrics_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_daily_performance_id UNIQUE KEY (performance_id),
                CONSTRAINT uq_spec_runtime_daily_performance_deployment_date UNIQUE KEY (deployment_id, trade_date),
                KEY idx_spec_runtime_daily_performance_date (trade_date)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_REPORT_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                report_id VARCHAR(191) NOT NULL,
                deployment_id BIGINT UNSIGNED NULL,
                package_id VARCHAR(191) NULL,
                version_id VARCHAR(191) NULL,
                period_type VARCHAR(32) NOT NULL,
                period_start DATETIME NOT NULL,
                period_end DATETIME NOT NULL,
                recommendation VARCHAR(64) NOT NULL,
                drift_type VARCHAR(64) NULL,
                llm_log_id VARCHAR(191) NULL,
                report_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_performance_reports_report_id UNIQUE KEY (report_id),
                KEY idx_spec_runtime_performance_reports_deployment_period (deployment_id, period_type, period_start),
                KEY idx_spec_runtime_performance_reports_package_period (package_id, period_type, period_start),
                KEY idx_spec_runtime_performance_reports_created_at (created_at)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_PERIOD_REPORT_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                report_id VARCHAR(191) NOT NULL,
                schema_version VARCHAR(64) NOT NULL,
                period_type VARCHAR(32) NOT NULL,
                period_start DATETIME NOT NULL,
                period_end DATETIME NOT NULL,
                timezone VARCHAR(64) NOT NULL,
                status VARCHAR(32) NOT NULL,
                data_status VARCHAR(32) NOT NULL,
                trade_count INT NOT NULL DEFAULT 0,
                strategy_count INT NOT NULL DEFAULT 0,
                net_pnl DOUBLE NOT NULL DEFAULT 0,
                final_recommendation VARCHAR(64) NULL,
                llm_status VARCHAR(64) NULL,
                llm_log_id VARCHAR(191) NULL,
                report_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_period_reports_report_id UNIQUE KEY (report_id),
                KEY idx_spec_runtime_period_reports_period (period_type, period_start, period_end),
                KEY idx_spec_runtime_period_reports_created_at (created_at),
                KEY idx_spec_runtime_period_reports_status (status, data_status)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_TASK_RUN_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                trigger_type VARCHAR(32) NOT NULL,
                status VARCHAR(32) NOT NULL,
                started_at DATETIME NOT NULL,
                completed_at DATETIME NULL,
                generated_count INT NOT NULL DEFAULT 0,
                skipped_count INT NOT NULL DEFAULT 0,
                error_count INT NOT NULL DEFAULT 0,
                llm_log_ids_json LONGTEXT NULL,
                details_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_report_task_runs_run_id UNIQUE KEY (run_id),
                KEY idx_spec_runtime_report_task_runs_started_at (started_at),
                KEY idx_spec_runtime_report_task_runs_status (status)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SCHEDULE_EXECUTION_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                execution_key VARCHAR(191) NOT NULL,
                trigger_type VARCHAR(32) NOT NULL,
                period_type VARCHAR(32) NOT NULL,
                period_start DATETIME NOT NULL,
                period_end DATETIME NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_report_schedule_executions_key UNIQUE KEY (execution_key),
                KEY idx_spec_runtime_report_schedule_executions_period (trigger_type, period_type, period_start, period_end)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SETTINGS_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
                settings_json LONGTEXT NOT NULL,
                updated_by VARCHAR(191) NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_spec_runtime_evaluation_settings_key UNIQUE KEY (settings_key)
            )
            """
        )

    async def load_settings(self, settings_key: str = "default") -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        row = await self.fetch_one(
            f"SELECT settings_json, updated_at FROM {_SETTINGS_TABLE} WHERE settings_key = ?",
            (settings_key,),
        )
        if row is None:
            return StrategySpecRuntimeEvaluationSettings(), None
        return StrategySpecRuntimeEvaluationSettings.model_validate(_load(row.get("settings_json"), {})), _ts(row.get("updated_at"))

    async def save_settings(
        self,
        settings: StrategySpecRuntimeEvaluationSettings,
        *,
        settings_key: str = "default",
        updated_by: str | None = None,
    ) -> tuple[StrategySpecRuntimeEvaluationSettings, str | None]:
        await self.execute(
            f"""
            INSERT INTO {_SETTINGS_TABLE} (settings_key, settings_json, updated_by)
            VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE settings_json = VALUES(settings_json), updated_by = VALUES(updated_by)
            """,
            (settings_key, settings.model_dump_json(by_alias=True), updated_by),
        )
        return await self.load_settings(settings_key)

    async def save_baseline(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_BASELINE_TABLE}
            (baseline_id, deployment_id, package_id, version_id, workflow_id, backtest_run_id, source_id, baseline_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["baseline_id"],
                payload.get("deployment_id"),
                payload.get("package_id"),
                payload.get("version_id"),
                payload.get("workflow_id"),
                payload.get("backtest_run_id"),
                payload.get("source_id"),
                _dump(payload.get("baseline") or {}),
            ),
        )
        return await self.get_baseline(deployment_id=int(payload["deployment_id"])) or {}

    async def get_baseline(self, *, deployment_id: int) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_BASELINE_TABLE}
            WHERE deployment_id = ?
            ORDER BY imported_at DESC, id DESC
            LIMIT 1
            """,
            (deployment_id,),
        )
        if row is None:
            return None
        return self._baseline(row)

    async def save_daily_performance(self, payload: Mapping[str, Any]) -> None:
        await self.execute(
            f"""
            INSERT INTO {_DAILY_TABLE}
            (performance_id, deployment_id, package_id, version_id, trade_date, realized_pnl,
             unrealized_pnl, total_pnl, trade_count, win_rate, profit_factor, max_drawdown, metrics_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                realized_pnl = VALUES(realized_pnl),
                unrealized_pnl = VALUES(unrealized_pnl),
                total_pnl = VALUES(total_pnl),
                trade_count = VALUES(trade_count),
                win_rate = VALUES(win_rate),
                profit_factor = VALUES(profit_factor),
                max_drawdown = VALUES(max_drawdown),
                metrics_json = VALUES(metrics_json)
            """,
            (
                payload["performance_id"],
                payload["deployment_id"],
                payload.get("package_id"),
                payload.get("version_id"),
                payload["trade_date"],
                payload.get("realized_pnl") or 0,
                payload.get("unrealized_pnl") or 0,
                payload.get("total_pnl") or 0,
                payload.get("trade_count") or 0,
                payload.get("win_rate"),
                payload.get("profit_factor"),
                payload.get("max_drawdown"),
                _dump(payload.get("metrics") or {}),
            ),
        )

    async def save_report(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_REPORT_TABLE}
            (report_id, deployment_id, package_id, version_id, period_type, period_start,
             period_end, recommendation, drift_type, llm_log_id, report_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["report_id"],
                payload.get("deployment_id"),
                payload.get("package_id"),
                payload.get("version_id"),
                payload["period_type"],
                payload["period_start"],
                payload["period_end"],
                payload["recommendation"],
                payload.get("drift_type"),
                payload.get("llm_log_id"),
                _dump(payload.get("report") or {}),
            ),
        )
        return await self.get_report(str(payload["report_id"])) or {}

    async def save_period_report(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_PERIOD_REPORT_TABLE}
            (report_id, schema_version, period_type, period_start, period_end, timezone,
             status, data_status, trade_count, strategy_count, net_pnl, final_recommendation,
             llm_status, llm_log_id, report_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["report_id"],
                payload.get("schema_version") or "spec-runtime-report-v1",
                payload["period_type"],
                payload["period_start"],
                payload["period_end"],
                payload.get("timezone") or "America/New_York",
                payload.get("status") or "completed",
                payload.get("data_status") or "has_trades",
                payload.get("trade_count") or 0,
                payload.get("strategy_count") or 0,
                payload.get("net_pnl") or 0,
                payload.get("final_recommendation"),
                payload.get("llm_status"),
                payload.get("llm_log_id"),
                _dump(payload.get("report") or {}),
            ),
        )
        return await self.get_period_report(str(payload["report_id"])) or {}

    async def save_task_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_TASK_RUN_TABLE}
            (run_id, trigger_type, status, started_at, completed_at, generated_count,
             skipped_count, error_count, llm_log_ids_json, details_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["run_id"],
                payload.get("trigger_type") or "scheduled",
                payload.get("status") or "completed",
                payload["started_at"],
                payload.get("completed_at"),
                payload.get("generated_count") or 0,
                payload.get("skipped_count") or 0,
                payload.get("error_count") or 0,
                _dump(payload.get("llm_log_ids") or []),
                _dump(payload.get("details") or {}),
            ),
        )
        return await self.get_task_run(str(payload["run_id"])) or {}

    async def claim_scheduled_execution(
        self,
        *,
        trigger_type: str,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> bool:
        execution_key = self._schedule_execution_key(
            trigger_type=trigger_type,
            period_type=period_type,
            period_start=period_start,
            period_end=period_end,
        )
        result = await self.execute(
            f"""
            INSERT IGNORE INTO {_SCHEDULE_EXECUTION_TABLE}
            (execution_key, trigger_type, period_type, period_start, period_end)
            VALUES (?, ?, ?, ?, ?)
            """,
            (execution_key, trigger_type, period_type, period_start, period_end),
        )
        return int(result.rowcount or 0) > 0

    async def release_scheduled_execution(
        self,
        *,
        trigger_type: str,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> None:
        execution_key = self._schedule_execution_key(
            trigger_type=trigger_type,
            period_type=period_type,
            period_start=period_start,
            period_end=period_end,
        )
        await self.execute(
            f"DELETE FROM {_SCHEDULE_EXECUTION_TABLE} WHERE execution_key = ?",
            (execution_key,),
        )

    async def get_report(self, report_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(f"SELECT * FROM {_REPORT_TABLE} WHERE report_id = ?", (report_id,))
        return self._report(row) if row else None

    async def get_period_report(self, report_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(f"SELECT * FROM {_PERIOD_REPORT_TABLE} WHERE report_id = ?", (report_id,))
        return self._period_report(row) if row else None

    async def get_period_report_payload(self, report_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"SELECT report_json FROM {_PERIOD_REPORT_TABLE} WHERE report_id = ?",
            (report_id,),
        )
        if row is None:
            return None
        return _load(row.get("report_json"), {})

    async def update_report_manual_llm_evaluation(
        self,
        *,
        report_id: str,
        recommendation: str,
        llm_log_id: str | None,
        report: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        await self.execute(
            f"""
            UPDATE {_REPORT_TABLE}
            SET recommendation = ?, llm_log_id = ?, report_json = ?
            WHERE report_id = ?
            """,
            (recommendation, llm_log_id, _dump(report), report_id),
        )
        return await self.get_report(report_id)

    async def queue_report_llm_evaluation(
        self,
        *,
        report_id: str,
        report: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        result = await self.execute(
            f"""
            UPDATE {_REPORT_TABLE}
            SET llm_log_id = NULL, report_json = ?
            WHERE report_id = ?
              AND COALESCE(
                JSON_UNQUOTE(JSON_EXTRACT(report_json, '$.llmStatus')),
                ''
              ) NOT IN ('evaluation_queued', 'evaluation_running')
            """,
            (_dump(report), report_id),
        )
        queued = int(result.rowcount or 0) > 0
        return await self.get_report(report_id), queued

    async def list_pending_report_llm_evaluations(self) -> list[str]:
        rows = await self.fetch_all(
            f"""
            SELECT report_id
            FROM {_REPORT_TABLE}
            WHERE JSON_UNQUOTE(JSON_EXTRACT(report_json, '$.llmStatus'))
                  IN ('evaluation_queued', 'evaluation_running')
            ORDER BY created_at ASC, id ASC
            """
        )
        return [
            str(row["report_id"])
            for row in rows
            if str(row.get("report_id") or "").strip()
        ]

    async def update_period_report_manual_llm_evaluation(
        self,
        *,
        report_id: str,
        final_recommendation: str,
        llm_status: str,
        llm_log_id: str | None,
        report: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        await self.execute(
            f"""
            UPDATE {_PERIOD_REPORT_TABLE}
            SET final_recommendation = ?, llm_status = ?, llm_log_id = ?, report_json = ?
            WHERE report_id = ?
            """,
            (final_recommendation, llm_status, llm_log_id, _dump(report), report_id),
        )
        return await self.get_period_report(report_id)

    async def queue_period_report_llm_evaluation(
        self,
        *,
        report_id: str,
        report: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        result = await self.execute(
            f"""
            UPDATE {_PERIOD_REPORT_TABLE}
            SET llm_status = 'evaluation_queued', llm_log_id = NULL, report_json = ?
            WHERE report_id = ?
              AND (
                llm_status IS NULL
                OR llm_status NOT IN ('evaluation_queued', 'evaluation_running')
              )
            """,
            (_dump(report), report_id),
        )
        queued = int(result.rowcount or 0) > 0
        return await self.get_period_report(report_id), queued

    async def list_pending_period_report_llm_evaluations(self) -> list[str]:
        rows = await self.fetch_all(
            f"""
            SELECT report_id
            FROM {_PERIOD_REPORT_TABLE}
            WHERE llm_status IN ('evaluation_queued', 'evaluation_running')
            ORDER BY created_at ASC, id ASC
            """
        )
        return [
            str(row["report_id"])
            for row in rows
            if str(row.get("report_id") or "").strip()
        ]

    async def get_task_run(self, run_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(f"SELECT * FROM {_TASK_RUN_TABLE} WHERE run_id = ?", (run_id,))
        return self._task_run(row) if row else None

    async def get_latest_period_report_before(
        self,
        *,
        period_type: str,
        period_start: datetime,
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_PERIOD_REPORT_TABLE}
            WHERE period_type = ?
              AND period_start < ?
              AND status = 'completed'
              AND data_status = 'has_trades'
            ORDER BY period_start DESC, created_at DESC, id DESC
            LIMIT 1
            """,
            (period_type, period_start),
        )
        return self._period_report(row) if row else None

    async def get_report_for_period(
        self,
        *,
        deployment_id: int,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_REPORT_TABLE}
            WHERE deployment_id = ?
              AND period_type = ?
              AND period_start = ?
              AND period_end = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (deployment_id, period_type, period_start, period_end),
        )
        return self._report(row) if row else None

    async def list_reports(
        self,
        *,
        deployment_id: int | None = None,
        period_type: str | None = None,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        filters: list[str] = []
        params: list[Any] = []
        if deployment_id is not None:
            filters.append("deployment_id = ?")
            params.append(deployment_id)
        if period_type:
            filters.append("period_type = ?")
            params.append(period_type)
        where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
        count = await self.fetch_one(f"SELECT COUNT(*) AS total FROM {_REPORT_TABLE} {where_sql}", params)
        rows = await self.fetch_all(
            f"SELECT * FROM {_REPORT_TABLE} {where_sql} ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, max(1, min(limit, 200))),
        )
        return [self._report(row) for row in rows], int((count or {}).get("total") or 0)

    async def list_period_reports(
        self,
        *,
        period_type: str | None = None,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        filters: list[str] = []
        params: list[Any] = []
        if period_type:
            filters.append("period_type = ?")
            params.append(period_type)
        where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
        count = await self.fetch_one(f"SELECT COUNT(*) AS total FROM {_PERIOD_REPORT_TABLE} {where_sql}", params)
        rows = await self.fetch_all(
            f"SELECT * FROM {_PERIOD_REPORT_TABLE} {where_sql} ORDER BY period_start DESC, created_at DESC, id DESC LIMIT ?",
            (*params, max(1, min(limit, 200))),
        )
        return [self._period_report(row) for row in rows], int((count or {}).get("total") or 0)

    async def list_task_runs(self, *, limit: int = 50) -> tuple[list[dict[str, Any]], int]:
        count = await self.fetch_one(f"SELECT COUNT(*) AS total FROM {_TASK_RUN_TABLE}")
        rows = await self.fetch_all(
            f"""
            SELECT *
            FROM {_TASK_RUN_TABLE}
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        )
        return [self._task_run(row) for row in rows], int((count or {}).get("total") or 0)

    def _baseline(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "baselineId": row.get("baseline_id"),
            "deploymentId": row.get("deployment_id"),
            "packageId": row.get("package_id"),
            "versionId": row.get("version_id"),
            "workflowId": row.get("workflow_id"),
            "backtestRunId": row.get("backtest_run_id"),
            "sourceId": row.get("source_id"),
            "baseline": _load(row.get("baseline_json"), {}),
            "importedAt": _ts(row.get("imported_at")),
        }

    def _report(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "reportId": row.get("report_id"),
            "deploymentId": row.get("deployment_id"),
            "packageId": row.get("package_id"),
            "versionId": row.get("version_id"),
            "periodType": row.get("period_type"),
            "periodStart": _ts(row.get("period_start")),
            "periodEnd": _ts(row.get("period_end")),
            "recommendation": row.get("recommendation"),
            "driftType": row.get("drift_type"),
            "llmLogId": row.get("llm_log_id"),
            "report": _load(row.get("report_json"), {}),
            "createdAt": _ts(row.get("created_at")),
        }

    def _period_report(self, row: Mapping[str, Any]) -> dict[str, Any]:
        report = _load(row.get("report_json"), {})
        period = report.get("period") if isinstance(report, Mapping) else {}
        period_label = period.get("label") if isinstance(period, Mapping) else None
        appendix = report.get("appendix") if isinstance(report, Mapping) and isinstance(report.get("appendix"), dict) else {}
        return {
            "reportId": row.get("report_id"),
            "schemaVersion": row.get("schema_version") or "spec-runtime-report-v1",
            "periodType": row.get("period_type"),
            "period": period if isinstance(period, dict) else {},
            "periodLabel": period_label,
            "status": row.get("status"),
            "dataStatus": row.get("data_status"),
            "tradeCount": int(row.get("trade_count") or 0),
            "strategyCount": int(row.get("strategy_count") or 0),
            "netPnl": float(row.get("net_pnl") or 0.0),
            "finalRecommendation": row.get("final_recommendation"),
            "llmStatus": row.get("llm_status"),
            "llmLogId": row.get("llm_log_id"),
            "overall": report.get("overall") if isinstance(report, Mapping) and isinstance(report.get("overall"), dict) else {},
            "strategies": report.get("strategies") if isinstance(report, Mapping) and isinstance(report.get("strategies"), list) else [],
            "comparison": report.get("comparison") if isinstance(report, Mapping) and isinstance(report.get("comparison"), dict) else {},
            "localAnalysis": report.get("localAnalysis") if isinstance(report, Mapping) and isinstance(report.get("localAnalysis"), dict) else {},
            "llmEvaluation": report.get("llmEvaluation") if isinstance(report, Mapping) and isinstance(report.get("llmEvaluation"), dict) else {},
            "appendix": appendix,
            "executionQuality": appendix.get("executionQuality") if isinstance(appendix.get("executionQuality"), dict) else {},
            "createdAt": _ts(row.get("created_at")),
        }

    def _task_run(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "runId": row.get("run_id"),
            "triggerType": row.get("trigger_type"),
            "status": row.get("status"),
            "startedAt": _ts(row.get("started_at")),
            "completedAt": _ts(row.get("completed_at")),
            "generatedCount": int(row.get("generated_count") or 0),
            "skippedCount": int(row.get("skipped_count") or 0),
            "errorCount": int(row.get("error_count") or 0),
            "llmLogIds": _load(row.get("llm_log_ids_json"), []),
            "details": _load(row.get("details_json"), {}),
            "createdAt": _ts(row.get("created_at")),
        }

    @staticmethod
    def _schedule_execution_key(
        *,
        trigger_type: str,
        period_type: str,
        period_start: datetime,
        period_end: datetime,
    ) -> str:
        return (
            f"{trigger_type}:{period_type}:"
            f"{period_start.isoformat(timespec='seconds')}:"
            f"{period_end.isoformat(timespec='seconds')}"
        )
