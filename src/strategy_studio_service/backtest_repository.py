"""MariaDB repository for Strategy Studio backtest runs and artifacts."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Mapping

from src.database.repository import BaseRepository

from .backtest_schemas import (
    StudioBacktestLogEntry,
    StudioBacktestReportResponse,
    StudioBacktestReportSummaryResponse,
    StudioBacktestRunCreateRequest,
    StudioBacktestRunSummary,
    StudioBacktestTradeRecord,
)

_RUNS = "studio_backtest_runs"
_LOGS = "studio_backtest_logs"
_TRADES = "studio_backtest_trades"
_REPORTS = "studio_backtest_reports"
_CHART_CHUNKS = "studio_backtest_chart_chunks"
_CURVE_CHUNKS = "studio_backtest_curve_chunks"
_SIGNAL_CACHE_CHUNKS = "studio_backtest_signal_cache_chunks"
_AI_EVALUATIONS = "studio_backtest_ai_evaluations"
_CHART_CHUNK_SIZE = 100
_CURVE_CHUNK_SIZE = 500
_SIGNAL_CHUNK_SIZE = 1000

_TRADE_SQL_SORT_COLUMNS = {
    "index": "id",
    "trade_id": "trade_id",
    "side": "side",
    "position": "quantity",
    "quantity": "quantity",
    "entry_time": "entry_time",
    "exit_time": "exit_time",
    "pnl": "pnl",
}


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


def _compact_curve_points(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_day: dict[str, float] = {}
    for row in rows:
        raw_time = row.get("time") or row.get("timestamp")
        day = str(raw_time or "")[:10]
        try:
            value = float(row.get("value"))
        except (TypeError, ValueError):
            continue
        if day and value == value:
            by_day[day] = value
    return [{"time": day, "value": by_day[day]} for day in sorted(by_day)]


def _compact_curves_payload(curves: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    def point_list(name: str) -> list[dict[str, Any]]:
        points = curves.get(name)
        if not isinstance(points, list):
            return []
        return [item for item in points if isinstance(item, dict)]

    return {
        "equity": _compact_curve_points(point_list("equity")),
        "buyAndHold": _compact_curve_points(point_list("buyAndHold")),
    }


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
                KEY idx_studio_backtest_runs_deleted_created (deleted_at, created_at, id),
                KEY idx_studio_backtest_runs_deleted_at (deleted_at)
            )
            """
        )
        await self.execute(
            f"""
            ALTER TABLE {_RUNS}
            ADD INDEX IF NOT EXISTS idx_studio_backtest_runs_deleted_created (deleted_at, created_at, id)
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
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_CHART_CHUNKS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                chunk_index INT NOT NULL,
                bars_json LONGTEXT NOT NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_backtest_chart_chunks_run_index UNIQUE KEY (run_id, chunk_index),
                KEY idx_studio_backtest_chart_chunks_run_id (run_id)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_CURVE_CHUNKS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                curve_name VARCHAR(64) NOT NULL,
                chunk_index INT NOT NULL,
                points_json LONGTEXT NOT NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_backtest_curve_chunks_run_name_index UNIQUE KEY (run_id, curve_name, chunk_index),
                KEY idx_studio_backtest_curve_chunks_run_id (run_id)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SIGNAL_CACHE_CHUNKS} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                cache_key VARCHAR(191) NOT NULL,
                chunk_index INT NOT NULL,
                signals_json LONGTEXT NOT NULL,
                signal_count INT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_studio_backtest_signal_cache_key_index UNIQUE KEY (cache_key, chunk_index),
                KEY idx_studio_backtest_signal_cache_key (cache_key)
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

    async def get_state(self, run_id: str) -> tuple[StudioBacktestRunCreateRequest, StudioBacktestRunSummary]:
        row = await self.fetch_one(
            f"""
            SELECT request_json, summary_json
            FROM {_RUNS}
            WHERE run_id = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (run_id,),
        )
        if row is None:
            raise KeyError(run_id)
        request = StudioBacktestRunCreateRequest.model_validate(_json_loads(row.get("request_json"), {}))
        summary = StudioBacktestRunSummary.model_validate(_json_loads(row.get("summary_json"), {}))
        summary.start_time = summary.start_time or request.start_time
        summary.end_time = summary.end_time or request.end_time
        if not summary.timeframes:
            summary.timeframes = request.timeframes or [request.timeframe]
        return request, summary

    async def list_runs_page(
        self,
        *,
        workflow_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> tuple[list[StudioBacktestRunSummary], int]:
        filters = ["deleted_at IS NULL"]
        params: list[Any] = []
        if workflow_id:
            filters.append("workflow_id = ?")
            params.append(workflow_id)
        normalized_status = str(status or "").strip().lower()
        if normalized_status:
            filters.append("status = ?")
            params.append(normalized_status)
        normalized_symbol = str(symbol or "").strip().upper()
        if normalized_symbol:
            filters.append("UPPER(symbols_json) LIKE ?")
            params.append(f'%"{normalized_symbol}"%')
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
        where_sql = " AND ".join(filters)
        count_row = await self.fetch_one(
            f"SELECT COUNT(*) AS total FROM {_RUNS} WHERE {where_sql}",
            tuple(params),
        )
        total = int((count_row or {}).get("total") or 0)
        normalized_page = max(int(page or 1), 1)
        normalized_page_size = min(max(int(page_size or 10), 1), 100)
        offset = (normalized_page - 1) * normalized_page_size
        rows = await self.fetch_all(
            f"""
            SELECT request_json, summary_json
            FROM {_RUNS}
            WHERE {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            tuple([*params, normalized_page_size, offset]),
        )
        items: list[StudioBacktestRunSummary] = []
        for row in rows:
            try:
                request = StudioBacktestRunCreateRequest.model_validate(_json_loads(row.get("request_json"), {}))
                summary = StudioBacktestRunSummary.model_validate(_json_loads(row.get("summary_json"), {}))
            except Exception:
                continue
            summary.start_time = summary.start_time or request.start_time
            summary.end_time = summary.end_time or request.end_time
            if not summary.timeframes:
                summary.timeframes = request.timeframes or [request.timeframe]
            items.append(summary)
        return items, total

    async def save_state(
        self,
        *,
        request: StudioBacktestRunCreateRequest,
        summary: StudioBacktestRunSummary,
        logs: list[StudioBacktestLogEntry],
        trades: list[StudioBacktestTradeRecord],
        report: StudioBacktestReportResponse | None,
    ) -> None:
        await self.save_run(request=request, summary=summary)
        for index, log in enumerate(logs):
            await self.save_log(summary.run_id, index, log)
        await self.save_trades(summary.run_id, trades)
        if report is not None:
            await self.save_report(summary.run_id, report)

    async def save_run(
        self,
        *,
        request: StudioBacktestRunCreateRequest,
        summary: StudioBacktestRunSummary,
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

    async def save_log(self, run_id: str, log_index: int, log: StudioBacktestLogEntry) -> None:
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
                run_id,
                log_index,
                log.timestamp,
                log.level,
                log.message,
                _json_dumps(log.context),
            ),
        )

    async def save_trade(self, run_id: str, trade: StudioBacktestTradeRecord) -> None:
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
                run_id,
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

    async def save_trades(self, run_id: str, trades: list[StudioBacktestTradeRecord]) -> None:
        for trade in trades:
            await self.save_trade(run_id, trade)

    async def save_report(self, run_id: str, report: StudioBacktestReportResponse) -> None:
        report_payload = report.model_dump(mode="json", by_alias=True)
        summary_payload = {
            key: value
            for key, value in report_payload.items()
            if key not in {"curves", "chart", "tradeList", "logs"}
        }
        chart_payload = dict(report_payload.get("chart") or {})
        bars = list(chart_payload.pop("bars", []) or [])
        curves = dict(report_payload.get("curves") or {})
        compact_curves = _compact_curves_payload(curves)
        now = datetime.now(UTC)
        await self.execute(f"DELETE FROM {_REPORTS} WHERE run_id = ?", (run_id,))
        await self.execute(f"DELETE FROM {_CHART_CHUNKS} WHERE run_id = ?", (run_id,))
        await self.execute(f"DELETE FROM {_CURVE_CHUNKS} WHERE run_id = ?", (run_id,))
        for chunk_index, start in enumerate(range(0, len(bars), _CHART_CHUNK_SIZE)):
            await self.execute(
                f"""
                INSERT INTO {_CHART_CHUNKS} (run_id, chunk_index, bars_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, chunk_index, _json_dumps(bars[start : start + _CHART_CHUNK_SIZE]), now),
            )
        for curve_name, points_raw in curves.items():
            points = list(points_raw or []) if isinstance(points_raw, list) else []
            for chunk_index, start in enumerate(range(0, len(points), _CURVE_CHUNK_SIZE)):
                await self.execute(
                    f"""
                    INSERT INTO {_CURVE_CHUNKS} (run_id, curve_name, chunk_index, points_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        str(curve_name)[:64],
                        chunk_index,
                        _json_dumps(points[start : start + _CURVE_CHUNK_SIZE]),
                        now,
                    ),
                )
        await self.execute(
            f"""
            INSERT INTO {_REPORTS}
                (run_id, report_json, report_summary_json, curves_json, chart_json, generated_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                _json_dumps(summary_payload),
                _json_dumps(summary_payload),
                _json_dumps(compact_curves),
                _json_dumps(chart_payload),
                report.generated_at,
                now,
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

    async def get_trades_page(
        self,
        run_id: str,
        *,
        offset: int = 0,
        limit: int = 200,
        sort_by: str = "index",
        sort_order: str = "asc",
    ) -> tuple[list[StudioBacktestTradeRecord], int] | None:
        normalized_sort = str(sort_by or "index").strip().lower()
        column = _TRADE_SQL_SORT_COLUMNS.get(normalized_sort)
        if column is None:
            return None
        direction = "DESC" if str(sort_order or "asc").strip().lower() == "desc" else "ASC"
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 200), 1), 1000)
        total_row = await self.fetch_one(f"SELECT COUNT(*) AS count FROM {_TRADES} WHERE run_id = ?", (run_id,))
        total = int((total_row or {}).get("count") or 0)
        rows = await self.fetch_all(
            f"""
            SELECT payload_json
            FROM {_TRADES}
            WHERE run_id = ?
            ORDER BY {column} {direction}, id ASC
            LIMIT ? OFFSET ?
            """,
            (run_id, size, start),
        )
        return [StudioBacktestTradeRecord.model_validate(_json_loads(row.get("payload_json"), {})) for row in rows], total

    async def get_report_summary(self, run_id: str) -> StudioBacktestReportSummaryResponse | None:
        row = await self.fetch_one(
            f"SELECT report_summary_json, report_json FROM {_REPORTS} WHERE run_id = ?",
            (run_id,),
        )
        if not row or not (row.get("report_summary_json") or row.get("report_json")):
            return None
        payload = _json_loads(row.get("report_summary_json") or row.get("report_json"), {})
        return StudioBacktestReportSummaryResponse.model_validate(payload)

    async def get_report(self, run_id: str) -> StudioBacktestReportResponse | None:
        row = await self.fetch_one(
            f"SELECT report_json, report_summary_json, curves_json, chart_json FROM {_REPORTS} WHERE run_id = ?",
            (run_id,),
        )
        if not row or not (row.get("report_json") or row.get("report_summary_json")):
            return None
        payload = _json_loads(row.get("report_json") or row.get("report_summary_json"), {})
        payload["curves"] = await self.get_curves(run_id)
        chart = _json_loads(row.get("chart_json"), {})
        chart["bars"] = await self.get_chart_bars(run_id)
        payload["chart"] = chart
        payload["tradeList"] = [item.model_dump(mode="json", by_alias=True) for item in await self.get_trades(run_id)]
        payload["logs"] = [item.model_dump(mode="json", by_alias=True) for item in await self.get_logs(run_id)]
        return StudioBacktestReportResponse.model_validate(payload)

    async def get_curves(self, run_id: str, *, compact: bool = False) -> dict[str, list[dict[str, Any]]]:
        if compact:
            row = await self.fetch_one(f"SELECT curves_json FROM {_REPORTS} WHERE run_id = ?", (run_id,))
            cached = _json_loads((row or {}).get("curves_json"), {})
            if isinstance(cached, dict) and any(cached.values()):
                compact_cached = _compact_curves_payload(cached)
                if compact_cached != cached:
                    await self.execute(
                        f"UPDATE {_REPORTS} SET curves_json = ?, updated_at = ? WHERE run_id = ?",
                        (_json_dumps(compact_cached), datetime.now(UTC), run_id),
                    )
                return compact_cached
        rows = await self.fetch_all(
            f"""
            SELECT curve_name, points_json
            FROM {_CURVE_CHUNKS}
            WHERE run_id = ?
            ORDER BY curve_name ASC, chunk_index ASC
            """,
            (run_id,),
        )
        curves: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            name = str(row.get("curve_name") or "")
            if not name:
                continue
            chunk = _json_loads(row.get("points_json"), [])
            if isinstance(chunk, list):
                curves.setdefault(name, []).extend(item for item in chunk if isinstance(item, dict))
        if compact:
            curves = _compact_curves_payload(curves)
            await self.execute(
                f"UPDATE {_REPORTS} SET curves_json = ?, updated_at = ? WHERE run_id = ?",
                (_json_dumps(curves), datetime.now(UTC), run_id),
            )
        return curves

    async def get_chart_bars(self, run_id: str) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            f"SELECT bars_json FROM {_CHART_CHUNKS} WHERE run_id = ? ORDER BY chunk_index ASC",
            (run_id,),
        )
        bars: list[dict[str, Any]] = []
        for row in rows:
            chunk = _json_loads(row.get("bars_json"), [])
            if isinstance(chunk, list):
                bars.extend(item for item in chunk if isinstance(item, dict))
        return bars

    async def get_chart_page(self, run_id: str, *, offset: int = 0, limit: int = 500) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"SELECT chart_json FROM {_REPORTS} WHERE run_id = ?",
            (run_id,),
        )
        if not row:
            return None
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 500), 1), 20000)
        count_row = await self.fetch_one(
            f"SELECT COUNT(*) AS count FROM {_CHART_CHUNKS} WHERE run_id = ?",
            (run_id,),
        )
        chunk_count = int((count_row or {}).get("count") or 0)
        if chunk_count <= 0:
            chart = _json_loads(row.get("chart_json"), {})
            return {**dict(chart if isinstance(chart, Mapping) else {}), "bars": [], "offset": start, "limit": size, "total": 0}
        first_chunk = start // _CHART_CHUNK_SIZE
        last_chunk = (start + size - 1) // _CHART_CHUNK_SIZE
        rows = await self.fetch_all(
            f"""
            SELECT chunk_index, bars_json
            FROM {_CHART_CHUNKS}
            WHERE run_id = ? AND chunk_index BETWEEN ? AND ?
            ORDER BY chunk_index ASC
            """,
            (run_id, first_chunk, last_chunk),
        )
        bars: list[dict[str, Any]] = []
        for chunk_row in rows:
            chunk = _json_loads(chunk_row.get("bars_json"), [])
            if isinstance(chunk, list):
                bars.extend(item for item in chunk if isinstance(item, dict))
        selected = bars[start - (first_chunk * _CHART_CHUNK_SIZE) : start - (first_chunk * _CHART_CHUNK_SIZE) + size]
        last_row = await self.fetch_one(
            f"SELECT bars_json FROM {_CHART_CHUNKS} WHERE run_id = ? AND chunk_index = ?",
            (run_id, chunk_count - 1),
        )
        last_chunk_bars = _json_loads((last_row or {}).get("bars_json"), [])
        last_chunk_size = len(last_chunk_bars) if isinstance(last_chunk_bars, list) else 0
        total = ((chunk_count - 1) * _CHART_CHUNK_SIZE) + last_chunk_size
        chart = _json_loads(row.get("chart_json"), {})
        chart_payload = dict(chart if isinstance(chart, Mapping) else {})
        markers = [item for item in list(chart_payload.get("markers") or []) if isinstance(item, Mapping)]
        selected_times = {
            str(item.get("timestamp") or item.get("time") or "")
            for item in selected
            if item.get("timestamp") or item.get("time")
        }
        chart_payload["bars"] = [dict(item) for item in selected]
        chart_payload["markers"] = [
            dict(item)
            for item in markers
            if not selected_times or str(item.get("time") or item.get("timestamp") or "") in selected_times
        ]
        chart_payload["offset"] = start
        chart_payload["limit"] = size
        chart_payload["total"] = total
        return chart_payload

    async def get_cached_signals(self, cache_key: str) -> list[Mapping[str, Any] | None] | None:
        rows = await self.fetch_all(
            f"""
            SELECT signals_json
            FROM {_SIGNAL_CACHE_CHUNKS}
            WHERE cache_key = ?
            ORDER BY chunk_index ASC
            """,
            (cache_key,),
        )
        if not rows:
            return None
        signals: list[Mapping[str, Any] | None] = []
        for row in rows:
            chunk = _json_loads(row.get("signals_json"), [])
            if not isinstance(chunk, list):
                return None
            for item in chunk:
                signals.append(item if isinstance(item, Mapping) else None)
        return signals

    async def save_cached_signals(self, cache_key: str, signals: list[Mapping[str, Any] | None]) -> None:
        now = datetime.now(UTC)
        total = len(signals)
        for chunk_index, start in enumerate(range(0, total, _SIGNAL_CHUNK_SIZE)):
            await self.execute(
                f"""
                INSERT INTO {_SIGNAL_CACHE_CHUNKS}
                    (cache_key, chunk_index, signals_json, signal_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    signals_json = VALUES(signals_json),
                    signal_count = VALUES(signal_count),
                    updated_at = VALUES(updated_at)
                """,
                (
                    cache_key,
                    chunk_index,
                    _json_dumps(signals[start : start + _SIGNAL_CHUNK_SIZE]),
                    total,
                    now,
                    now,
                ),
            )

    async def delete_run(self, run_id: str) -> bool:
        return bool(await self.delete_runs([run_id]))

    async def delete_runs(
        self,
        run_ids: list[str],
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
        rows = await self.fetch_all(
            f"""
            SELECT run_id
            FROM {_RUNS}
            WHERE run_id IN ({placeholders}){scope_sql}
            ORDER BY FIELD(run_id, {placeholders})
            """,
            (*normalized, *scope_params, *normalized),
        )
        deleted = [str(row.get("run_id")) for row in rows if row.get("run_id")]
        if not deleted:
            return []
        delete_placeholders = ", ".join("?" for _ in deleted)
        parameters = tuple(deleted)
        for table in (
            _CHART_CHUNKS,
            _CURVE_CHUNKS,
            _REPORTS,
            _TRADES,
            _LOGS,
            _AI_EVALUATIONS,
        ):
            await self.execute(f"DELETE FROM {table} WHERE run_id IN ({delete_placeholders})", parameters)
        await self.execute(f"DELETE FROM {_RUNS} WHERE run_id IN ({delete_placeholders})", parameters)
        return deleted
