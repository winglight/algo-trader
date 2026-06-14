"""MariaDB repository for Strategy Studio backtest runs and artifacts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from src.database.repository import BaseRepository

from .backtest_schemas import (
    StudioBacktestLogEntry,
    StudioBacktestReportResponse,
    StudioBacktestRunCreateRequest,
    StudioBacktestRunSummary,
    StudioBacktestTradeRecord,
)

_RUNS = "studio_backtest_runs"
_LOGS = "studio_backtest_logs"
_TRADES = "studio_backtest_trades"
_REPORTS = "studio_backtest_reports"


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


class StudioBacktestRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_RUNS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                batch_id VARCHAR(191) NULL,
                workflow_id VARCHAR(191) NOT NULL,
                workflow_version INT NULL,
                strategy_name VARCHAR(255) NOT NULL,
                symbols_json LONGTEXT NOT NULL,
                timeframe VARCHAR(64) NOT NULL,
                timeframes_json LONGTEXT NOT NULL,
                start_time DATETIME NULL,
                end_time DATETIME NULL,
                ee_variant_id VARCHAR(191) NULL,
                request_json LONGTEXT NOT NULL,
                summary_json LONGTEXT NOT NULL,
                status VARCHAR(64) NOT NULL,
                progress DOUBLE NOT NULL DEFAULT 0,
                processed_bars INT NOT NULL DEFAULT 0,
                total_bars INT NOT NULL DEFAULT 0,
                status_message TEXT NULL,
                total_pnl DOUBLE NULL,
                win_rate DOUBLE NULL,
                spec_hash VARCHAR(128) NULL,
                error_message TEXT NULL,
                created_at DATETIME NOT NULL,
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME NOT NULL,
                deleted_at DATETIME NULL,
                CONSTRAINT uq_studio_backtest_runs_run_id UNIQUE KEY (run_id),
                KEY idx_studio_backtest_runs_workflow (workflow_id),
                KEY idx_studio_backtest_runs_status (status),
                KEY idx_studio_backtest_runs_created_at (created_at),
                KEY idx_studio_backtest_runs_deleted_at (deleted_at)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_LOGS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                log_index INT NOT NULL,
                timestamp DATETIME NOT NULL,
                level VARCHAR(32) NOT NULL,
                message TEXT NOT NULL,
                context_json LONGTEXT NOT NULL,
                CONSTRAINT uq_studio_backtest_logs_run_index UNIQUE KEY (run_id, log_index),
                KEY idx_studio_backtest_logs_run_id (run_id),
                KEY idx_studio_backtest_logs_timestamp (timestamp)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_TRADES} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                trade_id VARCHAR(191) NOT NULL,
                symbol VARCHAR(64) NOT NULL,
                side VARCHAR(32) NOT NULL,
                quantity DOUBLE NOT NULL,
                entry_time DATETIME NOT NULL,
                exit_time DATETIME NOT NULL,
                pnl DOUBLE NOT NULL,
                payload_json LONGTEXT NOT NULL,
                CONSTRAINT uq_studio_backtest_trades_run_trade UNIQUE KEY (run_id, trade_id),
                KEY idx_studio_backtest_trades_run_id (run_id),
                KEY idx_studio_backtest_trades_exit_time (exit_time),
                KEY idx_studio_backtest_trades_pnl (pnl)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_REPORTS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                report_json LONGTEXT NULL,
                report_summary_json LONGTEXT NULL,
                curves_json LONGTEXT NULL,
                chart_json LONGTEXT NULL,
                generated_at DATETIME NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_backtest_reports_run_id UNIQUE KEY (run_id)
            )
            """
        )

    async def load_states(self) -> list[tuple[StudioBacktestRunCreateRequest, StudioBacktestRunSummary]]:
        rows = await self.fetch_all(
            f"""
            SELECT request_json, summary_json
            FROM {_RUNS}
            WHERE deleted_at IS NULL
            ORDER BY created_at DESC, id DESC
            """
        )
        states: list[tuple[StudioBacktestRunCreateRequest, StudioBacktestRunSummary]] = []
        for row in rows:
            try:
                request = StudioBacktestRunCreateRequest.model_validate(_json_loads(row.get("request_json"), {}))
                summary = StudioBacktestRunSummary.model_validate(_json_loads(row.get("summary_json"), {}))
            except Exception:
                continue
            states.append((request, summary))
        return states

    async def save_state(
        self,
        *,
        request: StudioBacktestRunCreateRequest,
        summary: StudioBacktestRunSummary,
        logs: list[StudioBacktestLogEntry],
        trades: list[StudioBacktestTradeRecord],
        report: StudioBacktestReportResponse | None,
    ) -> None:
        await self.execute(
            f"""
            INSERT INTO {_RUNS}
                (run_id, batch_id, workflow_id, workflow_version, strategy_name, symbols_json, timeframe,
                 timeframes_json, start_time, end_time, ee_variant_id, request_json, summary_json, status,
                 progress, processed_bars, total_bars, status_message, total_pnl, win_rate, spec_hash,
                 error_message, created_at, started_at, finished_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                batch_id = VALUES(batch_id),
                workflow_version = VALUES(workflow_version),
                strategy_name = VALUES(strategy_name),
                symbols_json = VALUES(symbols_json),
                timeframe = VALUES(timeframe),
                timeframes_json = VALUES(timeframes_json),
                start_time = VALUES(start_time),
                end_time = VALUES(end_time),
                ee_variant_id = VALUES(ee_variant_id),
                request_json = VALUES(request_json),
                summary_json = VALUES(summary_json),
                status = VALUES(status),
                progress = VALUES(progress),
                processed_bars = VALUES(processed_bars),
                total_bars = VALUES(total_bars),
                status_message = VALUES(status_message),
                total_pnl = VALUES(total_pnl),
                win_rate = VALUES(win_rate),
                spec_hash = VALUES(spec_hash),
                error_message = VALUES(error_message),
                started_at = VALUES(started_at),
                finished_at = VALUES(finished_at),
                updated_at = VALUES(updated_at),
                deleted_at = NULL
            """,
            (
                summary.run_id,
                summary.batch_id,
                summary.workflow_id,
                summary.workflow_version,
                summary.strategy_name,
                _json_dumps(summary.symbols),
                summary.timeframe,
                _json_dumps(summary.timeframes),
                summary.start_time,
                summary.end_time,
                summary.ee_variant_id,
                _json_dumps(request.model_dump(mode="json", by_alias=True)),
                _json_dumps(summary.model_dump(mode="json", by_alias=True)),
                summary.status,
                summary.progress,
                summary.processed_bars,
                summary.total_bars,
                summary.status_message,
                summary.total_pnl,
                summary.win_rate,
                summary.spec_hash,
                summary.error,
                summary.created_at,
                summary.started_at,
                summary.finished_at,
                summary.updated_at,
            ),
        )
        for index, log in enumerate(logs):
            await self.execute(
                f"""
                INSERT INTO {_LOGS}
                    (run_id, log_index, timestamp, level, message, context_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    timestamp = VALUES(timestamp),
                    level = VALUES(level),
                    message = VALUES(message),
                    context_json = VALUES(context_json)
                """,
                (
                    summary.run_id,
                    index,
                    log.timestamp,
                    log.level,
                    log.message,
                    _json_dumps(log.context),
                ),
            )
        for trade in trades:
            await self.execute(
                f"""
                INSERT INTO {_TRADES}
                    (run_id, trade_id, symbol, side, quantity, entry_time, exit_time, pnl, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    symbol = VALUES(symbol),
                    side = VALUES(side),
                    quantity = VALUES(quantity),
                    entry_time = VALUES(entry_time),
                    exit_time = VALUES(exit_time),
                    pnl = VALUES(pnl),
                    payload_json = VALUES(payload_json)
                """,
                (
                    summary.run_id,
                    trade.trade_id,
                    trade.symbol,
                    trade.side,
                    trade.quantity,
                    trade.entry_time,
                    trade.exit_time,
                    trade.pnl,
                    _json_dumps(trade.model_dump(mode="json", by_alias=True)),
                ),
            )
        if report is not None:
            report_payload = report.model_dump(mode="json", by_alias=True)
            summary_payload = {
                key: value
                for key, value in report_payload.items()
                if key not in {"curves", "chart", "tradeList", "logs"}
            }
            await self.execute(
                f"""
                INSERT INTO {_REPORTS}
                    (run_id, report_json, report_summary_json, curves_json, chart_json, generated_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    report_json = VALUES(report_json),
                    report_summary_json = VALUES(report_summary_json),
                    curves_json = VALUES(curves_json),
                    chart_json = VALUES(chart_json),
                    generated_at = VALUES(generated_at),
                    updated_at = VALUES(updated_at)
                """,
                (
                    summary.run_id,
                    _json_dumps(report_payload),
                    _json_dumps(summary_payload),
                    _json_dumps(report_payload.get("curves") or {}),
                    _json_dumps(report_payload.get("chart") or {}),
                    report.generated_at,
                    datetime.now(UTC),
                ),
            )

    async def get_logs(self, run_id: str) -> list[StudioBacktestLogEntry]:
        rows = await self.fetch_all(
            f"SELECT timestamp, level, message, context_json FROM {_LOGS} WHERE run_id = ? ORDER BY log_index ASC",
            (run_id,),
        )
        return [
            StudioBacktestLogEntry(
                timestamp=row.get("timestamp"),
                level=str(row.get("level") or "info"),
                message=str(row.get("message") or ""),
                context=_json_loads(row.get("context_json"), {}),
            )
            for row in rows
        ]

    async def get_trades(self, run_id: str) -> list[StudioBacktestTradeRecord]:
        rows = await self.fetch_all(
            f"SELECT payload_json FROM {_TRADES} WHERE run_id = ? ORDER BY id ASC",
            (run_id,),
        )
        return [StudioBacktestTradeRecord.model_validate(_json_loads(row.get("payload_json"), {})) for row in rows]

    async def get_report(self, run_id: str) -> StudioBacktestReportResponse | None:
        row = await self.fetch_one(f"SELECT report_json FROM {_REPORTS} WHERE run_id = ?", (run_id,))
        if not row or not row.get("report_json"):
            return None
        return StudioBacktestReportResponse.model_validate(_json_loads(row.get("report_json"), {}))

    async def soft_delete(self, run_id: str, *, now: datetime | None = None) -> None:
        timestamp = now or datetime.now(UTC)
        await self.execute(
            f"UPDATE {_RUNS} SET deleted_at = ?, updated_at = ? WHERE run_id = ?",
            (timestamp, timestamp, run_id),
        )
