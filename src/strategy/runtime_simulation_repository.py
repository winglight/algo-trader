"""Persistence for strategy-level runtime simulation decisions."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Mapping

from ati_shared_sdk.database.repository import BaseRepository

_TABLE = "strategy_runtime_simulation_runs"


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
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


class StrategyRuntimeSimulationRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                trace_id VARCHAR(191) NOT NULL,
                sim_run_id VARCHAR(191) NULL,
                exec_plan_id VARCHAR(191) NULL,
                decision_trace_id VARCHAR(191) NULL,
                workflow_id VARCHAR(191) NULL,
                spec_hash VARCHAR(191) NULL,
                strategy_id VARCHAR(191) NULL,
                strategy_name VARCHAR(255) NULL,
                symbol VARCHAR(64) NULL,
                side VARCHAR(32) NULL,
                quantity DOUBLE NULL,
                order_type VARCHAR(64) NULL,
                order_status VARCHAR(64) NULL,
                status VARCHAR(64) NOT NULL,
                action VARCHAR(64) NOT NULL,
                reason VARCHAR(255) NULL,
                enforcement_mode VARCHAR(64) NULL,
                summary_json LONGTEXT NOT NULL,
                recommendations_json LONGTEXT NOT NULL,
                breaches_json LONGTEXT NOT NULL,
                logs_json LONGTEXT NOT NULL,
                trace_json LONGTEXT NOT NULL,
                evaluated_at DATETIME NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_strategy_runtime_sim_trace UNIQUE KEY (trace_id),
                KEY idx_strategy_runtime_sim_created (created_at),
                KEY idx_strategy_runtime_sim_symbol (symbol),
                KEY idx_strategy_runtime_sim_strategy (strategy_id),
                KEY idx_strategy_runtime_sim_status (status)
            )
            """
        )

    async def record_decision(
        self,
        *,
        strategy_id: str | None,
        strategy_name: str | None,
        order: Mapping[str, Any],
        decision: Mapping[str, Any],
        order_status: str | None = None,
    ) -> None:
        trace = dict(decision.get("trace") or {})
        trace_id = str(trace.get("traceId") or "").strip()
        if not trace_id:
            return
        estimate = trace.get("estimate") if isinstance(trace.get("estimate"), Mapping) else {}
        summary = estimate.get("summary") if isinstance(estimate.get("summary"), Mapping) else {}
        recommendations = (
            estimate.get("recommendations")
            if isinstance(estimate.get("recommendations"), Mapping)
            else {}
        )
        trace_order = trace.get("order") if isinstance(trace.get("order"), Mapping) else {}
        breaches = trace.get("breaches") if isinstance(trace.get("breaches"), list) else []
        now = datetime.now(UTC)
        evaluated_at = _dt(trace.get("evaluatedAt"))
        logs = [
            {
                "level": "INFO",
                "message": "Strategy runtime simulation evaluated before order submission.",
                "at": trace.get("evaluatedAt") or now.isoformat(),
            }
        ]
        if breaches:
            logs.append(
                {
                    "level": "WARN",
                    "message": f"{len(breaches)} threshold breach(es) detected.",
                    "at": trace.get("evaluatedAt") or now.isoformat(),
                }
            )
        await self.execute(
            f"""
            INSERT INTO {_TABLE}
                (trace_id, sim_run_id, exec_plan_id, decision_trace_id, workflow_id, spec_hash,
                 strategy_id, strategy_name, symbol, side, quantity, order_type, order_status,
                 status, action, reason, enforcement_mode, summary_json, recommendations_json,
                 breaches_json, logs_json, trace_json, evaluated_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                sim_run_id = VALUES(sim_run_id), exec_plan_id = VALUES(exec_plan_id),
                decision_trace_id = VALUES(decision_trace_id), workflow_id = VALUES(workflow_id),
                spec_hash = VALUES(spec_hash), strategy_id = VALUES(strategy_id),
                strategy_name = VALUES(strategy_name), symbol = VALUES(symbol), side = VALUES(side),
                quantity = VALUES(quantity), order_type = VALUES(order_type),
                order_status = VALUES(order_status), status = VALUES(status), action = VALUES(action),
                reason = VALUES(reason), enforcement_mode = VALUES(enforcement_mode),
                summary_json = VALUES(summary_json), recommendations_json = VALUES(recommendations_json),
                breaches_json = VALUES(breaches_json), logs_json = VALUES(logs_json),
                trace_json = VALUES(trace_json), evaluated_at = VALUES(evaluated_at),
                updated_at = VALUES(updated_at)
            """,
            (
                trace_id,
                decision.get("sim_run_id") or trace_id,
                decision.get("exec_plan_id"),
                decision.get("decision_trace_id"),
                decision.get("workflow_id"),
                decision.get("spec_hash"),
                strategy_id,
                strategy_name,
                order.get("symbol") or trace_order.get("symbol"),
                order.get("side") or trace_order.get("side"),
                _number(order.get("quantity") or trace_order.get("quantity")),
                order.get("order_type") or trace_order.get("orderType"),
                order_status,
                str(decision.get("status") or trace.get("status") or "recorded"),
                str(decision.get("action") or trace.get("action") or "allow"),
                decision.get("reason") or trace.get("reason"),
                decision.get("enforcement_mode") or trace.get("enforcementMode"),
                _json_dumps(dict(summary)),
                _json_dumps(dict(recommendations)),
                _json_dumps(breaches),
                _json_dumps(logs),
                _json_dumps(trace),
                evaluated_at,
                now,
                now,
            ),
        )

    async def list_runs(
        self,
        *,
        limit: int = 50,
        symbol: str | None = None,
        strategy: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        conditions: list[str] = []
        params: list[Any] = []
        if symbol:
            conditions.append("symbol = ?")
            params.append(symbol.strip().upper())
        if strategy:
            conditions.append("(strategy_id = ? OR strategy_name = ?)")
            params.extend([strategy, strategy])
        if status:
            conditions.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        capped_limit = max(1, min(int(limit), 500))
        rows = await self.fetch_all(
            f"""
            SELECT * FROM {_TABLE}
            {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (*params, capped_limit),
        )
        return {
            "scope": "strategy_runtime",
            "items": [self._row_to_item(row) for row in rows],
            "total": len(rows),
            "source": _TABLE,
        }

    @staticmethod
    def _row_to_item(row: Mapping[str, Any]) -> dict[str, Any]:
        trace = _json_loads(row.get("trace_json"), {})
        return {
            "id": row.get("trace_id"),
            "scope": "strategy_runtime",
            "simRunId": row.get("sim_run_id"),
            "execPlanId": row.get("exec_plan_id"),
            "decisionTraceId": row.get("decision_trace_id"),
            "workflowId": row.get("workflow_id"),
            "specHash": row.get("spec_hash"),
            "strategy": row.get("strategy_id"),
            "strategyName": row.get("strategy_name"),
            "symbol": row.get("symbol"),
            "side": row.get("side"),
            "quantity": row.get("quantity"),
            "orderType": row.get("order_type"),
            "orderStatus": row.get("order_status"),
            "status": row.get("status"),
            "action": row.get("action"),
            "reason": row.get("reason"),
            "enforcementMode": row.get("enforcement_mode"),
            "createdAt": (_dt(row.get("created_at")) or datetime.now(UTC)).isoformat(),
            "evaluatedAt": (_dt(row.get("evaluated_at")) or datetime.now(UTC)).isoformat(),
            "summary": _json_loads(row.get("summary_json"), {}),
            "recommendations": _json_loads(row.get("recommendations_json"), {}),
            "breaches": _json_loads(row.get("breaches_json"), []),
            "logs": _json_loads(row.get("logs_json"), []),
            "trace": trace,
        }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
