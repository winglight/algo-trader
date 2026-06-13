"""MariaDB repository for Strategy Studio simulation AI evaluations."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Mapping

from src.database.repository import BaseRepository

_TABLE = "studio_simulation_ai_evaluations"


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


class StudioSimulationAiEvaluationRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                evaluation_id VARCHAR(191) NOT NULL,
                run_id VARCHAR(191) NOT NULL,
                status VARCHAR(64) NOT NULL,
                template_id VARCHAR(191) NULL,
                llm_log_id VARCHAR(191) NULL,
                verdict VARCHAR(64) NULL,
                recommendation VARCHAR(64) NULL,
                confidence_score DOUBLE NULL,
                input_summary_json LONGTEXT NOT NULL,
                evaluation_json LONGTEXT NULL,
                error_message TEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_sim_ai_eval_id UNIQUE KEY (evaluation_id),
                KEY idx_studio_sim_ai_eval_run_id (run_id),
                KEY idx_studio_sim_ai_eval_status (status),
                KEY idx_studio_sim_ai_eval_updated_at (updated_at)
            )
            """
        )

    async def save_evaluation(
        self,
        *,
        evaluation_id: str,
        run_id: str,
        status: str,
        template_id: str | None,
        llm_log_id: str | None,
        input_summary: Mapping[str, Any],
        evaluation: Mapping[str, Any] | None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        verdict = None
        recommendation = None
        confidence_score = None
        if evaluation is not None:
            verdict = str(evaluation.get("verdict") or evaluation.get("deploymentVerdict") or "") or None
            recommendation = str(evaluation.get("recommendation") or evaluation.get("recommendedAction") or "") or None
            raw_confidence = evaluation.get("confidenceScore") or evaluation.get("confidence")
            try:
                confidence_score = float(raw_confidence) if raw_confidence is not None else None
            except (TypeError, ValueError):
                confidence_score = None
        await self.execute(
            f"""
            INSERT INTO {_TABLE}
                (evaluation_id, run_id, status, template_id, llm_log_id, verdict,
                 recommendation, confidence_score, input_summary_json, evaluation_json, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evaluation_id,
                run_id,
                status,
                template_id,
                llm_log_id,
                verdict,
                recommendation,
                confidence_score,
                _json_dumps(input_summary),
                _json_dumps(evaluation) if evaluation is not None else None,
                error_message,
            ),
        )
        return await self.latest_for_run(run_id) or {}

    async def latest_for_run(self, run_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT evaluation_id, run_id, status, template_id, llm_log_id, verdict,
                   recommendation, confidence_score, input_summary_json, evaluation_json,
                   error_message, created_at, updated_at
            FROM {_TABLE}
            WHERE run_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (run_id,),
        )
        if not row:
            return None
        evaluation = _json_loads(row.get("evaluation_json"), None)
        payload = {
            "evaluationId": row.get("evaluation_id"),
            "runId": row.get("run_id"),
            "status": row.get("status"),
            "templateId": row.get("template_id"),
            "llmLogId": row.get("llm_log_id"),
            "verdict": row.get("verdict"),
            "recommendation": row.get("recommendation"),
            "confidenceScore": row.get("confidence_score"),
            "inputSummary": _json_loads(row.get("input_summary_json"), {}),
            "evaluation": evaluation,
            "error": row.get("error_message"),
            "createdAt": _format_dt(row.get("created_at")),
            "updatedAt": _format_dt(row.get("updated_at")),
        }
        if isinstance(evaluation, dict):
            payload.update(evaluation)
        return payload


def _format_dt(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.isoformat()
    return str(value)
