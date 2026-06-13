"""Use cases for Strategy Studio simulation AI evaluation."""

from __future__ import annotations

from typing import Any, Mapping
from uuid import uuid4

from src.llm import LlmService

from .simulation_evaluation_repository import StudioSimulationAiEvaluationRepository
from .simulation_evaluation_schemas import (
    StudioSimulationAiEvaluationGenerateRequest,
    StudioSimulationAiEvaluationManualRequest,
)
from .simulation_runner import StudioSimulationRunner


class StudioSimulationAiEvaluationService:
    def __init__(
        self,
        repository: StudioSimulationAiEvaluationRepository,
        *,
        runner: StudioSimulationRunner,
        llm_service: LlmService | None = None,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._llm_service = llm_service

    async def latest(self, run_id: str) -> dict[str, Any] | None:
        await self._runner.get_run(run_id)
        return await self._repository.latest_for_run(run_id)

    async def generate(self, run_id: str, request: StudioSimulationAiEvaluationGenerateRequest) -> dict[str, Any]:
        run = await self._runner.get_run(run_id)
        if run.status != "completed":
            raise ValueError("Simulation AI evaluation requires a completed run")
        summary = await self._build_input_summary(run_id, include_events=request.include_events)
        if self._llm_service is None:
            return await self._repository.save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_not_configured",
                template_id=request.template_id,
                llm_log_id=None,
                input_summary=summary,
                evaluation=None,
                error_message="LLM service is not configured",
            )
        result = await self._llm_service.run(
            module="strategy_simulation_evaluation",
            template_id=request.template_id,
            variables={"simulation": summary},
            request_id=run_id,
        )
        if not result.ok:
            return await self._repository.save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_request_failed",
                template_id=request.template_id,
                llm_log_id=result.log_id,
                input_summary=summary,
                evaluation=None,
                error_message=result.error or "LLM request failed",
            )
        if not isinstance(result.json_payload, dict):
            return await self._repository.save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_parse_failed",
                template_id=request.template_id,
                llm_log_id=result.log_id,
                input_summary=summary,
                evaluation=None,
                error_message="LLM response did not contain a JSON object",
            )
        evaluation = dict(result.json_payload)
        evaluation.setdefault("runId", run_id)
        return await self._repository.save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="evaluated",
            template_id=request.template_id,
            llm_log_id=result.log_id,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def save_manual(self, run_id: str, request: StudioSimulationAiEvaluationManualRequest) -> dict[str, Any]:
        run = await self._runner.get_run(run_id)
        if run.status != "completed":
            raise ValueError("Manual simulation AI evaluation requires a completed run")
        evaluation = self._normalize_manual_evaluation(run_id, request.evaluation)
        summary = await self._build_input_summary(run_id, include_events=0)
        return await self._repository.save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="manual_evaluated",
            template_id=request.template_id,
            llm_log_id=None,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def _build_input_summary(self, run_id: str, *, include_events: int) -> dict[str, Any]:
        report = await self._runner.get_report(run_id)
        event_limit = max(include_events, 0)
        signal_events = await self._runner.repository.get_signal_events(run_id, limit=event_limit)
        risk_events = await self._runner.repository.get_risk_events(run_id, limit=event_limit)
        exit_events = await self._runner.repository.get_exit_events(run_id, limit=event_limit)
        order_events = await self._runner.repository.get_order_events(run_id, limit=event_limit)
        return {
            "runId": run_id,
            "workflow": dict(report.workflow),
            "window": dict(report.window),
            "template": dict(report.template),
            "verdict": report.verdict,
            "confidenceScore": report.confidence_score,
            "stageSummaries": [dict(item) for item in report.stage_summaries],
            "signalDiagnostics": dict(report.signal_diagnostics),
            "riskDiagnostics": dict(report.risk_diagnostics),
            "exitDiagnostics": dict(report.exit_diagnostics),
            "orderDiagnostics": dict(report.order_diagnostics),
            "recommendations": [dict(item) for item in report.recommendations],
            "eventSamples": {
                "signals": self._compact_events(signal_events),
                "risk": self._compact_events(risk_events),
                "exit": self._compact_events(exit_events),
                "orders": self._compact_events(order_events),
            },
            "constraints": [
                "The deterministic simulation report is the source of truth.",
                "Do not invent performance for parameters outside candidateComparisons.",
                "Untested recommendations must be labeled as next experiments, not verified optimizations.",
            ],
            "generatedAt": report.generated_at.isoformat(),
        }

    @staticmethod
    def _compact_events(events: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            output.append(
                {
                    "eventTime": event.get("eventTime") or event.get("event_time"),
                    "symbol": event.get("symbol"),
                    "side": event.get("side"),
                    "stageId": event.get("stageId") or event.get("stage_id"),
                    "payload": dict(payload) if isinstance(payload, Mapping) else {},
                }
            )
        return output

    @staticmethod
    def _normalize_manual_evaluation(run_id: str, evaluation: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(evaluation)
        if not payload:
            raise ValueError("Manual evaluation must be a JSON object")
        recommendation = payload.get("recommendation") or payload.get("recommendedAction") or payload.get("paperTestRecommendation")
        if not isinstance(recommendation, str) or not recommendation.strip():
            raise ValueError("Manual evaluation requires a non-empty recommendation")
        summary = payload.get("summary")
        if summary is not None and (not isinstance(summary, str) or not summary.strip()):
            raise ValueError("Manual evaluation summary must be a non-empty string when provided")
        raw_confidence = payload.get("confidenceScore", payload.get("confidence"))
        if raw_confidence is not None:
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError) as exc:
                raise ValueError("Manual evaluation confidenceScore must be a number between 0 and 1") from exc
            if confidence < 0 or confidence > 1:
                raise ValueError("Manual evaluation confidenceScore must be between 0 and 1")
            payload["confidenceScore"] = confidence
        for key in ("strengths", "weaknesses", "riskWarnings", "nextActions"):
            value = payload.get(key)
            if value is None:
                continue
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"Manual evaluation {key} must be an array of strings")
        payload["runId"] = run_id
        payload["source"] = "manual"
        return payload
