"""Database-backed persistence for the Simulation service."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping

from src.database import BaseRepository

from .schemas import (
    SimEstimateRequest,
    SimRunDetailResponse,
    SimEstimateResponse,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)

__all__ = ["SimulationRepository"]


class SimulationRepository(BaseRepository):
    """Persist simulation runs, results, templates, and execution plans."""

    async def create_completed_run(
        self,
        *,
        request: SimEstimateRequest,
        result: SimEstimateResponse,
        priority: int = 0,
    ) -> None:
        now = self._utc_now_sql()
        exec_plan_id = self._clean_text(result.exec_plan_id)
        await self.execute(
            """
            INSERT INTO sim_runs (
                sim_run_id,
                correlation_id,
                decision_trace_id,
                run_mode,
                status,
                priority,
                timeout_ms,
                budget_json,
                model_version_map_json,
                trade_candidate_json,
                payoff_spec_json,
                exec_plan_id,
                created_at,
                started_at,
                finished_at,
                updated_at,
                error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result.sim_run_id,
                self._clean_text(request.correlation_id),
                self._clean_text(request.decision_trace_id),
                self._clean_text(request.run_mode) or "sync",
                "completed",
                max(0, int(priority)),
                int(request.timeout_ms or 0) or None,
                self._dump_json(dict(request.budget)),
                self._dump_json(dict(request.model_versions)),
                self._dump_json(dict(request.trade_candidate)),
                self._dump_json(dict(request.payoff_spec)),
                exec_plan_id,
                now,
                now,
                now,
                now,
                None,
            ),
        )
        await self.execute(
            """
            INSERT INTO sim_results (
                sim_run_id,
                status,
                summary_json,
                recommendations_json,
                diagnostics_json,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                summary_json = VALUES(summary_json),
                recommendations_json = VALUES(recommendations_json),
                diagnostics_json = VALUES(diagnostics_json),
                updated_at = VALUES(updated_at)
            """,
            (
                result.sim_run_id,
                "completed",
                self._dump_json(dict(result.summary)),
                self._dump_json(dict(result.recommendations)),
                self._dump_json(dict(result.diagnostics)),
                now,
                now,
            ),
        )
        plan = result.recommendations.get("suggested_exec_plan")
        if exec_plan_id and isinstance(plan, Mapping):
            trade_candidate = request.trade_candidate
            side = self._clean_text(trade_candidate.get("side"))
            symbol = self._clean_text(trade_candidate.get("symbol"))
            quantity = self._to_float(trade_candidate.get("quantity"))
            await self.execute(
                """
                INSERT INTO exec_plans (
                    exec_plan_id,
                    sim_run_id,
                    decision_trace_id,
                    symbol,
                    side,
                    quantity,
                    plan_json,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    sim_run_id = VALUES(sim_run_id),
                    decision_trace_id = VALUES(decision_trace_id),
                    symbol = VALUES(symbol),
                    side = VALUES(side),
                    quantity = VALUES(quantity),
                    plan_json = VALUES(plan_json),
                    updated_at = VALUES(updated_at)
                """,
                (
                    exec_plan_id,
                    result.sim_run_id,
                    self._clean_text(request.decision_trace_id),
                    symbol,
                    side,
                    quantity,
                    self._dump_json(dict(plan)),
                    now,
                    now,
                ),
            )

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        row = await self.fetch_one(
            """
            SELECT sim_run_id, status, created_at, updated_at
            FROM sim_runs
            WHERE sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        return SimRunStatusResponse(
            sim_run_id=str(row.get("sim_run_id") or sim_run_id),
            status=str(row.get("status") or "failed"),
            created_at=self._parse_datetime(row.get("created_at")),
            updated_at=self._parse_datetime(row.get("updated_at")),
        )

    async def list_runs(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunStatusResponse]:
        bounded_limit = max(1, min(int(limit or 20), 100))
        where_sql, params = self._build_run_filters(
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
        rows = await self.fetch_all(
            f"""
            SELECT sim_run_id, status, created_at, updated_at
            FROM sim_runs r
            {where_sql}
            ORDER BY created_at DESC, sim_run_id DESC
            LIMIT {bounded_limit}
            """,
            params,
        )
        return [
            SimRunStatusResponse(
                sim_run_id=str(row.get("sim_run_id") or ""),
                status=str(row.get("status") or "failed"),
                created_at=self._parse_datetime(row.get("created_at")),
                updated_at=self._parse_datetime(row.get("updated_at")),
            )
            for row in rows
        ]

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse | None:
        row = await self.fetch_one(
            """
            SELECT
                r.sim_run_id,
                r.status,
                s.summary_json,
                s.recommendations_json,
                s.diagnostics_json
            FROM sim_runs r
            LEFT JOIN sim_results s ON s.sim_run_id = r.sim_run_id
            WHERE r.sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        status = str(row.get("status") or "failed")
        summary = self._load_json(row.get("summary_json"))
        recommendations = self._load_json(row.get("recommendations_json"))
        diagnostics = self._load_json(row.get("diagnostics_json"))
        result: SimEstimateResponse | None = None
        if isinstance(summary, Mapping) or isinstance(recommendations, Mapping) or isinstance(diagnostics, Mapping):
            exec_plan_id = await self._load_exec_plan_id(sim_run_id)
            result = SimEstimateResponse(
                status="ok" if status == "completed" else status,
                sim_run_id=str(row.get("sim_run_id") or sim_run_id),
                cache_hit=False,
                summary=dict(summary) if isinstance(summary, Mapping) else {},
                recommendations=dict(recommendations) if isinstance(recommendations, Mapping) else {},
                diagnostics=dict(diagnostics) if isinstance(diagnostics, Mapping) else {},
                exec_plan_id=exec_plan_id,
            )
        final_status = status if status in {"completed", "cancelled", "failed"} else "failed"
        return SimRunResultResponse(
            sim_run_id=str(row.get("sim_run_id") or sim_run_id),
            status=final_status,
            result=result,
        )

    async def list_run_details(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunDetailResponse]:
        bounded_limit = max(1, min(int(limit or 20), 100))
        where_sql, params = self._build_run_filters(
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
        rows = await self.fetch_all(
            f"""
            SELECT
                r.sim_run_id,
                r.status,
                r.decision_trace_id,
                r.exec_plan_id,
                r.trade_candidate_json,
                r.created_at,
                r.updated_at,
                s.summary_json,
                s.recommendations_json,
                s.diagnostics_json
            FROM sim_runs r
            LEFT JOIN sim_results s ON s.sim_run_id = r.sim_run_id
            {where_sql}
            ORDER BY r.created_at DESC, r.sim_run_id DESC
            LIMIT {bounded_limit}
            """,
            params,
        )
        items: list[SimRunDetailResponse] = []
        for row in rows:
            sim_run_id = str(row.get("sim_run_id") or "")
            status = str(row.get("status") or "failed")
            trade_candidate = self._load_json(row.get("trade_candidate_json"))
            summary = self._load_json(row.get("summary_json"))
            recommendations = self._load_json(row.get("recommendations_json"))
            diagnostics = self._load_json(row.get("diagnostics_json"))
            result: SimEstimateResponse | None = None
            if isinstance(summary, Mapping) or isinstance(recommendations, Mapping) or isinstance(diagnostics, Mapping):
                exec_plan_id = await self._load_exec_plan_id(sim_run_id)
                result = SimEstimateResponse(
                    status="ok" if status == "completed" else status,
                    sim_run_id=sim_run_id,
                    cache_hit=False,
                    summary=dict(summary) if isinstance(summary, Mapping) else {},
                    recommendations=dict(recommendations) if isinstance(recommendations, Mapping) else {},
                    diagnostics=dict(diagnostics) if isinstance(diagnostics, Mapping) else {},
                    exec_plan_id=exec_plan_id,
                )
            items.append(
                SimRunDetailResponse(
                    sim_run_id=sim_run_id,
                    status=status,
                    created_at=self._parse_datetime(row.get("created_at")),
                    updated_at=self._parse_datetime(row.get("updated_at")),
                    decision_trace_id=self._clean_text(row.get("decision_trace_id")),
                    exec_plan_id=self._clean_text(row.get("exec_plan_id")),
                    trade_candidate=dict(trade_candidate) if isinstance(trade_candidate, Mapping) else {},
                    result=result,
                )
            )
        return items

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        existing = await self.get_run(sim_run_id)
        if existing is None:
            return None
        now = self._utc_now_sql()
        await self.execute(
            """
            UPDATE sim_runs
            SET status = ?, updated_at = ?, finished_at = ?
            WHERE sim_run_id = ?
            """,
            ("cancelled", now, now, sim_run_id),
        )
        await self.execute(
            """
            UPDATE sim_results
            SET status = ?, updated_at = ?
            WHERE sim_run_id = ?
            """,
            ("cancelled", now, sim_run_id),
        )
        return SimRunStatusResponse(
            sim_run_id=existing.sim_run_id,
            status="cancelled",
            created_at=existing.created_at,
            updated_at=self._parse_datetime(now),
        )

    async def list_templates(self) -> list[SimTemplatePayload]:
        rows = await self.fetch_all(
            """
            SELECT template_id, name, enabled, config_json
            FROM sim_templates
            ORDER BY updated_at DESC, template_id DESC
            """
        )
        items: list[SimTemplatePayload] = []
        for row in rows:
            config = self._load_json(row.get("config_json"))
            items.append(
                SimTemplatePayload(
                    template_id=str(row.get("template_id") or ""),
                    name=str(row.get("name") or ""),
                    enabled=bool(row.get("enabled")),
                    config=dict(config) if isinstance(config, Mapping) else {},
                )
            )
        return items

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        now = self._utc_now_sql()
        await self.execute(
            """
            INSERT INTO sim_templates (
                template_id,
                name,
                enabled,
                config_json,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                name = VALUES(name),
                enabled = VALUES(enabled),
                config_json = VALUES(config_json),
                updated_at = VALUES(updated_at)
            """,
            (
                payload.template_id,
                payload.name,
                int(bool(payload.enabled)),
                self._dump_json(dict(payload.config)),
                now,
                now,
            ),
        )
        return payload

    async def delete_template(self, template_id: str) -> bool:
        existing = await self.fetch_one(
            """
            SELECT template_id
            FROM sim_templates
            WHERE template_id = ?
            """,
            (template_id,),
        )
        if existing is None:
            return False
        await self.execute(
            """
            DELETE FROM sim_templates
            WHERE template_id = ?
            """,
            (template_id,),
        )
        return True

    async def _load_exec_plan_id(self, sim_run_id: str) -> str | None:
        row = await self.fetch_one(
            """
            SELECT exec_plan_id
            FROM sim_runs
            WHERE sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        return self._clean_text(row.get("exec_plan_id"))

    @staticmethod
    def _dump_json(value: Mapping[str, Any]) -> str:
        return json.dumps(value, default=str)

    @staticmethod
    def _load_json(value: Any) -> Any:
        if value in (None, "", b""):
            return None
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _clean_text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _utc_now_sql() -> str:
        return datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _parse_datetime(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value
        text = str(value or "").strip()
        if not text:
            return datetime.now(timezone.utc)
        normalised = text.replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(normalised)
        except ValueError:
            parsed = datetime.now(timezone.utc)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        return parsed

    @staticmethod
    def _build_run_filters(
        *,
        sim_run_id: str | None,
        decision_trace_id: str | None,
        status: str | None,
        symbol: str | None,
        strategy_id: str | None,
        created_from: str | None,
        created_to: str | None,
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        run_id_text = (sim_run_id or "").strip()
        if run_id_text:
            clauses.append("r.sim_run_id = ?")
            params.append(run_id_text)
        decision_trace_text = (decision_trace_id or "").strip()
        if decision_trace_text:
            clauses.append("r.decision_trace_id = ?")
            params.append(decision_trace_text)
        status_text = (status or "").strip().lower()
        if status_text:
            clauses.append("LOWER(r.status) = ?")
            params.append(status_text)
        symbol_text = (symbol or "").strip().upper()
        if symbol_text:
            clauses.append(
                "UPPER(JSON_UNQUOTE(JSON_EXTRACT(r.trade_candidate_json, '$.symbol'))) = ?"
            )
            params.append(symbol_text)
        strategy_text = (strategy_id or "").strip()
        if strategy_text:
            clauses.append(
                "JSON_UNQUOTE(JSON_EXTRACT(r.trade_candidate_json, '$.strategy_id')) = ?"
            )
            params.append(strategy_text)
        from_text = (created_from or "").strip()
        if from_text:
            clauses.append("r.created_at >= ?")
            params.append(from_text)
        to_text = (created_to or "").strip()
        if to_text:
            clauses.append("r.created_at <= ?")
            params.append(to_text)
        if not clauses:
            return "", tuple()
        return f"WHERE {' AND '.join(clauses)}", tuple(params)
